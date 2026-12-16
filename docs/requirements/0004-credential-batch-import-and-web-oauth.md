# 0004: Credential Batch Import, Auto-Relogin Recovery, and Dual-Mode Web OAuth

Status: pending-verification

- Owner: engineering
- Created: 2026-12-16
- Updated: 2026-12-16
- Related issues/ADRs: [ADR 0001](../adr/0001-backend-owns-control-panel-semantics.md), [ADR 0004](../adr/0004-use-one-application-database-with-domain-repositories.md), [ADR 0005](../adr/0005-persist-upstream-login-credentials-for-relogin-recovery.md)

## Problem and user outcome

Administrators importing pools of ChatGPT accounts currently must extract tokens manually or import from external CPA/Sub2API services, and browser OAuth only supports Platform manual callback copy-paste. Users need:

1. A batch credential text import flow inside `/accounts` Import Modal supporting `.txt` drag-drop/selection into an inline editable textarea, backend format inspection with masked preview, skip-invalid toggle, Proxy Reference selection (with optional binding to imported accounts), target Account Group binding, headless HTTP OAuth + TOTP login, cancellation, and immediate plan/image quota probing.
2. Persisted `password` and `totp_secret` credentials for automatic headless re-login when an account's Refresh Token is missing or terminally invalid.
3. Dual-mode browser OAuth (`Codex` with `127.0.0.1:1455` local loopback auto-callback + manual fallback, and `Platform` manual callback) with dual `oauth_client_id` Refresh Token renewal.

## Current behavior and evidence

- [`services/oauth_login_service.py`](../../services/oauth_login_service.py) supports Platform OAuth (`app_2SKx67EdpoN0G6j64rFvigXD`) manual callback only.
- [`services/account_service.py`](../../services/account_service.py) renews Refresh Tokens using only `_OAUTH_CLIENT_ID = "app_2SKx67EdpoN0G6j64rFvigXD"` and has no headless password/TOTP login recovery.
- [`web-vue/src/views/Accounts.vue`](../../web-vue/src/views/Accounts.vue) and [`accountImportRuntime.ts`](../../web-vue/src/views/accounts/accountImportRuntime.ts) expose `oauth_login`, `backup_json`, `access_token`, `session_json`, `cpa_json`, `sub2api_json`, `remote_cpa`, and `sub2api`.

## Scope

- In scope:
  - Backend credential text parser supporting `----`/`---`, 2/3/4/5-field formats (standard, mail link, JWT, JWT+RT, no-2FA), 1 MiB / 100-account bounds, and masked preview.
  - In-process headless HTTP OAuth + Sentinel PoW + RFC 6238 TOTP login service honoring platform `Proxy Reference`.
  - Asynchronous batch credential import service reusing `AccountService` progress & `AccountOperationDrawer`, supporting JWT reuse, cancellation, email-based upsert, and post-import quota sync.
  - Persisting `password`, `totp_secret`, and `oauth_client_id` in `Account Repository` with diagnostic scrubbing and automatic re-login recovery.
  - Upgrading `OAuthLoginService` and `/accounts` OAuth UI for Codex loopback (`127.0.0.1:1455`) + manual paste + Platform mode + proxy selection + immediate quota sync.

## Non-goals

- Not included:
  - Fetching or storing 4th/5th-column mailbox links (`mail_url`).
  - Launching headless browsers (Playwright/Selenium) or separate Python subprocess virtualenvs.
  - Creating a separate encrypted vault file outside `Application Database`.
  - Silent local proxy port scanning (`7890`/`7897`).

## Domain language

Reuses `Upstream Account`, `Upstream Credentials`, `Account Pool`, `Account Processing Concurrency`, `Proxy Reference`, `Proxy Group`, `Application Database`, and `Account Repository` from [`../../CONTEXT.md`](../../CONTEXT.md). Extends `Upstream Credentials` with optional persisted Login Credentials (`password`, `totp_secret`) and `oauth_client_id`.

## Unique owners

