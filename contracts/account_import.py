"""Contracts for credential batch import and dual-mode Web OAuth."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


CredentialImportFormat = Literal["standard", "mail_link", "access_token", "no_2fa"]
CredentialTokenState = Literal[
    "unexpired_unverified",
    "expired",
    "not_yet_valid",
    "unknown",
    "invalid",
]
OAuthLoginMode = Literal["codex", "platform"]
OAuthSessionState = Literal["waiting", "exchanging", "done", "failed", "canceled"]


class CredentialImportPreviewRequest(BaseModel):
    text: str = ""


class CredentialImportPreviewRow(BaseModel):
    line: int
    masked_email: str
    format: CredentialImportFormat
    format_label: str
    has_2fa: bool
    has_mail_link: bool = False
    has_refresh_token: bool = False
    token_state: CredentialTokenState | None = None
    token_state_label: str = ""
    initial_status_label: str


class CredentialImportPreviewError(BaseModel):
    line: int
    reason: str


class CredentialImportPreviewResponse(BaseModel):
    count: int
    duplicates: int
    error_count: int
    max_accounts: int
    rows: list[CredentialImportPreviewRow] = Field(default_factory=list)
    errors: list[CredentialImportPreviewError] = Field(default_factory=list)


class CredentialImportStartRequest(BaseModel):
    text: str = ""
    skip_invalid: bool = False
    proxy: str = ""
    bind_proxy_to_accounts: bool = False
    target_group_id: str | None = None


class CredentialImportStartResponse(BaseModel):
    progress_id: str
    total: int
    skipped_invalid: int = 0
    duplicates: int = 0
    preview: CredentialImportPreviewResponse


class OAuthLoginStartRequest(BaseModel):
    mode: OAuthLoginMode = "codex"
    email_hint: str = ""
    proxy: str = ""
    bind_proxy_to_account: bool = False
    target_group_id: str | None = None


class OAuthLoginStartResponse(BaseModel):
    session_id: str
    mode: OAuthLoginMode
    authorize_url: str
    expires_in: str
    redirect_uri_prefix: str
    callback_listening: bool = False
    callback_blocked: str = ""


class OAuthLoginFinishRequest(BaseModel):
    session_id: str = ""
    callback: str = ""
    target_group_id: str | None = None
    proxy: str | None = None
    bind_proxy_to_account: bool | None = None


class OAuthLoginSessionStatusResponse(BaseModel):
    session_id: str
    mode: OAuthLoginMode
    state: OAuthSessionState
    authorize_url: str = ""
    redirect_uri_prefix: str = ""
    callback_listening: bool = False
    callback_blocked: str = ""
    account_id: str = ""
    account_label: str = ""
    plan_label: str = ""
    quota_label: str = ""
    added: int = 0
    skipped: int = 0
    synced: int = 0
    error: str = ""
    events: list[dict[str, Any]] = Field(default_factory=list)
