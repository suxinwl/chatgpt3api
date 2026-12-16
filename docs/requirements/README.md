# Product Requirements

Status: current

This directory owns requirements that describe intended product changes and
their acceptance criteria. It does not describe current implementation truth;
use the current implementation documents linked from
[`../README.md`](../README.md) for that purpose.

## Lifecycle

```text
draft -> approved -> implementing -> pending-verification -> implemented
   \-> rejected
```

| Status | Meaning |
| --- | --- |
| `draft` | Problem, scope, or ownership is still being discussed. |
| `approved` | The user has accepted the scope and acceptance criteria. |
| `implementing` | Work has started, but the document still expresses intent. |
| `pending-verification` | Implementation and automated checks are done; required product verification remains. |
| `implemented` | Acceptance evidence exists and affected current documentation is synchronized. |
| `rejected` | The proposal will not be implemented; the reason is recorded. |

Create a requirement from [`_template.md`](_template.md) and name it
`NNNN-short-name.md`. Keep active requirements here. Completed or rejected
requirements may move to `archive/` after links and this index are updated.

## Active requirements

| Requirement | Status |
| --- | --- |
| [0001: GIF/SVG output and gpt-image-2.6 model registration](0001-image-gif-output.md) | implementing |
| [0002: Upstream Account memory controls](0002-account-memory-controls.md) | pending-verification |
| [0003: Discover current ChatGPT models](0003-discover-chatgpt-models.md) | pending-verification |
| [0004: Credential batch import, auto-relogin recovery, and dual-mode Web OAuth](0004-credential-batch-import-and-web-oauth.md) | pending-verification |

PRDs are planning evidence, never proof that the product already behaves as
described.
