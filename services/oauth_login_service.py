"""Dual-mode Web OAuth PKCE login service (Codex loopback + Platform manual).

Supports two browser OAuth modes:
1. `codex` (default): OpenAI Codex OAuth (`app_EMoamEEZ73f0CkXaXp7hrann`) with
   an ephemeral `127.0.0.1:1455` loopback callback server for one-click local
   completion, plus a manual callback URL / authorization code paste fallback
   when running remotely or when port 1455 is unavailable.
2. `platform`: OpenAI Platform OAuth (`app_2SKx67EdpoN0G6j64rFvigXD`) with
   browser login + manual callback URL / authorization code paste.

Both modes persist `oauth_client_id` alongside `{access_token, refresh_token, id_token}`
so `AccountService` renews Access Tokens automatically with the matching client,
and immediately synchronize account plan and image quota upon completion.
"""

from __future__ import annotations

import errno
import hmac
import html
import secrets
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Literal
from urllib.parse import parse_qs, urlencode, urlparse

from curl_cffi import CurlOpt, requests

from services.account_operation_events import normalize_account_operation_events
from services.account_service import account_service
from services.openai_oauth import (
    auth_base,
    codex_oauth_authorize_url,
    codex_oauth_callback_host,
    codex_oauth_callback_port,
    codex_oauth_client_id,
    codex_oauth_redirect_uri,
    codex_oauth_scopes,
    codex_oauth_token_url,
    codex_oauth_user_agent,
    common_headers,
    extract_oauth_identity,
    platform_auth0_client,
    platform_base,
    platform_oauth_audience,
    platform_oauth_client_id,
    platform_oauth_redirect_uri,
    sec_ch_ua,
    user_agent,
)
from services.proxy_management_service import proxy_management_service
from services.proxy_service import ProxyRuntimeProfile, proxy_settings
from utils.diagnostics import sanitize_diagnostic_text


OAuthMode = Literal["codex", "platform"]
_ALLOWED_CALLBACK_PATHS = frozenset(
    {"/auth/callback", "/callback", "/oauth2callback", "/oauth-callback"}
)


class OAuthLoginError(Exception):
    """Expected OAuth flow error translated by the API layer into HTTP 400."""


