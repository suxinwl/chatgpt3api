"""Shared OpenAI OAuth protocol constants, TOTP calculation, and token identity helpers."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import struct
import time
from typing import Literal


auth_base = "https://auth.openai.com"
platform_base = "https://platform.openai.com"
platform_oauth_client_id = "app_2SKx67EdpoN0G6j64rFvigXD"
platform_oauth_redirect_uri = f"{platform_base}/auth/callback"
platform_oauth_audience = "https://api.openai.com/v1"
platform_auth0_client = "eyJuYW1lIjoiYXV0aDAtc3BhLWpzIiwidmVyc2lvbiI6IjEuMjEuMCJ9"

codex_oauth_client_id = "app_EMoamEEZ73f0CkXaXp7hrann"
codex_oauth_authorize_url = f"{auth_base}/oauth/authorize"
codex_oauth_token_url = f"{auth_base}/oauth/token"
codex_oauth_scopes = (
    "openid profile email offline_access api.connectors.read api.connectors.invoke"
)
codex_oauth_callback_host = "127.0.0.1"
codex_oauth_callback_port = 1455
codex_oauth_redirect_uri = f"http://localhost:{codex_oauth_callback_port}/auth/callback"
codex_oauth_user_agent = "codex_cli_rs/0.164.0"

KNOWN_OAUTH_CLIENT_IDS = frozenset({platform_oauth_client_id, codex_oauth_client_id})
OAuthClientType = Literal["platform", "codex", "unknown"]

user_agent = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/145.0.0.0 Safari/537.36"
)
sec_ch_ua = '"Chromium";v="145", "Google Chrome";v="145", "Not/A)Brand";v="99"'
sec_ch_ua_full_version_list = (
    '"Chromium";v="145.0.0.0", '
    '"Google Chrome";v="145.0.0.0", '
    '"Not/A)Brand";v="99.0.0.0"'
)

common_headers = {
    "accept": "application/json",
    "accept-encoding": "gzip, deflate, br",
    "accept-language": "en-US,en;q=0.9",
    "cache-control": "no-cache",
    "connection": "keep-alive",
    "content-type": "application/json",
    "dnt": "1",
    "origin": auth_base,
    "priority": "u=1, i",
    "sec-gpc": "1",
    "sec-ch-ua": sec_ch_ua,
    "sec-ch-ua-arch": '"x86_64"',
    "sec-ch-ua-bitness": '"64"',
    "sec-ch-ua-full-version-list": sec_ch_ua_full_version_list,
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-model": '""',
    "sec-ch-ua-platform": '"Windows"',
    "sec-ch-ua-platform-version": '"10.0.0"',
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-origin",
    "user-agent": user_agent,
}

_BASE32_SECRET_RE = re.compile(r"^[A-Z2-7]+=*$")


def normalize_oauth_client_id(value: object) -> str | None:
    raw = str(value or "").strip()
    if raw in KNOWN_OAUTH_CLIENT_IDS:
        return raw
    return None


def oauth_client_type(value: object) -> OAuthClientType:
    normalized = normalize_oauth_client_id(value)
    if normalized == codex_oauth_client_id:
        return "codex"
    if normalized == platform_oauth_client_id:
        return "platform"
    return "unknown"


def normalize_totp_secret(secret: object) -> str:
    """Normalize a Base32 TOTP secret by removing whitespace/dashes and uppercasing."""
    return re.sub(r"[\s-]+", "", str(secret or "")).upper()


def is_valid_totp_secret(secret: object) -> bool:
    normalized = normalize_totp_secret(secret)
    if not normalized:
        return False
    if not _BASE32_SECRET_RE.fullmatch(normalized):
        return False
    unpadded = normalized.rstrip("=")
    if len(unpadded) < 16:
        return False
    try:
        padded = unpadded + "=" * ((8 - len(unpadded) % 8) % 8)
        base64.b32decode(padded, casefold=False)
    except (binascii.Error, ValueError):
        return False
    return True


def generate_totp_code(secret: str, *, now_seconds: float | None = None) -> str:
    """Calculate a 6-digit RFC 6238 TOTP code from a Base32 secret."""
    normalized = normalize_totp_secret(secret).rstrip("=")
    if not normalized or not _BASE32_SECRET_RE.fullmatch(normalized):
        raise ValueError("invalid Base32 TOTP secret")
    padded = normalized + "=" * ((8 - len(normalized) % 8) % 8)
    key = base64.b32decode(padded, casefold=False)
    timestamp = time.time() if now_seconds is None else float(now_seconds)
    counter = int(timestamp // 30)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[19] & 0x0F
    code = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f"{code:06d}"


def decode_jwt_payload_unverified(token: object) -> dict[str, object]:
    """Safely decode a JWT payload JSON without cryptographic signature verification."""
    try:
        parts = str(token or "").split(".")
        if len(parts) != 3 or not parts[1] or len(parts[1]) > 65536:
            return {}
        padded = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        return decoded if isinstance(decoded, dict) else {}
    except Exception:
        return {}


def extract_oauth_identity(
    *,
    access_token: str = "",
    id_token: str = "",
) -> dict[str, str]:
    """Extract normalized email, plan_type, user_id, and account_id from JWT claims."""
    id_claims = decode_jwt_payload_unverified(id_token)
    access_claims = decode_jwt_payload_unverified(access_token)
    auth_claims = (
        access_claims.get("https://api.openai.com/auth")
        if isinstance(access_claims.get("https://api.openai.com/auth"), dict)
        else id_claims.get("https://api.openai.com/auth")
        if isinstance(id_claims.get("https://api.openai.com/auth"), dict)
        else {}
    )
    profile_claims = (
        access_claims.get("https://api.openai.com/profile")
        if isinstance(access_claims.get("https://api.openai.com/profile"), dict)
        else id_claims.get("https://api.openai.com/profile")
        if isinstance(id_claims.get("https://api.openai.com/profile"), dict)
        else {}
    )
    email = str(
        id_claims.get("email")
        or profile_claims.get("email")
        or access_claims.get("email")
        or ""
    ).strip().lower()
    plan_type = str(
        auth_claims.get("chatgpt_plan_type")
        or id_claims.get("chatgpt_plan_type")
        or ""
    ).strip().lower()
    account_id = str(
        auth_claims.get("chatgpt_account_id")
        or access_claims.get("chatgpt_account_id")
        or id_claims.get("chatgpt_account_id")
        or ""
    ).strip()
    user_id = str(
        auth_claims.get("chatgpt_user_id")
        or auth_claims.get("user_id")
        or access_claims.get("sub")
        or id_claims.get("sub")
        or ""
    ).strip()
    return {
        "email": email,
        "plan_type": plan_type,
        "account_id": account_id,
        "user_id": user_id,
    }
