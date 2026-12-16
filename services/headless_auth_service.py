"""In-process headless HTTP OAuth + TOTP login service for Upstream Accounts.

Adapted from yang0/magpie-gptfree/python/auth_worker.py (MIT license) to run
natively inside ChatGPT2API using curl_cffi, utils.pkce, utils.sentinel, and
the platform's Proxy Reference egress rules.
"""

from __future__ import annotations

import secrets
import threading
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from curl_cffi import CurlOpt, requests

from services.openai_oauth import (
    auth_base,
    generate_totp_code,
    platform_auth0_client,
    platform_base,
    platform_oauth_audience,
    platform_oauth_client_id,
    platform_oauth_redirect_uri,
    sec_ch_ua,
    user_agent,
)
from services.proxy_service import ProxyRuntimeProfile, proxy_settings
from utils.diagnostics import sanitize_diagnostic_text
from utils.pkce import generate_pkce
from utils.sentinel import build_sentinel_token


class HeadlessAuthError(RuntimeError):
    """Structured, sanitized error raised when headless HTTP OAuth login fails."""

    def __init__(self, code: str, message: str, *, status_code: int | None = None) -> None:
        self.code = str(code or "headless_auth_failed").strip()
        self.status_code = status_code
        super().__init__(str(message or self.code).strip())


class HeadlessAuthCancelledError(HeadlessAuthError):
    """Raised when an active batch import cancellation aborts login."""

    def __init__(self) -> None:
        super().__init__("cancelled", "后台登录已取消")


@dataclass(frozen=True)
class HeadlessAuthResult:
    email: str
    access_token: str
    refresh_token: str
    id_token: str
    oauth_client_id: str = platform_oauth_client_id
    expires_in: int | None = None


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise HeadlessAuthCancelledError()


def _extract_code_from_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw or "code=" not in raw:
        return ""
    parsed = parse_qs(urlparse(raw).query)
    return str((parsed.get("code") or [""])[0]).strip()


def _response_error_summary(response: Any) -> str:
    try:
        payload = response.json() if getattr(response, "text", "") else {}
    except Exception:
        payload = {}
    if isinstance(payload, dict):
        for key in ("error_description", "detail", "message"):
            value = str(payload.get(key) or "").strip()
            if value:
                return value
        error = payload.get("error")
        if isinstance(error, dict):
            value = str(error.get("message") or error.get("code") or "").strip()
            if value:
                return value
        if isinstance(error, str) and error.strip():
            return error.strip()
    return ""


def _build_headless_session_kwargs(profile: ProxyRuntimeProfile) -> dict[str, Any]:
    return proxy_settings.build_session_kwargs_from_profile(
        profile,
        impersonate="chrome110",
        verify=not profile.skip_ssl_verify,
        curl_options={
            CurlOpt.PROXY: profile.proxy_url,
            CurlOpt.NOPROXY: "",
        },
    )


