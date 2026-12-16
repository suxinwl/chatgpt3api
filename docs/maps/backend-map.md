# Backend Map

Status: current

The backend exposes stable JSON projections and action results. It does not
render product HTML or transfer browser interaction ownership to Python.

## Entry points

[`../../api/app.py`](../../api/app.py) assembles five routers:

| Router | Primary surface | Principal owners |
| --- | --- | --- |
| [`api/ai.py`](../../api/ai.py) | OpenAI-compatible text, search, image, Messages, Responses, and editable-file endpoints | Protocol services, `LoggedCall`, `EditableFileTaskService` |
| `api/accounts.py` | User Keys, Upstream Accounts, Account Groups, account operations, credential batch import, dual-mode OAuth, CPA, and Sub2API | `AuthService`, `AccountService`, `CredentialBatchImportService`, `OAuthLoginService`, import services |
| [`api/image_tasks.py`](../../api/image_tasks.py) | Studio-owned asynchronous image task endpoints | `ImageTaskService` |
| [`api/prompts.py`](../../api/prompts.py) | Prompt Library reads and Prompt Source refresh/mutation | `PromptLibraryService` |
| [`api/system.py`](../../api/system.py) | Login, version/update, settings, gallery, logs, monitor, proxy, dashboard, backup, and storage operations | Corresponding domain services and view builders |

Routers authenticate, validate transport contracts, translate expected domain
errors to HTTP responses, and call an owning service. They must not become a
second implementation of service state transitions.

### Model catalog and image compatibility

`ModelCatalogService` uses explicit configured chat models first, then the
ordered union of selectable Web/Codex accounts' `available_models` and
`default_model_slug`, including `auto`. Its fallback includes the current
`gpt-6`, `gpt-6.1-sol-wm`, `gpt-6-2`, and `gpt-6.2-sol-wm` identifiers before
`gpt-5.6` and `auto`. The console and `/v1/models`
consume the same projection. Listing models performs no upstream requests.

`OpenAIBackendAPI.get_user_info` discovers models during account synchronization,
with a ten-second budget shared by bootstrap and the models request. Discovery
failure does not fail the account/quota check or erase its last successful model
snapshot. `AccountService` normalizes and persists that metadata with the existing
account mutation, including full exports. Text protocols pass the selected Web
identifier unchanged and prefer selectable accounts advertising that identifier;
legacy selection remains available when no candidate advertises it.

`utils.helper.WEB_IMAGE_MODELS` owns the built-in Web image identifiers:
`gpt-image-2`, `gpt-image-2.5`, `gpt-image-2.5-flare`,
`gpt-image-2.5-sunburst`, `gpt-image-2.6`, `gpt-image-2.6-flare`, and
`gpt-image-2.6-sunburst`. Model validation and `ModelCatalogService` consume this
list; Studio consumes the backend catalog. Explicit catalog configuration still
takes precedence over the built-in list. No `exact` aliases are added.

The persisted `gif_models` setting controls GIF and SVG eligibility per image
model. It defaults to the three 2.6 aliases and is projected through
`/api/settings`. Image requests carry optional `output_format`, `frame_count`,
and `frame_duration_ms` values through the shared image execution request.
`output_format` accepts `gif`, `png`, `jpg`/`jpeg`, `webp`, and `svg`. GIF bytes
bypass raster upscaling/re-encoding and are stored with `.gif` and `image/gif`;
SVG generation uses the text account pool for generation requests only, and
reference images and streaming are rejected. The SVG result is validated as
bounded static XML and stored with its original bytes, `.svg`, and
`image/svg+xml`. Other explicit formats are converted locally before storage.
`image_max_n` configures the image count limit (default `4`, minimum `1`).

The 2.5 and 2.6 identifiers use the existing `auto` upstream Web model slug. They are
compatibility names and do not force a particular official API image engine or
quality entitlement. Existing `gpt-image-2` and Codex routing and the default
image model remain unchanged. The catalog's additive
`capabilities.image_model_notes` projects this limitation for the selected
image model; Studio renders the backend-provided note.

`OpenAIBackendAPI.iter_codex_image_response_events` uses `curl_cffi` with the
`ProxyRuntimeProfile` already selected for the Image Attempt. It does not
reselect a Proxy Group node or reserve another image slot. Codex retains its
minimal request headers while honoring the selected HTTP/HTTPS/SOCKS5H egress
and TLS policy. Explicit direct routing disables environment proxies; selected
proxy routing is not bypassed by `NO_PROXY`. The transport bounds the entire
transfer, and the existing SSE parser, JSON results, structured upstream errors,
and response/session cleanup remain in the same backend Module.

### Upstream Account memory

`POST /api/accounts/memory` starts an administrator-only `enable`, `disable`,
`refresh`, or `clear` operation using existing selection and progress interfaces.
The `memory_state` filter is shared by listing, pagination, selection preview and
filtered batch/export membership. Empty selections are rejected and target IDs
are fixed before the background worker starts.

