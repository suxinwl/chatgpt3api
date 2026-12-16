"""Authoritative parser and preview projector for batch credential text imports.

Supports all 5 account-line formats adapted from yang0/magpie-gptfree (MIT):
1. Standard 3-field:     email----password----totp_secret
2. With mail link:       email----password----totp_secret----https://mail.xxx/...
3. With JWT token:       email----password----totp_secret----eyJhbGci...
4. 5-field JWT + RT/URL: email----password----totp_secret----eyJhbGci...----rt_...
5. No 2FA (2-field):     email----password

Both `----` and `---` (and mixed 3+-dash separators) are accepted.
Preview and validation responses never echo passwords, TOTP secrets, JWTs,
refresh tokens, or mailbox URLs.
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlparse

from contracts.account_import import (
    CredentialImportFormat,
    CredentialImportPreviewError,
    CredentialImportPreviewResponse,
    CredentialImportPreviewRow,
    CredentialTokenState,
)
from services.openai_oauth import (
    decode_jwt_payload_unverified,
    is_valid_totp_secret,
    normalize_totp_secret,
)


MAX_IMPORT_BYTES = 1024 * 1024  # 1 MiB UTF-8
MAX_IMPORT_ACCOUNTS = 100
MAX_PREVIEW_ERRORS = 100
_MAX_EMAIL_LEN = 254
_MAX_PASSWORD_LEN = 512
_MAX_FIELD_LEN = 8192

_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_JWT_RE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")
_SEPARATOR_RE = re.compile(r"-{3,}")
_BEARER_PREFIX_RE = re.compile(r"^Bearer\s+", re.IGNORECASE)
_HTTP_PREFIX_RE = re.compile(r"^https?://", re.IGNORECASE)
_WHITESPACE_OR_CTRL_RE = re.compile(r"[\r\n\0\s]")
_PASSWORD_CTRL_RE = re.compile(r"[\r\n\0]")

_FORMAT_LABELS: dict[CredentialImportFormat, str] = {
    "standard": "邮箱 + 密码 + 2FA",
    "mail_link": "附邮箱链接",
    "access_token": "附带 JWT Token",
    "no_2fa": "邮箱 + 密码（无 2FA）",
}

_TOKEN_STATE_LABELS: dict[CredentialTokenState, str] = {
    "unexpired_unverified": "Token 待验证复用",
    "expired": "Token 已过期 · 将自动登录",
    "not_yet_valid": "Token 尚未生效 · 将自动登录",
    "unknown": "Token 有效期未知 · 将自动登录",
    "invalid": "Token 格式异常",
}


class CredentialParseLimitError(ValueError):
    """Raised when input size or valid account count exceeds safe batch limits."""


@dataclass(frozen=True)
class ParsedCredentialRow:
    line: int
    email: str
    password: str
    totp_secret: str
    kind: CredentialImportFormat
    access_token: str = ""
    refresh_token: str = ""
    token_state: CredentialTokenState | None = None
    has_mail_link: bool = False
    has_refresh_token: bool = False


@dataclass(frozen=True)
class ParsedCredentialError:
    line: int
    reason: str


@dataclass(frozen=True)
class ParsedCredentialBatch:
    accounts: tuple[ParsedCredentialRow, ...]
    errors: tuple[ParsedCredentialError, ...]
    duplicates: int


def split_account_line(line: str) -> list[str]:
    """Split on at most the first three 3+-dash separators.

    Any dashes inside the trailing URL/token/5th field stay inside column 4 so
    URLs with embedded `---` or `----` are never broken prematurely.
    """
    fields: list[str] = []
    start = 0
    for match in _SEPARATOR_RE.finditer(line):
        if len(fields) >= 3:
            break
        fields.append(line[start : match.start()].strip())
        start = match.end()
    fields.append(line[start:].strip())
    return fields


def mask_email(email: str) -> str:
    """Return a masked display email (e.g. `al***@example.com`)."""
    local, sep, domain = str(email or "").partition("@")
    if not sep or not domain:
        return "***"
    if len(local) <= 2:
        return f"*@{domain}"
    return f"{local[:2]}***@{domain}"


def inspect_jwt_state(
    token: str,
    *,
    now_seconds: float | None = None,
) -> CredentialTokenState:
    """Inspect local JWT structure & timestamps without trusting cryptographic validity."""
    if not isinstance(token, str) or len(token) > _MAX_FIELD_LEN or not _JWT_RE.fullmatch(token):
        return "invalid"
    payload = decode_jwt_payload_unverified(token)
    if not payload:
        return "invalid"
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool) or not math.isfinite(exp):
        return "unknown"
    now = int(time.time() if now_seconds is None else now_seconds)
    if exp <= now + 120:
        return "expired"
    nbf = payload.get("nbf")
    if isinstance(nbf, (int, float)) and not isinstance(nbf, bool) and math.isfinite(nbf):
        if nbf > now + 60:
            return "not_yet_valid"
    return "unexpired_unverified"


def _validate_safe_http_url(raw: str, error_label: str) -> str | None:
    if not raw or len(raw) > _MAX_FIELD_LEN:
        return error_label
    try:
        parsed = urlparse(raw)
    except ValueError:
        return error_label
    if parsed.scheme.lower() not in {"http", "https"}:
        return error_label
    if not parsed.hostname:
        return error_label
    if parsed.username or parsed.password:
        return error_label
    return None


def _strip_bearer(value: str) -> str:
    return _BEARER_PREFIX_RE.sub("", value).strip()


def _classify_fourth(
    value: str,
    *,
    now_seconds: float | None = None,
) -> tuple[
    CredentialImportFormat | None,
    str,
    str,
    CredentialTokenState | None,
    bool,
    bool,
    str,
]:
    """Return (kind, access_token, refresh_token, token_state, has_mail_link, has_rt, error)."""
    if not value:
        return None, "", "", None, False, False, "第四字段为空"

    if _HTTP_PREFIX_RE.match(value):
        url_error = _validate_safe_http_url(value, "邮箱链接格式不正确")
        if url_error:
            return None, "", "", None, False, False, url_error
        # Metadata only: recognized and ignored; never stored or requested.
        return "mail_link", "", "", None, True, False, ""

    sep = _SEPARATOR_RE.search(value)
    if sep:
        raw_col4 = value[: sep.start()].strip()
        raw_col5 = value[sep.end() :].strip()
        if not raw_col4:
            return None, "", "", None, False, False, "第四字段为空"
        if not raw_col5:
            return None, "", "", None, False, False, "第五字段为空"

        tok4 = _strip_bearer(raw_col4)
        if tok4.startswith("eyJ"):
            state4 = inspect_jwt_state(tok4, now_seconds=now_seconds)
            if state4 == "invalid":
                return None, "", "", None, False, False, "第四字段 JWT Token 格式不正确"
            if _HTTP_PREFIX_RE.match(raw_col5):
                url_error = _validate_safe_http_url(raw_col5, "第五字段邮箱链接格式不正确")
                if url_error:
                    return None, "", "", None, False, False, url_error
                return "access_token", tok4, "", state4, True, False, ""
            if len(raw_col5) > _MAX_FIELD_LEN or _WHITESPACE_OR_CTRL_RE.search(raw_col5):
                return None, "", "", None, False, False, "第五字段 Token 格式不正确"
            return "access_token", tok4, raw_col5, state4, False, True, ""

        tok5 = _strip_bearer(raw_col5)
        if (
            tok5.startswith("eyJ")
            and len(raw_col4) <= _MAX_FIELD_LEN
            and not _WHITESPACE_OR_CTRL_RE.search(raw_col4)
        ):
            state5 = inspect_jwt_state(tok5, now_seconds=now_seconds)
            if state5 == "invalid":
                return None, "", "", None, False, False, "第五字段 JWT Token 格式不正确"
            return "access_token", tok5, raw_col4, state5, False, True, ""

    token = _strip_bearer(value)
    if token.startswith("eyJ"):
        state = inspect_jwt_state(token, now_seconds=now_seconds)
        if state == "invalid":
            return None, "", "", None, False, False, "第四字段 JWT Token 格式不正确"
        return "access_token", token, "", state, False, False, ""

    return None, "", "", None, False, False, "第四字段只能是 http(s) 邮箱链接或 JWT access_token"


def parse_credential_text(
    content: str,
    *,
    max_accounts: int = MAX_IMPORT_ACCOUNTS,
    now_seconds: float | None = None,
) -> ParsedCredentialBatch:
    """Parse pasted text or TXT contents into validated credential records."""
    if not isinstance(content, str):
        raise CredentialParseLimitError("账号文本不是有效的 UTF-8 文本")
    if len(content.encode("utf-8")) > MAX_IMPORT_BYTES:
        raise CredentialParseLimitError("账号列表超过 1 MiB，请分批导入")

    accounts: list[ParsedCredentialRow] = []
    errors: list[ParsedCredentialError] = []
    seen_emails: set[str] = set()
    duplicates = 0

    cleaned = content.removeprefix("\ufeff")
    for line_no, raw_line in enumerate(cleaned.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        cols = split_account_line(line)
        if len(cols) < 2 or len(cols) > 4:
            errors.append(
                ParsedCredentialError(
                    line=line_no,
                    reason="应为 邮箱----密码----2FA密钥[----邮箱链接/Token][----RefreshToken]",
                )
            )
            continue

        raw_email = cols[0]
        password = cols[1]
        raw_seed = cols[2] if len(cols) >= 3 else ""
        fourth = cols[3] if len(cols) == 4 else ""

        email = raw_email.lower()
        if not _EMAIL_RE.fullmatch(email) or len(email) > _MAX_EMAIL_LEN:
            errors.append(ParsedCredentialError(line=line_no, reason="邮箱格式不正确"))
            continue
        if not password or len(password) > _MAX_PASSWORD_LEN or _PASSWORD_CTRL_RE.search(password):
            errors.append(ParsedCredentialError(line=line_no, reason="密码为空或太长"))
            continue

        totp_secret = normalize_totp_secret(raw_seed)
        if totp_secret and not is_valid_totp_secret(totp_secret):
            errors.append(
                ParsedCredentialError(
                    line=line_no,
                    reason="2FA 密钥不是合法的 Base32 TOTP Secret",
                )
            )
            continue

        if len(cols) == 4:
            (
                kind,
                access_token,
                refresh_token,
                token_state,
                has_mail_link,
                has_refresh_token,
                extra_error,
            ) = _classify_fourth(fourth, now_seconds=now_seconds)
            if extra_error or kind is None:
                errors.append(ParsedCredentialError(line=line_no, reason=extra_error or "第四字段格式错误"))
                continue
        else:
            kind = "standard" if totp_secret else "no_2fa"
            access_token = ""
            refresh_token = ""
            token_state = None
            has_mail_link = False
            has_refresh_token = False

        if email in seen_emails:
            duplicates += 1
            continue
        seen_emails.add(email)

        accounts.append(
            ParsedCredentialRow(
                line=line_no,
                email=email,
                password=password,
                totp_secret=totp_secret,
                kind=kind,
                access_token=access_token,
                refresh_token=refresh_token,
                token_state=token_state,
                has_mail_link=has_mail_link,
                has_refresh_token=has_refresh_token,
            )
        )
        if len(accounts) > max_accounts:
            raise CredentialParseLimitError(f"单次最多导入 {max_accounts} 个账号，请分批执行")

    return ParsedCredentialBatch(
        accounts=tuple(accounts),
        errors=tuple(errors),
        duplicates=duplicates,
    )


def build_credential_import_preview(
    batch: ParsedCredentialBatch,
    *,
    max_accounts: int = MAX_IMPORT_ACCOUNTS,
) -> CredentialImportPreviewResponse:
    """Build a secret-free preview projection for the control panel."""
    rows: list[CredentialImportPreviewRow] = []
    for item in batch.accounts:
        token_state_label = (
            _TOKEN_STATE_LABELS.get(item.token_state, "")
            if item.token_state is not None
            else ""
        )
        if item.kind == "access_token":
            format_label = (
                "附带 JWT + RT"
                if item.has_refresh_token
                else "附带 JWT + 邮箱链接"
                if item.has_mail_link
                else _FORMAT_LABELS["access_token"]
            )
            initial_status_label = token_state_label or "等待验证"
        elif item.kind == "mail_link":
            format_label = _FORMAT_LABELS["mail_link"]
            initial_status_label = "仅用前三项后台登录"
        elif item.kind == "no_2fa":
            format_label = _FORMAT_LABELS["no_2fa"]
            initial_status_label = "无 2FA · 后台登录"
        else:
            format_label = _FORMAT_LABELS["standard"]
            initial_status_label = "等待后台登录"

        rows.append(
            CredentialImportPreviewRow(
                line=item.line,
                masked_email=mask_email(item.email),
                format=item.kind,
                format_label=format_label,
                has_2fa=bool(item.totp_secret),
                has_mail_link=item.has_mail_link,
                has_refresh_token=item.has_refresh_token,
                token_state=item.token_state,
                token_state_label=token_state_label,
                initial_status_label=initial_status_label,
            )
        )

    return CredentialImportPreviewResponse(
        count=len(batch.accounts),
        duplicates=batch.duplicates,
        error_count=len(batch.errors),
        max_accounts=max_accounts,
        rows=rows,
        errors=[
            CredentialImportPreviewError(line=err.line, reason=err.reason)
            for err in batch.errors[:MAX_PREVIEW_ERRORS]
        ],
    )