| Concern | Authoritative owner | Interface consumed by others | Forbidden mirror or fallback |
| --- | --- | --- | --- |
| Credential line parsing & preview | `services/credential_import_parser.py` | `/api/accounts/credential-import/preview`, `CredentialBatchImportService` | Frontend line/JWT/Base32 validation |
| Headless HTTP OAuth + TOTP | `services/headless_auth_service.py`, `utils/sentinel.py` | `CredentialBatchImportService`, `AccountService` | Subprocess worker or browser automation |
| Batch credential import lifecycle & cancellation | `services/credential_batch_import_service.py` | `/api/accounts/credential-import/start`, `/api/accounts/operations/{id}/cancel` | Frontend per-account login loops |
| Web OAuth sessions (Codex + Platform) | `services/oauth_login_service.py` | `/api/accounts/oauth/*` | Frontend authorize URL construction |
| Account upsert, dual `client_id` RT refresh & re-login | `services/account_service.py` | `upsert_authenticated_account`, `_maintain_access_token` | Separate vault or duplicate storage |
| Credential recovery projection | `services/account_credentials.py`, `services/account_view.py` | `Account`, `AccountDetail` API responses | Frontend inference from raw fields |
| Import modal draft, drag-drop, polling & layout | `accountImportRuntime.ts`, `AccountCredentialBatchImportPanel.vue`, `AccountWebOAuthPanel.vue` | `Accounts.vue` | Writing draft secrets to browser storage |

## Acceptance criteria

- [ ] Selecting or dragging a `.txt` file fills the editable textarea and previews masked emails, formats, duplicates, and line errors without exposing secrets.
- [ ] All 5 credential text formats (`----` / `---`) parse accurately; unexpired candidate JWTs are verified and reused when accepted by upstream, falling back to headless HTTP OAuth + TOTP when expired or rejected.
- [ ] `跳过格式错误行，仅导入有效账号`, Proxy Reference (`global`/`direct`/`group`/`custom`), optional account proxy binding, target Account Group, live progress, and `停止` cancellation all function cleanly.
- [ ] Codex Web OAuth attempts `127.0.0.1:1455` loopback callback, falls back gracefully to manual callback paste when unavailable, tags `oauth_client_id`, and immediately probes plan & image quota.
- [ ] `AccountService` renews both Codex and Platform Refresh Tokens and falls back to persisted `password`/`totp_secret` headless re-login when RT is missing or terminally invalid, with zero secret disclosure in APIs/logs/events/TXT/ZIP exports.
- [ ] Import Modal remains responsive without horizontal overflow or double vertical scrollbars on desktop and mobile viewports in light and dark themes.

## Verification matrix

| Acceptance criterion | Verification level | Evidence required | Status |
| --- | --- | --- | --- |
| Parser formats, bounds, masking, secret non-disclosure | Unit (`pytest`) | `tests/test_credential_import_parser.py` (7/7 passed) | passed |
| Headless auth, dual `client_id` RT refresh, password/TOTP re-login, scrubbing | Unit/Integration (`pytest`) | `tests/test_headless_auth_and_relogin.py` (3/3 passed) | passed |
| Batch import API, cancellation, Codex/Platform OAuth API + loopback | Contract/Integration (`pytest`) | `tests/test_credential_batch_import_api.py` (3/3 passed) | passed |
| Frontend import runtime, dirty check, polling cleanup, TypeScript/Vite build | Runtime + Build | `web-vue/tests/credential-batch-import-runtime.mjs`, `web-vue/tests/studio-history-runtime.mjs` (10/10), `npm run build` | passed |
| Desktop & mobile visual/responsive smoke + isolated data check | Browser check | Real browser inspection at 1440x900 & 390x844 on `http://127.0.0.1:5173` (0 console/page/network errors, 0 horizontal overflow) | passed |
| Live upstream OpenAI account login & Codex OAuth verification | Manual user acceptance | Explicit user confirmation with real account | pending |

## Documentation and CHANGELOG impact

Updates `CONTEXT.md`, `docs/adr/0005-...`, `NOTICE`, `docs/references/upstream-projects.md`, `docs/maps/backend-map.md`, `docs/maps/frontend-map.md`, `docs/maps/critical-flows.md`, and `CHANGELOG.md`.

## ADR requirement

Accepted in [ADR 0005](../adr/0005-persist-upstream-login-credentials-for-relogin-recovery.md).