`AccountService.manage_account_memory` owns credentials, shared processing
capacity, per-account mutation and stored snapshots. `OpenAIBackendAPI` owns
the upstream `m3m` and saved-memory clearing protocols and verification.
`account_view` independently projects the switch snapshot, clear record and
allowed actions; `account_operation_events` distinguishes confirmed,
pending verification and failed results. Metadata remains in the Account
Repository without storing memory contents; progress retains the existing
process-memory lifecycle. Account-local mutual exclusion applies within one
process, while credential and operation compare-and-swap guards reject stale
metadata writes. It does not serialize upstream calls across processes.
See [critical-flows.md](critical-flows.md#upstream-account-memory-maintenance)
for verification and protocol evidence.

## Domain and persistence ownership

| Domain | Owning Module | Stable Interface/output | Persistence |
| --- | --- | --- | --- |
| Upstream Accounts and User Keys | `AccountService`, `AuthService` | Account/auth projections, dual-client RT renewal, password/TOTP re-login recovery, and batch action results | Account Repository through `DatabaseStorageBackend` (persists optional `password`, `totp_secret`, and `oauth_client_id` per ADR 0005) |
| Credential text batch import | `CredentialBatchImportService`, `credential_import_parser`, `headless_auth_service`, `utils/sentinel.py` | Secret-free format preview, cancellable background headless HTTP OAuth + TOTP / JWT reuse job, and post-import quota sync | Transient draft/job state in process memory; accounts stored in Account Repository |
| Dual-mode Web OAuth | `OAuthLoginService` | Codex (`127.0.0.1:1455` loopback auto-callback + manual fallback) and Platform PKCE session lifecycle | Ephemeral PKCE sessions in process memory; accounts stored in Account Repository |
| Settings and policy | `SettingsManagementService`, runtime configuration | Effective settings projection and mutation result | `SystemSettingsRepository` |
| Proxy routing | `ProxyManagementService`, `ProxyService` | Proxy References, groups, tests, and runtime view | `ProxyConfigurationRepository` |
| Call Records | `LoggedCall`, `CallRecordService` | Call summary/detail projections | `CallRecordRepository` |
| Active Requests and live operations | `RealtimeMonitorService` | Snapshot and call-detail records | Process memory |
| Dashboard Metric Projection | `DashboardMetricsService` | 24-hour cards and 24h / 7d / 30d chart snapshots from one hourly projection | `DashboardMetricsRepository` with state, hourly, and per-model hourly tables |
| Runtime environment | `runtime_environment_service` | One runtime snapshot | No durable state |
| Image Tasks | `ImageTaskService` | Owner-scoped task projection and terminal result | `data/image_tasks.json` |
| Image Assets and gallery | `ImageStorageService` | Asset mutation, catalogue, storage, and public URL behavior | Local/WebDAV assets plus `data/image_index.json` |
| Editable File Tasks and Assets | `EditableFileTaskService` | Owner-scoped task commands and public asset resolution | `EditableFileTaskRepository` plus filesystem assets |
| Prompt Sources and Prompt Library | `PromptLibraryService` | Revisioned merged library and source health | `PromptLibraryRepository` |
| CPA/Sub2API imports | `CPAImportService`, `Sub2APIImportService`, `RemoteImportJobCoordinator`, `RemoteAccountImportJob` | One import-job lifecycle and final batch result | Remote-import configuration repository plus Account Repository |
| Online update | `UpdateStatusService`, `UpdateService` | Availability projection and update-task lifecycle | GitHub Release metadata, managed runtime directory, `data/update_task.json` |

The repositories share the engine created by
[`../../services/application_database.py`](../../services/application_database.py)
but retain separate domain interfaces and transaction ownership.

## Projection boundary

```mermaid
flowchart LR
    Store["Domain state or repository"] --> Service["Owning service"]
    Service --> View["Backend view/projection builder"]
    View --> Contract["Pydantic response contract"]
    Contract --> Adapter["web-vue API adapter"]
```

- A projection resolves precedence between persisted state, credentials, and
  runtime outcomes before returning final labels, tones, capabilities, and
  allowed actions.
- Contract models validate that output. Vue consumes it and owns presentation;
  it does not recompute the business decision.
- A command result represents the completed action or accepted asynchronous
  task. Polling and retry ownership must be explicit for asynchronous work.

## Shared infrastructure

| Module | Role | Boundary |
| --- | --- | --- |
| `services/application_database.py` | Resolves SQLite/PostgreSQL, owns shared SQLAlchemy engines, and serializes schema initialization | Infrastructure only; it does not merge repositories |
| `services/application_schema_migrations.py` | Applies versioned schema upgrades within the initialization transaction | Does not import data from other stores; see [storage architecture](../storage-architecture.md) |
| `services/storage/factory.py` | Constructs the Account Repository adapter | It is not a global storage switch |
| `services/storage/file_lock.py` | Coordinates file-backed mutations | Used only by file-backed owners |
| `services/bounded_task_runner.py` and account-processing modules | Bound process work | Their capacity is not image-generation concurrency |
| `api/*_contract.py` | Stable transport validation | Contracts do not own domain state transitions |

Use [`critical-flows.md`](critical-flows.md) when a change crosses these
boundaries; use CodeGraph only to discover additional callers and verify them
against source.
