"""Background credential batch import coordinator.

Owns previewing, starting, executing, and cancelling batch imports of account
credential text (`email----password----totp[----mail_url/jwt][----rt]`).
Runs headless HTTP OAuth + TOTP login (or validates & reuses an unexpired JWT),
persists accounts into AccountService, and synchronizes plan & image quota.
"""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any

from contracts.account_import import (
    CredentialImportPreviewResponse,
    CredentialImportStartResponse,
)
from services.account_processing import (
    account_processing_slot,
    account_processing_worker_count,
)
from services.account_service import account_service
from services.credential_import_parser import (
    MAX_IMPORT_ACCOUNTS,
    ParsedCredentialBatch,
    ParsedCredentialRow,
    build_credential_import_preview,
    mask_email,
    parse_credential_text,
)
from services.headless_auth_service import (
    HeadlessAuthCancelledError,
    HeadlessAuthError,
    login_with_password_and_totp,
)
from services.openai_backend_api import InvalidAccessTokenError, OpenAIBackendAPI
from services.openai_oauth import platform_oauth_client_id
from services.proxy_management_service import proxy_management_service
from services.proxy_service import ProxyRuntimeProfile, proxy_settings
from utils.diagnostics import sanitize_diagnostic_text


@dataclass
class PreparedCredentialBatchJob:
    progress_id: str
    batch: ParsedCredentialBatch
    preview: CredentialImportPreviewResponse
    proxy_reference: str
    bind_proxy_to_accounts: bool
    target_group_id: str | None
    cancel_event: threading.Event