def _callback_html(ok: bool, title: str, detail: str) -> bytes:
    color = "#16845c" if ok else "#c0392b"
    body = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{html.escape(title)}</title>
  <style>
    body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif;background:#f7f8fa;color:#1f2328;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:20px}}
    .card{{max-width:440px;background:#fff;border:1px solid #e5e7eb;border-radius:12px;padding:24px 26px;box-shadow:0 4px 18px rgba(0,0,0,.06)}}
    h1{{font-size:18px;margin:0 0 10px;color:{color}}}
    p{{font-size:14px;line-height:1.6;margin:0;color:#4b5563}}
  </style>
</head>
<body>
  <div class="card">
    <h1>{html.escape(title)}</h1>
    <p>{html.escape(detail)}</p>
  </div>
</body>
</html>"""
    return body.encode("utf-8")


class _ReusableLoopbackHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class OAuthLoginService:
    """Manage PKCE sessions, optional Codex loopback callbacks, and code-to-token exchange."""

    _SESSION_TTL_SECONDS = 10 * 60
    _MAX_SESSIONS = 64

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._loopback_server: ThreadingHTTPServer | None = None
        self._loopback_session_id: str = ""

    @staticmethod
    def _generate_pkce() -> tuple[str, str]:
        from utils.pkce import generate_pkce

        return generate_pkce()

    @staticmethod
    def _validate_proxy_reference(raw_proxy: str) -> str:
        candidate = str(raw_proxy or "").strip()
        if not candidate or candidate.lower() == "global":
            return ""
        normalized_holder: list[str] = []

        def capture(normalized: list[str]) -> list[str]:
            normalized_holder.extend(normalized)
            return normalized

        try:
            proxy_management_service.mutate_assignment_references([(candidate, "")], capture)
        except ValueError as exc:
            raise OAuthLoginError(str(exc)) from exc
        return normalized_holder[0] if normalized_holder else ""

    def _stop_loopback_server_locked(self, *, mark_canceled: bool = False) -> None:
        server = self._loopback_server
        previous_sid = self._loopback_session_id
        self._loopback_server = None
        self._loopback_session_id = ""
        if mark_canceled and previous_sid:
            prev = self._sessions.get(previous_sid)
            if prev is not None and prev.get("state") == "waiting":
                prev["state"] = "canceled"
                prev["error"] = "已启动新的授权会话"
                prev["callback_listening"] = False
        if server is not None:
            threading.Thread(
                target=self._close_http_server,
                args=(server,),
                name="oauth-loopback-close",
                daemon=True,
            ).start()

    @staticmethod
    def _close_http_server(server: ThreadingHTTPServer) -> None:
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass

    def _purge_expired_locked(self) -> None:
        now = time.time()
        expired = [
            sid
            for sid, item in self._sessions.items()
            if now - float(item.get("created_at") or 0) > self._SESSION_TTL_SECONDS
        ]
        for sid in expired:
            if sid == self._loopback_session_id:
                self._stop_loopback_server_locked(mark_canceled=False)
            self._sessions.pop(sid, None)
        if len(self._sessions) > self._MAX_SESSIONS:
            ordered = sorted(self._sessions.items(), key=lambda kv: float(kv[1].get("created_at") or 0))
            for sid, _ in ordered[: len(self._sessions) - self._MAX_SESSIONS]:
                if sid == self._loopback_session_id:
                    self._stop_loopback_server_locked(mark_canceled=False)
                self._sessions.pop(sid, None)

    def _start_codex_loopback_locked(
        self,
        session_id: str,
        *,
        host: str = codex_oauth_callback_host,
        port: int = codex_oauth_callback_port,
    ) -> tuple[bool, str, int]:
        """Bind a temporary loopback listener on 127.0.0.1:1455 for Codex OAuth."""
        self._stop_loopback_server_locked(mark_canceled=True)
        service = self

        class CallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _send_html(self, status: int, ok: bool, title: str, detail: str) -> None:
                body = _callback_html(ok, title, detail)
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                parsed = urlparse(self.path or "/")
                if parsed.path == "/cancel":
                    service.cancel(session_id)
                    self.send_response(204)
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                if parsed.path not in _ALLOWED_CALLBACK_PATHS:
                    self.send_response(404)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(b"Not found")
                    return

                snapshot = service.get_session_status(session_id)
                if snapshot is None:
                    self._send_html(410, False, "授权会话已过期", "请返回控制台重新生成授权链接。")
                    return
                if snapshot["state"] in {"done", "failed", "canceled"}:
                    ok = snapshot["state"] == "done"
                    self._send_html(
                        200,
                        ok,
                        "授权已完成" if ok else "当前授权已结束",
                        "请返回 ChatGPT2API 控制台查看账号状态。",
                    )
                    return

                callback_url = f"http://localhost:{port}{self.path}"
                try:
                    result = service.complete_session_and_persist(
                        session_id,
                        callback_url,
                        from_loopback=True,
                    )
                except OAuthLoginError as exc:
                    self._send_html(400, False, "网页授权未完成", str(exc))
                    return
                except Exception as exc:
                    self._send_html(
                        500,
                        False,
                        "网页授权失败",
                        sanitize_diagnostic_text(exc, limit=200) or "请返回控制台重试。",
                    )
                    return

                label = str(result.get("account_label") or result.get("account_id") or "账号")
                quota_label = str(result.get("quota_label") or "").strip()
                extra = f"（生图额度：{quota_label}）" if quota_label else ""
                self._send_html(
                    200,
                    True,
                    "网页授权成功",
                    f"账号 {label} 已入池{extra}，可以关闭此标签页返回控制台。",
                )

        try:
            server = _ReusableLoopbackHTTPServer((host, port), CallbackHandler)
        except OSError as exc:
            blocked = "reserved" if exc.errno in {errno.EACCES, errno.EPERM} else "busy"
            return False, blocked, port

        actual_port = int(server.server_address[1])
        self._loopback_server = server
        self._loopback_session_id = session_id
        threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.1},
            name=f"oauth-loopback-{session_id[:8]}",
            daemon=True,
        ).start()
        return True, "", actual_port

    def start(
        self,
        email_hint: str = "",
        *,
        mode: OAuthMode = "codex",
        proxy: str = "",
        bind_proxy_to_account: bool = False,
        target_group_id: str | None = None,
        callback_port: int = codex_oauth_callback_port,
        enable_loopback: bool = True,
    ) -> dict[str, Any]:
        """Register a PKCE session and return the authorize URL & loopback status."""
        normalized_mode: OAuthMode = "platform" if str(mode or "").strip().lower() == "platform" else "codex"
        normalized_proxy = self._validate_proxy_reference(proxy)
        verifier, challenge = self._generate_pkce()
        session_id = uuid.uuid4().hex
        state = f"{session_id}.{secrets.token_urlsafe(16)}"
        email_hint = str(email_hint or "").strip()

        callback_listening = False
        callback_blocked = ""
        with self._lock:
            self._purge_expired_locked()
            if normalized_mode == "codex":
                actual_port = callback_port
                if enable_loopback:
                    callback_listening, callback_blocked, actual_port = self._start_codex_loopback_locked(
                        session_id,
                        port=callback_port,
                    )
                redirect_uri = (
                    f"http://localhost:{actual_port}/auth/callback"
                    if callback_port == 0 and callback_listening
                    else codex_oauth_redirect_uri
                )
                params: dict[str, str] = {
                    "response_type": "code",
                    "client_id": codex_oauth_client_id,
                    "redirect_uri": redirect_uri,
                    "scope": codex_oauth_scopes,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "id_token_add_organizations": "true",
                    "codex_cli_simplified_flow": "true",
                    "state": state,
                    "originator": "codex_cli_rs",
                }
                if email_hint:
                    params["login_hint"] = email_hint
                authorize_url = f"{codex_oauth_authorize_url}?{urlencode(params)}"
            else:
                redirect_uri = platform_oauth_redirect_uri
                params = {
                    "issuer": auth_base,
                    "client_id": platform_oauth_client_id,
                    "audience": platform_oauth_audience,
                    "redirect_uri": redirect_uri,
                    "device_id": str(uuid.uuid4()),
                    "screen_hint": "login_or_signup",
                    "max_age": "0",
                    "scope": "openid profile email offline_access",
                    "response_type": "code",
                    "response_mode": "query",
                    "state": state,
                    "nonce": secrets.token_urlsafe(32),
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "auth0Client": platform_auth0_client,
                }
                if email_hint:
                    params["login_hint"] = email_hint
                authorize_url = f"{auth_base}/api/accounts/authorize?{urlencode(params)}"

            self._sessions[session_id] = {
                "session_id": session_id,
                "mode": normalized_mode,
                "state": "waiting",
                "oauth_state": state,
                "code_verifier": verifier,
                "authorize_url": authorize_url,
                "redirect_uri": redirect_uri,
                "proxy": normalized_proxy,
                "bind_proxy_to_account": bool(bind_proxy_to_account),
                "target_group_id": target_group_id,
                "callback_listening": callback_listening,
                "callback_blocked": callback_blocked,
                "created_at": time.time(),
                "claimed": False,
                "account_id": "",
                "account_label": "",
                "plan_label": "",
                "quota_label": "",
                "added": 0,
                "skipped": 0,
                "synced": 0,
                "error": "",
                "events": [],
            }

        return {
            "session_id": session_id,
            "mode": normalized_mode,
            "authorize_url": authorize_url,
            "expires_in": str(self._SESSION_TTL_SECONDS),
            "redirect_uri_prefix": redirect_uri,
            "callback_listening": callback_listening,
            "callback_blocked": callback_blocked,
        }

    def get_session_status(self, session_id: str) -> dict[str, Any] | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        with self._lock:
            self._purge_expired_locked()
            item = self._sessions.get(sid)
            if item is None:
                return None
            return self._public_snapshot_locked(item)

    @staticmethod
    def _public_snapshot_locked(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "session_id": str(item.get("session_id") or ""),
            "mode": item.get("mode") or "codex",
            "state": item.get("state") or "waiting",
            "authorize_url": str(item.get("authorize_url") or ""),
            "redirect_uri_prefix": str(item.get("redirect_uri") or ""),
            "callback_listening": bool(item.get("callback_listening")),
            "callback_blocked": str(item.get("callback_blocked") or ""),
            "account_id": str(item.get("account_id") or ""),
            "account_label": str(item.get("account_label") or ""),
            "plan_label": str(item.get("plan_label") or ""),
            "quota_label": str(item.get("quota_label") or ""),
            "added": int(item.get("added") or 0),
            "skipped": int(item.get("skipped") or 0),
            "synced": int(item.get("synced") or 0),
            "error": str(item.get("error") or ""),
            "events": list(item.get("events") or []),
        }

    def cancel(self, session_id: str) -> dict[str, Any] | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        with self._lock:
            item = self._sessions.get(sid)
            if item is None:
                return None
            if sid == self._loopback_session_id:
                self._stop_loopback_server_locked(mark_canceled=False)
            if item.get("state") == "waiting":
                item["state"] = "canceled"
                item["error"] = "授权已取消"
            item["callback_listening"] = False
            return self._public_snapshot_locked(item)

    @staticmethod
    def _extract_code_from_callback(value: str) -> tuple[str, str]:
        raw = str(value or "").strip()
        if not raw:
            return "", ""
        parsed: dict[str, list[str]] | None = None
        if raw.startswith("http://") or raw.startswith("https://"):
            try:
                parsed = parse_qs(urlparse(raw).query)
            except Exception as exc:
                raise OAuthLoginError(f"无法解析 callback URL: {exc}") from exc
        elif "code=" in raw or "error=" in raw:
            parsed = parse_qs(raw.lstrip("?"))

        if parsed is not None:
            err = str((parsed.get("error_description") or parsed.get("error") or [""])[0]).strip()
            if err:
                raise OAuthLoginError(f"授权被拒绝：{err[:160]}")
            code = str((parsed.get("code") or [""])[0]).strip()
            state = str((parsed.get("state") or [""])[0]).strip()
            if not code:
                raise OAuthLoginError("callback URL 中缺少 code 参数，请粘贴完整跳转地址")
            return code, state

        if any(ch.isspace() for ch in raw) or len(raw) < 8:
            raise OAuthLoginError("请粘贴完整的回调链接或有效授权码")
        return raw, ""

    def _resolve_session_for_callback(
        self,
        session_id: str,
        callback: str,
    ) -> tuple[str, dict[str, Any], str]:
        body_sid = str(session_id or "").strip()
        code, state = self._extract_code_from_callback(callback)
        if not code:
            raise OAuthLoginError("缺少 code 或 callback URL")

        state_sid = state.split(".", 1)[0] if state and "." in state else ""
        candidate_sids = [sid for sid in (state_sid, body_sid) if sid]
        if not candidate_sids:
            raise OAuthLoginError("既未提供 session_id，callback URL 中也未携带 state")

        with self._lock:
            self._purge_expired_locked()
            session: dict[str, Any] | None = None
            picked_sid = ""
            for sid in candidate_sids:
                cur = self._sessions.get(sid)
                if cur is not None:
                    session = cur
                    picked_sid = sid
                    break
            if session is None:
                raise OAuthLoginError("OAuth 会话已过期或不存在，请重新生成授权链接")

            expected_state = str(session.get("oauth_state") or "")
            if state and expected_state and not hmac.compare_digest(state, expected_state):
                raise OAuthLoginError(
                    "state 不匹配：可能生成了新的授权链接但回调来自旧窗口，请重新生成授权链接"
                )
            if session.get("state") == "canceled":
                raise OAuthLoginError("当前 OAuth 会话已取消，请重新生成授权链接")
            if session.get("claimed"):
                raise OAuthLoginError("该授权会话正在处理或已完成，请勿重复提交")
            session["claimed"] = True
            session["state"] = "exchanging"
            snapshot = dict(session)
        return picked_sid, snapshot, code

    def finish(
        self,
        session_id: str,
        callback: str,
        *,
        proxy: str | None = None,
    ) -> dict[str, Any]:
        """Exchange callback code for token bundle without persisting to AccountService."""
        picked_sid, session, code = self._resolve_session_for_callback(session_id, callback)
        effective_proxy = (
            self._validate_proxy_reference(proxy)
            if proxy is not None
            else str(session.get("proxy") or "")
        )
        mode: OAuthMode = session.get("mode") or "platform"
        try:
            tokens = self._exchange_code(
                mode=mode,
                code=code,
                code_verifier=str(session.get("code_verifier") or ""),
                redirect_uri=str(session.get("redirect_uri") or ""),
                proxy=effective_proxy,
            )
        except Exception:
            with self._lock:
                cur = self._sessions.get(picked_sid)
                if cur is not None:
                    cur["claimed"] = False
                    cur["state"] = "waiting"
            raise

        with self._lock:
            if picked_sid == self._loopback_session_id:
                self._stop_loopback_server_locked(mark_canceled=False)
            self._sessions.pop(picked_sid, None)
        return {
            **tokens,
            "mode": mode,
            "proxy": effective_proxy,
            "bind_proxy_to_account": bool(session.get("bind_proxy_to_account")),
            "target_group_id": session.get("target_group_id"),
        }

    def complete_session_and_persist(
        self,
        session_id: str,
        callback: str,
        *,
        target_group_id: str | None = None,
        proxy: str | None = None,
        bind_proxy_to_account: bool | None = None,
        from_loopback: bool = False,
    ) -> dict[str, Any]:
        """Exchange callback, upsert account, sync plan/quota, and finalize session status."""
        picked_sid, session, code = self._resolve_session_for_callback(session_id, callback)
        mode: OAuthMode = session.get("mode") or "codex"
        effective_proxy = (
            self._validate_proxy_reference(proxy)
            if proxy is not None
            else str(session.get("proxy") or "")
        )
        effective_bind_proxy = (
            bool(bind_proxy_to_account)
            if bind_proxy_to_account is not None
            else bool(session.get("bind_proxy_to_account"))
        )
        effective_group_id = (
            target_group_id
            if target_group_id is not None
            else session.get("target_group_id")
        )

        try:
            tokens = self._exchange_code(
                mode=mode,
                code=code,
                code_verifier=str(session.get("code_verifier") or ""),
                redirect_uri=str(session.get("redirect_uri") or ""),
                proxy=effective_proxy,
            )
        except Exception as exc:
            with self._lock:
                cur = self._sessions.get(picked_sid)
                if cur is not None:
                    if from_loopback:
                        cur["state"] = "failed"
                        cur["error"] = sanitize_diagnostic_text(exc, limit=240)
                        cur["callback_listening"] = False
                        if picked_sid == self._loopback_session_id:
                            self._stop_loopback_server_locked(mark_canceled=False)
                    else:
                        cur["claimed"] = False
                        cur["state"] = "waiting"
            raise

        identity = extract_oauth_identity(
            access_token=tokens["access_token"],
            id_token=tokens.get("id_token") or "",
        )
        source_type = "codex" if mode == "codex" else "web"
        payload: dict[str, Any] = {
            "access_token": tokens["access_token"],
            "refresh_token": tokens["refresh_token"],
            "id_token": tokens.get("id_token") or "",
            "oauth_client_id": tokens["oauth_client_id"],
            "source_type": source_type,
        }
        if identity.get("email"):
            payload["email"] = identity["email"]
        if identity.get("account_id"):
            payload["account_id"] = identity["account_id"]
        if identity.get("user_id"):
            payload["user_id"] = identity["user_id"]
        if identity.get("plan_type"):
            payload["type"] = identity["plan_type"]
        if effective_group_id is not None:
            payload["group_id"] = effective_group_id
        if effective_bind_proxy and effective_proxy:
            payload["proxy"] = effective_proxy

        upsert_result = account_service.upsert_authenticated_account(
            payload,
            match_by_email=bool(identity.get("email")),
        )
        account_id = str(upsert_result.get("management_id") or "").strip()
        active_token = str(upsert_result.get("access_token") or tokens["access_token"]).strip()
        created = bool(upsert_result.get("created"))
        account_obj = upsert_result.get("account") or {}
        account_label = str(account_obj.get("email") or identity.get("email") or account_id).strip()

        synced = 0
        sync_error = ""
        try:
            synced_account = account_service.fetch_remote_info(
                active_token,
                event="oauth_login_sync",
                remove_invalid=False,
                allow_refresh_token_exchange=False,
                preflight_refresh=False,
                proxy_override="" if effective_bind_proxy else effective_proxy,
            )
            if synced_account is not None:
                synced = 1
                account_obj = synced_account
                account_label = str(account_obj.get("email") or account_label).strip()
        except Exception as exc:
            sync_error = sanitize_diagnostic_text(
                exc,
                sensitive_values=(tokens["access_token"], tokens["refresh_token"], tokens.get("id_token")),
                proxy_values=(effective_proxy,),
                limit=240,
            )

        quota_unknown = bool(account_obj.get("image_quota_unknown"))
        quota_val = max(0, int(account_obj.get("quota") or 0))
        quota_label = "未知" if quota_unknown else str(quota_val)
        plan_label = str(account_obj.get("type") or identity.get("plan_type") or "").strip()
        events = normalize_account_operation_events(
            [
                {
                    "account_id": account_id,
                    "account_label": account_label,
                    "action": "oauth_login",
                    "status": "success",
                    "message": (
                        f"网页 OAuth 授权成功并同步额度（{quota_label}）"
                        if synced
                        else f"网页 OAuth 授权成功，额度同步失败：{sync_error}"
                        if sync_error
                        else "网页 OAuth 授权成功，账号已保存"
                    ),
                }
            ]
        )

        with self._lock:
            if picked_sid == self._loopback_session_id:
                self._stop_loopback_server_locked(mark_canceled=False)
            cur = self._sessions.get(picked_sid)
            if cur is not None:
                cur.update(
                    {
                        "state": "done",
                        "callback_listening": False,
                        "account_id": account_id,
                        "account_label": account_label,
                        "plan_label": plan_label,
                        "quota_label": quota_label,
                        "added": 1 if created else 0,
                        "skipped": 0 if created else 1,
                        "synced": synced,
                        "error": sync_error,
                        "events": events,
                    }
                )
                snapshot = self._public_snapshot_locked(cur)
            else:
                snapshot = {
                    "session_id": picked_sid,
                    "mode": mode,
                    "state": "done",
                    "account_id": account_id,
                    "account_label": account_label,
                    "plan_label": plan_label,
                    "quota_label": quota_label,
                    "added": 1 if created else 0,
                    "skipped": 0 if created else 1,
                    "synced": synced,
                    "error": sync_error,
                    "events": events,
                }
        return snapshot

    @staticmethod
    def _build_session_kwargs(profile: ProxyRuntimeProfile) -> dict[str, Any]:
        return proxy_settings.build_session_kwargs_from_profile(
            profile,
            impersonate="chrome",
            verify=not profile.skip_ssl_verify,
            curl_options={
                CurlOpt.PROXY: profile.proxy_url,
                CurlOpt.NOPROXY: "",
            },
        )

    @classmethod
    def _exchange_code(
        cls,
        *,
        mode: OAuthMode,
        code: str,
        code_verifier: str,
        redirect_uri: str,
        proxy: str = "",
    ) -> dict[str, str]:
        profile = (
            proxy_settings.get_profile(account={"proxy": proxy}, upstream=True)
            if proxy
            else proxy_settings.get_profile(upstream=True)
        )
        session = requests.Session(**cls._build_session_kwargs(profile))
        try:
            if mode == "codex":
                response = session.post(
                    codex_oauth_token_url,
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Accept": "application/json",
                        "User-Agent": codex_oauth_user_agent,
                    },
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": redirect_uri or codex_oauth_redirect_uri,
                        "client_id": codex_oauth_client_id,
                        "code_verifier": code_verifier,
                    },
                    timeout=60,
                    allow_redirects=False,
                )
                client_id = codex_oauth_client_id
            else:
                response = session.post(
                    f"{auth_base}/api/accounts/oauth/token",
                    headers={
                        **common_headers,
                        "referer": f"{platform_base}/",
                        "origin": platform_base,
                        "auth0-client": platform_auth0_client,
                        "sec-ch-ua": sec_ch_ua,
                        "user-agent": user_agent,
                    },
                    json={
                        "client_id": platform_oauth_client_id,
                        "code_verifier": code_verifier,
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": redirect_uri or platform_oauth_redirect_uri,
                    },
                    timeout=60,
                    allow_redirects=False,
                )
                client_id = platform_oauth_client_id
        except Exception as exc:
            detail = sanitize_diagnostic_text(
                exc,
                sensitive_values=(code, code_verifier),
                proxy_values=(profile.proxy_url, proxy),
                limit=240,
            )
            raise OAuthLoginError(f"换取 OAuth 令牌网络异常：{detail}") from exc
        finally:
            session.close()

        try:
            data = response.json() if getattr(response, "text", "") else {}
        except Exception:
            data = {}

        status_code = int(getattr(response, "status_code", 0) or 0)
        if status_code != 200 or not isinstance(data, dict) or not data.get("access_token"):
            detail = ""
            if isinstance(data, dict):
                detail = str(
                    data.get("error_description")
                    or data.get("error")
                    or data.get("message")
                    or ""
                )
            if not detail:
                detail = str(getattr(response, "text", "") or "")[:240]
            detail = sanitize_diagnostic_text(
                detail,
                sensitive_values=(code, code_verifier),
                proxy_values=(profile.proxy_url, proxy),
                limit=240,
            )
            raise OAuthLoginError(
                f"OpenAI 拒绝换取令牌 (HTTP {status_code}){'：' + detail if detail else ''}"
            )

        access_token = str(data.get("access_token") or "").strip()
        refresh_token = str(data.get("refresh_token") or "").strip()
        id_token = str(data.get("id_token") or "").strip()

        if not access_token:
            raise OAuthLoginError("OpenAI 返回的 access_token 为空")
        if not refresh_token:
            raise OAuthLoginError(
                "OpenAI 未返回 refresh_token（可能授权范围缺少 offline_access 或 code 已使用）"
            )

        return {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "id_token": id_token,
            "oauth_client_id": client_id,
        }


oauth_login_service = OAuthLoginService()