def login_with_password_and_totp(
    email: str,
    password: str,
    totp_secret: str = "",
    *,
    account: dict[str, Any] | None = None,
    proxy: str = "",
    proxy_profile: ProxyRuntimeProfile | None = None,
    cancel_event: threading.Event | None = None,
    timeout_secs: float = 30.0,
) -> HeadlessAuthResult:
    """Authenticate an Upstream Account via OpenAI Platform HTTP OAuth + TOTP."""
    normalized_email = str(email or "").strip().lower()
    raw_password = str(password or "")
    raw_totp = str(totp_secret or "").strip()
    if not normalized_email or not raw_password:
        raise HeadlessAuthError("missing_credentials", "缺少邮箱或密码，无法执行后台登录")

    _check_cancelled(cancel_event)

    profile = proxy_profile or proxy_settings.get_profile(
        account=account,
        proxy=proxy,
        upstream=True,
    )
    sensitive_values = tuple(v for v in (raw_password, raw_totp) if v)
    proxy_values = tuple(v for v in (profile.proxy_url, proxy) if v)

    def sanitize(value: object, *, limit: int = 240) -> str:
        return sanitize_diagnostic_text(
            value,
            sensitive_values=sensitive_values,
            proxy_values=proxy_values,
            limit=limit,
        )

    session = requests.Session(**_build_headless_session_kwargs(profile))
    device_id = str(uuid.uuid4())
    code_verifier, code_challenge = generate_pkce()

    try:
        session.cookies.set("oai-did", device_id, domain=".auth.openai.com")
        session.cookies.set("oai-did", device_id, domain="auth.openai.com")

        # 1. Start OAuth authorize session
        _check_cancelled(cancel_event)
        params = {
            "issuer": auth_base,
            "client_id": platform_oauth_client_id,
            "audience": platform_oauth_audience,
            "redirect_uri": platform_oauth_redirect_uri,
            "device_id": device_id,
            "screen_hint": "login_or_signup",
            "max_age": "0",
            "login_hint": normalized_email,
            "scope": "openid profile email offline_access",
            "response_type": "code",
            "response_mode": "query",
            "state": secrets.token_urlsafe(32),
            "nonce": secrets.token_urlsafe(32),
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "auth0Client": platform_auth0_client,
        }
        authorize_url = f"{auth_base}/api/accounts/authorize?{urlencode(params)}"
        try:
            auth_resp = session.get(
                authorize_url,
                headers={"user-agent": user_agent},
                allow_redirects=True,
                timeout=timeout_secs,
            )
        except Exception as exc:
            raise HeadlessAuthError(
                "authorize_network_error",
                f"授权初始化网络异常：{sanitize(exc)}",
            ) from exc

        auth_status = int(getattr(auth_resp, "status_code", 0) or 0)
        if auth_status not in (200, 302):
            raise HeadlessAuthError(
                f"authorize_failed_{auth_status}",
                f"授权初始化失败 (HTTP {auth_status})",
                status_code=auth_status,
            )

        # 2. Password verification with Sentinel token
        _check_cancelled(cancel_event)
        login_headers = {
            "accept": "application/json",
            "accept-language": "zh-CN,zh;q=0.9",
            "content-type": "application/json",
            "origin": auth_base,
            "priority": "u=1, i",
            "user-agent": user_agent,
            "sec-ch-ua": sec_ch_ua,
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
            "referer": f"{auth_base}/email-verification",
            "oai-device-id": device_id,
        }

        try:
            sentinel_val, oai_sc_val = build_sentinel_token(
                session,
                device_id,
                "password_verify",
                user_agent=user_agent,
                sec_ch_ua=sec_ch_ua,
            )
            login_headers["openai-sentinel-token"] = sentinel_val
            if oai_sc_val:
                session.cookies.set("oai-sc", oai_sc_val, domain=".openai.com")
        except Exception:
            pass

        try:
            login_resp = session.post(
                f"{auth_base}/api/accounts/password/verify",
                headers=login_headers,
                json={"password": raw_password},
                timeout=timeout_secs,
            )
        except Exception as exc:
            raise HeadlessAuthError(
                "password_verify_network_error",
                f"密码验证网络异常：{sanitize(exc)}",
            ) from exc

        login_status = int(getattr(login_resp, "status_code", 0) or 0)
        if login_status != 200:
            detail = sanitize(_response_error_summary(login_resp))
            raise HeadlessAuthError(
                f"password_verify_failed_{login_status}",
                f"密码验证失败 (HTTP {login_status}){'：' + detail if detail else ''}",
                status_code=login_status,
            )

        try:
            login_data = login_resp.json() if getattr(login_resp, "text", "") else {}
        except Exception:
            login_data = {}
        if not isinstance(login_data, dict):
            login_data = {}

        auth_code = _extract_code_from_url(str(login_data.get("continue_url") or ""))

        # 3. Handle MFA / TOTP challenge if prompted
        if not auth_code:
            page_info = login_data.get("page") if isinstance(login_data.get("page"), dict) else {}
            page_type = str(page_info.get("type") or "").strip()
            if page_type == "mfa_challenge":
                _check_cancelled(cancel_event)
                payload_info = (
                    page_info.get("payload")
                    if isinstance(page_info.get("payload"), dict)
                    else {}
                )
                factor_id = str(payload_info.get("factor_id") or "").strip()
                if not factor_id:
                    factors = payload_info.get("factors")
                    if isinstance(factors, list) and factors and isinstance(factors[0], dict):
                        factor_id = str(factors[0].get("id") or "").strip()
                if not factor_id:
                    raise HeadlessAuthError(
                        "mfa_challenge_no_factor_id",
                        "上游要求 2FA 验证但未返回 factor_id",
                    )
                if not raw_totp:
                    raise HeadlessAuthError(
                        "mfa_challenge_requires_totp_secret",
                        "账号已开启 2FA，但未提供 TOTP 密钥",
                    )
                try:
                    totp_code = generate_totp_code(raw_totp)
                except ValueError as exc:
                    raise HeadlessAuthError(
                        "invalid_totp_secret_base32",
                        "2FA 密钥不是合法的 Base32 TOTP Secret",
                    ) from exc

                mfa_headers = dict(login_headers)
                try:
                    mfa_sentinel, mfa_sc = build_sentinel_token(
                        session,
                        device_id,
                        "verify_mfa",
                        user_agent=user_agent,
                        sec_ch_ua=sec_ch_ua,
                    )
                    mfa_headers["openai-sentinel-token"] = mfa_sentinel
                    if mfa_sc:
                        session.cookies.set("oai-sc", mfa_sc, domain=".openai.com")
                except Exception:
                    pass
                mfa_headers["referer"] = f"{auth_base}/mfa-challenge/{factor_id}"

                try:
                    mfa_resp = session.post(
                        f"{auth_base}/api/accounts/mfa/verify",
                        headers=mfa_headers,
                        json={
                            "id": factor_id,
                            "type": "totp",
                            "code": totp_code,
                        },
                        timeout=timeout_secs,
                    )
                except Exception as exc:
                    raise HeadlessAuthError(
                        "mfa_verify_network_error",
                        f"2FA 验证网络异常：{sanitize(exc)}",
                    ) from exc

                mfa_status = int(getattr(mfa_resp, "status_code", 0) or 0)
                if mfa_status != 200:
                    detail = sanitize(_response_error_summary(mfa_resp))
                    raise HeadlessAuthError(
                        f"mfa_verify_failed_{mfa_status}",
                        f"2FA 验证失败 (HTTP {mfa_status}){'：' + detail if detail else ''}",
                        status_code=mfa_status,
                    )

                try:
                    mfa_data = mfa_resp.json() if getattr(mfa_resp, "text", "") else {}
                except Exception:
                    mfa_data = {}
                if isinstance(mfa_data, dict):
                    auth_code = _extract_code_from_url(str(mfa_data.get("continue_url") or ""))
            elif page_type:
                raise HeadlessAuthError(
                    f"unsupported_auth_challenge_{page_type}",
                    f"账号触发额外验证页面（{sanitize(page_type, limit=60)}），后台登录无法自动完成",
                )

        if not auth_code:
            raise HeadlessAuthError(
                "no_auth_code_obtained",
                "登录流程未返回授权码，请检查账号状态、2FA 或代理",
            )

        # 4. Exchange authorization code for Platform OAuth token bundle
        _check_cancelled(cancel_event)
        token_headers = {
            "accept": "*/*",
            "accept-language": "zh-CN,zh;q=0.9",
            "auth0-client": platform_auth0_client,
            "cache-control": "no-cache",
            "content-type": "application/json",
            "origin": platform_base,
            "pragma": "no-cache",
            "priority": "u=1, i",
            "referer": f"{platform_base}/",
            "sec-ch-ua": sec_ch_ua,
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-site",
            "user-agent": user_agent,
        }
        token_payload = {
            "client_id": platform_oauth_client_id,
            "code_verifier": code_verifier,
            "grant_type": "authorization_code",
            "code": auth_code,
            "redirect_uri": platform_oauth_redirect_uri,
        }
        try:
            token_resp = session.post(
                f"{auth_base}/api/accounts/oauth/token",
                headers=token_headers,
                json=token_payload,
                timeout=max(timeout_secs, 60.0),
            )
        except Exception as exc:
            raise HeadlessAuthError(
                "token_exchange_network_error",
                f"换取令牌网络异常：{sanitize(exc)}",
            ) from exc

        token_status = int(getattr(token_resp, "status_code", 0) or 0)
        if token_status != 200:
            detail = sanitize(_response_error_summary(token_resp))
            raise HeadlessAuthError(
                f"token_exchange_failed_{token_status}",
                f"换取 OAuth 令牌失败 (HTTP {token_status}){'：' + detail if detail else ''}",
                status_code=token_status,
            )

        try:
            token_data = token_resp.json() if getattr(token_resp, "text", "") else {}
        except Exception:
            token_data = {}
        if not isinstance(token_data, dict):
            token_data = {}

        access_token = str(token_data.get("access_token") or "").strip()
        refresh_token = str(token_data.get("refresh_token") or "").strip()
        id_token = str(token_data.get("id_token") or "").strip()
        if not access_token:
            raise HeadlessAuthError("empty_access_token", "上游未返回有效的 access_token")

        raw_expires_in = token_data.get("expires_in")
        try:
            expires_in = int(raw_expires_in) if raw_expires_in is not None else None
        except (TypeError, ValueError):
            expires_in = None

        return HeadlessAuthResult(
            email=normalized_email,
            access_token=access_token,
            refresh_token=refresh_token,
            id_token=id_token,
            oauth_client_id=platform_oauth_client_id,
            expires_in=expires_in,
        )
    finally:
        session.close()