class CredentialBatchImportService:
    """Coordinate bounded, cancellable credential text batch imports."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancel_events: dict[str, threading.Event] = {}

    @staticmethod
    def preview(text: str) -> CredentialImportPreviewResponse:
        batch = parse_credential_text(text, max_accounts=MAX_IMPORT_ACCOUNTS)
        return build_credential_import_preview(batch, max_accounts=MAX_IMPORT_ACCOUNTS)

    @staticmethod
    def _validate_proxy_reference(raw_proxy: str) -> str:
        candidate = str(raw_proxy or "").strip()
        if not candidate or candidate.lower() == "global":
            return ""
        normalized_holder: list[str] = []

        def capture(normalized: list[str]) -> list[str]:
            normalized_holder.extend(normalized)
            return normalized

        proxy_management_service.mutate_assignment_references([(candidate, "")], capture)
        return normalized_holder[0] if normalized_holder else ""

    def prepare(
        self,
        *,
        text: str,
        skip_invalid: bool = False,
        proxy: str = "",
        bind_proxy_to_accounts: bool = False,
        target_group_id: str | None = None,
    ) -> tuple[PreparedCredentialBatchJob, CredentialImportStartResponse]:
        batch = parse_credential_text(text, max_accounts=MAX_IMPORT_ACCOUNTS)
        preview = build_credential_import_preview(batch, max_accounts=MAX_IMPORT_ACCOUNTS)
        if not batch.accounts:
            raise ValueError("没有可导入的有效账号，请检查账号格式")
        if batch.errors and not skip_invalid:
            raise ValueError("账号列表存在格式错误，请先修改错误行或勾选「跳过格式错误行，仅导入有效账号」")

        normalized_proxy = self._validate_proxy_reference(proxy)
        progress_id = str(uuid.uuid4())
        cancel_event = threading.Event()

        account_service.init_refresh_progress(progress_id, len(batch.accounts))
        account_service.update_refresh_progress_stage(
            progress_id,
            "read_credentials",
            "正在准备后台登录与入池",
        )
        with self._lock:
            self._cancel_events[progress_id] = cancel_event

        prepared = PreparedCredentialBatchJob(
            progress_id=progress_id,
            batch=batch,
            preview=preview,
            proxy_reference=normalized_proxy,
            bind_proxy_to_accounts=bool(bind_proxy_to_accounts),
            target_group_id=target_group_id,
            cancel_event=cancel_event,
        )
        response = CredentialImportStartResponse(
            progress_id=progress_id,
            total=len(batch.accounts),
            skipped_invalid=len(batch.errors) if skip_invalid else 0,
            duplicates=batch.duplicates,
            preview=preview,
        )
        return prepared, response

    def cancel(self, progress_id: str) -> bool:
        with self._lock:
            event = self._cancel_events.get(str(progress_id or "").strip())
        if event is None:
            return False
        event.set()
        account_service.update_refresh_progress_stage(
            progress_id,
            "cancelling",
            "正在停止导入...",
        )
        return True

    def is_cancellable(self, progress_id: str) -> bool:
        with self._lock:
            return str(progress_id or "").strip() in self._cancel_events

    @staticmethod
    def _resolve_import_proxy_profile(proxy_reference: str) -> ProxyRuntimeProfile:
        if not proxy_reference:
            return proxy_settings.get_profile(upstream=True)
        return proxy_settings.get_profile(account={"proxy": proxy_reference}, upstream=True)

    @staticmethod
    def _probe_candidate_access_token(
        row: ParsedCredentialRow,
        profile: ProxyRuntimeProfile,
    ) -> dict[str, Any] | None:
        """Verify whether a candidate JWT is accepted by ChatGPT upstream for this email."""
        try:
            with account_processing_slot():
                with OpenAIBackendAPI(row.access_token, proxy_profile=profile) as backend:
                    info = backend.get_user_info()
        except InvalidAccessTokenError:
            return None
        except Exception:
            return None

        if not isinstance(info, dict):
            return None
        remote_email = str(info.get("email") or "").strip().lower()
        if remote_email and remote_email != row.email:
            return None
        return info

    def _process_single_row(
        self,
        row: ParsedCredentialRow,
        job: PreparedCredentialBatchJob,
    ) -> dict[str, Any]:
        masked = mask_email(row.email)
        label = f"第 {row.line} 行 · {masked}"
        sensitive = tuple(
            value
            for value in (row.password, row.totp_secret, row.access_token, row.refresh_token)
            if value
        )
        if job.cancel_event.is_set():
            return {
                "status": "cancelled",
                "line": row.line,
                "label": label,
                "message": "任务已停止，跳过当前账号",
            }

        profile = self._resolve_import_proxy_profile(job.proxy_reference)
        proxy_values = tuple(v for v in (profile.proxy_url, job.proxy_reference) if v)

        def clean_error(value: object) -> str:
            return sanitize_diagnostic_text(
                value,
                sensitive_values=sensitive,
                proxy_values=proxy_values,
                limit=260,
            )

        reused_token = False
        access_token = ""
        refresh_token = ""
        id_token = ""
        oauth_client_id = platform_oauth_client_id

        # 1. Try reusing a candidate JWT if present and locally unexpired
        if row.kind == "access_token" and row.token_state == "unexpired_unverified" and row.access_token:
            probed = self._probe_candidate_access_token(row, profile)
            if probed is not None:
                reused_token = True
                access_token = row.access_token
                refresh_token = row.refresh_token
                oauth_client_id = ""
            elif job.cancel_event.is_set():
                return {
                    "status": "cancelled",
                    "line": row.line,
                    "label": label,
                    "message": "任务已停止，跳过当前账号",
                }

        # 2. Fall back to headless HTTP OAuth + TOTP login
        if not access_token:
            try:
                with account_processing_slot():
                    auth_result = login_with_password_and_totp(
                        row.email,
                        row.password,
                        row.totp_secret,
                        proxy_profile=profile,
                        cancel_event=job.cancel_event,
                    )
            except HeadlessAuthCancelledError:
                return {
                    "status": "cancelled",
                    "line": row.line,
                    "label": label,
                    "message": "任务已停止，登录已取消",
                }
            except HeadlessAuthError as exc:
                return {
                    "status": "failed",
                    "line": row.line,
                    "label": label,
                    "code": exc.code,
                    "message": clean_error(exc) or "后台 HTTP 登录失败",
                }
            except Exception as exc:
                return {
                    "status": "failed",
                    "line": row.line,
                    "label": label,
                    "code": "headless_auth_failed",
                    "message": clean_error(exc) or "后台 HTTP 登录失败，请检查账号、2FA 或代理",
                }

            access_token = auth_result.access_token
            refresh_token = auth_result.refresh_token
            id_token = auth_result.id_token
            oauth_client_id = auth_result.oauth_client_id

        # 3. Persist account into Account Repository (matching existing email in-place)
        account_payload: dict[str, Any] = {
            "access_token": access_token,
            "email": row.email,
            "password": row.password,
            "source_type": "web",
        }
        if row.totp_secret:
            account_payload["totp_secret"] = row.totp_secret
        if refresh_token:
            account_payload["refresh_token"] = refresh_token
        if id_token:
            account_payload["id_token"] = id_token
        if oauth_client_id:
            account_payload["oauth_client_id"] = oauth_client_id
        if job.target_group_id is not None:
            account_payload["group_id"] = job.target_group_id
        if job.bind_proxy_to_accounts and job.proxy_reference:
            account_payload["proxy"] = job.proxy_reference

        try:
            upsert_result = account_service.upsert_authenticated_account(
                account_payload,
                match_by_email=True,
            )
        except Exception as exc:
            return {
                "status": "failed",
                "line": row.line,
                "label": label,
                "code": "account_save_failed",
                "message": f"保存账号失败：{clean_error(exc) or '存储异常'}",
            }

        account_id = str(upsert_result.get("management_id") or "").strip()
        active_token = str(upsert_result.get("access_token") or access_token).strip()
        created = bool(upsert_result.get("created"))

        # 4. Immediately synchronize account metadata, models, and image quota
        synced = False
        sync_warning = ""
        synced_account = upsert_result.get("account")
        try:
            synced_account = account_service.fetch_remote_info(
                active_token,
                event="credential_batch_import",
                remove_invalid=False,
                allow_refresh_token_exchange=False,
                preflight_refresh=False,
                proxy_override="" if job.bind_proxy_to_accounts else job.proxy_reference,
            )
            synced = synced_account is not None
        except Exception as exc:
            sync_warning = clean_error(exc)

        if reused_token:
            base_msg = "复用有效 Token 入池" if created else "复用有效 Token 并更新已有账号"
        else:
            base_msg = "后台登录成功并入池" if created else "后台登录成功并更新已有账号"

        if synced:
            quota = int((synced_account or {}).get("quota") or 0)
            quota_unknown = bool((synced_account or {}).get("image_quota_unknown"))
            plan = str((synced_account or {}).get("type") or "").strip()
            quota_part = "额度未知" if quota_unknown else f"生图额度 {quota}"
            detail_part = f"{plan} · {quota_part}" if plan else quota_part
            message = f"{base_msg}（已同步：{detail_part}）"
        elif sync_warning:
            message = f"{base_msg}（已入池，额度同步失败：{sync_warning}）"
        else:
            message = f"{base_msg}（已入池，额度待同步）"

        return {
            "status": "success",
            "line": row.line,
            "account_id": account_id,
            "token": active_token,
            "account": synced_account or upsert_result.get("account"),
            "label": label,
            "created": created,
            "reused": reused_token,
            "synced": synced,
            "message": message,
        }

    def execute(self, job: PreparedCredentialBatchJob) -> dict[str, Any]:
        """Run the prepared batch import job synchronously inside a worker thread."""
        progress_id = job.progress_id
        added = 0
        skipped = 0
        reused = 0
        synced = 0
        cancelled_count = 0
        updated_ids: list[str] = []
        errors: list[dict[str, Any]] = []

        account_service.update_refresh_progress_stage(
            progress_id,
            "sync_accounts",
            "正在后台登录并同步生图额度",
        )

        max_workers = max(1, account_processing_worker_count(len(job.batch.accounts)))
        try:
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                future_map = {
                    executor.submit(self._process_single_row, row, job): row
                    for row in job.batch.accounts
                }
                for future in as_completed(future_map):
                    row = future_map[future]
                    masked = mask_email(row.email)
                    fallback_label = f"第 {row.line} 行 · {masked}"
                    try:
                        outcome = future.result()
                    except Exception as exc:
                        outcome = {
                            "status": "failed",
                            "line": row.line,
                            "label": fallback_label,
                            "code": "import_worker_error",
                            "message": sanitize_diagnostic_text(
                                exc,
                                sensitive_values=(row.password, row.totp_secret, row.access_token, row.refresh_token),
                                limit=260,
                            ) or "账号导入执行失败",
                        }

                    status = outcome.get("status")
                    if status == "success":
                        if outcome.get("created"):
                            added += 1
                        else:
                            skipped += 1
                        if outcome.get("reused"):
                            reused += 1
                        if outcome.get("synced"):
                            synced += 1
                        account_id = str(outcome.get("account_id") or "").strip()
                        if account_id:
                            updated_ids.append(account_id)
                        account_service.update_refresh_progress(
                            progress_id,
                            str(outcome.get("token") or ""),
                            outcome.get("account"),
                            account_id=account_id,
                            account_label=str(outcome.get("label") or fallback_label),
                            action="credential_batch_import",
                            event_status="success",
                            event_message=str(outcome.get("message") or "导入成功"),
                        )
                    elif status == "cancelled":
                        cancelled_count += 1
                        account_service.update_refresh_progress(
                            progress_id,
                            "",
                            account_id=f"line-{row.line}",
                            account_label=str(outcome.get("label") or fallback_label),
                            action="credential_batch_import",
                            event_status="skipped",
                            event_message=str(outcome.get("message") or "已停止导入"),
                        )
                    else:
                        error_msg = str(outcome.get("message") or "导入失败")
                        errors.append(
                            {
                                "id": f"line-{row.line}",
                                "code": str(outcome.get("code") or "credential_import_failed"),
                                "message": f"{outcome.get('label') or fallback_label}: {error_msg}",
                            }
                        )
                        account_service.update_refresh_progress(
                            progress_id,
                            "",
                            account_id=f"line-{row.line}",
                            account_label=str(outcome.get("label") or fallback_label),
                            action="credential_batch_import",
                            event_status="failed",
                            event_message=error_msg,
                        )

            result = {
                "added": added,
                "reused": reused,
                "skipped": skipped + cancelled_count,
                "synced": synced,
                "cancelled": job.cancel_event.is_set(),
                "updated_ids": list(dict.fromkeys(updated_ids)),
                "removed_ids": [],
                "errors": errors,
            }
            account_service.finish_refresh_progress(progress_id, result)
            return result
        except Exception as exc:
            error_text = sanitize_diagnostic_text(exc, limit=260) or "批量导入任务执行异常"
            account_service.finish_refresh_progress(progress_id, error=error_text)
            raise
        finally:
            with self._lock:
                self._cancel_events.pop(progress_id, None)


credential_batch_import_service = CredentialBatchImportService()
