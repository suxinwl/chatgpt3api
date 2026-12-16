---
status: accepted
---

# Persist upstream login credentials for re-login recovery and support dual OAuth clients

ChatGPT2API allows administrators to batch-import `Upstream Account` credential lines (`email`, `password`, optional Base32 `totp_secret`, optional candidate JWT Access Token, optional Refresh Token) and authorize accounts through either Codex Web OAuth (`app_EMoamEEZ73f0CkXaXp7hrann`) or Platform OAuth (`app_2SKx67EdpoN0G6j64rFvigXD`).

To allow accounts to recover when a Refresh Token is missing or fails terminally (`TerminalRefreshTokenError`), `Account Repository` (`accounts.data` inside the `Application Database`) persists optional `password`, `totp_secret`, and `oauth_client_id` fields alongside `access_token`, `refresh_token`, and `id_token`.

## Boundaries

- **Storage ownership**: Login credentials stay in the existing `Account Repository` JSON payload (`accounts.data`); no separate encrypted vault file or new database table is introduced (preserving ADR 0004).
- **Transient metadata excluded**: Optional 4th/5th-column mailbox links (`mail_url`) are recognized only during input parsing and are never fetched or persisted.
- **Non-disclosure**: `password` and `totp_secret` must never appear in `/api/accounts`, `/api/accounts/{id}`, preview responses, error diagnostics, operation events, logs, or `txt`/`zip` exports. Only explicit full JSON backup export (`build_export_items(..., full=True)`) retains them for backup/restore symmetry with existing `password` and `refresh_token` fields.
- **Recovery discipline**: Headless HTTP OAuth + TOTP re-login is invoked only when an account lacks a valid Refresh Token or Refresh Token exchange fails terminally, and must run inside `AccountService`'s existing single-flight lock, error backoff window, `account_processing_slot()`, and CAS credential rotation path.
- **Dual OAuth client refresh**: `AccountService` honors each account's persisted `oauth_client_id` (`app_EMoamEEZ73f0CkXaXp7hrann` for Codex OAuth vs `app_2SKx67EdpoN0G6j64rFvigXD` for Platform OAuth) when renewing Access Tokens via Refresh Token.

## Consequences

- `project_upstream_credential_availability` and `account_view` project read-only boolean flags (`has_login_credentials`, `has_totp_secret`, `oauth_client_type`) so the control panel can show recovery status without reading raw secrets.
- `utils/diagnostics.py`, `AccountService`, `account_view.py`, and `api/accounts.py` must scrub `password` and `totp_secret` from all diagnostic strings and events.
