# Architecture

## Foundation

FastAPI serves an HTTP liveness check on `/health`. The check indicates that the web process can serve requests and performs no dependency probes. The same Python 3.12 app runs locally and on the Render Free web service. GitHub Actions runs Pytest on pull requests and pushes to main.

## Module boundaries

| Path | Purpose |
| --- | --- |
| `app/` | FastAPI routes and future administration UI |
| `agents/` | Editorial and data workflows |
| `providers/` | Adapters for scores, news, and AI services |
| `publishers/` | Meta Graph API and future X API adapters |
| `database/` | Supabase persistence and migrations |
| `config/` | Runtime configuration |
| `prompts/` | Versioned editorial and visual prompts |
| `brand/` | Brand guidelines and assets |
| `templates/` | Reusable layouts and rendering templates |
| `tests/` | Automated verification |
| `docs/` | Architecture, agent contracts, and roadmap |
| `.github/workflows/` | CI and future scheduled workflows |

## Planned data flow

Scheduled GitHub Actions will invoke the orchestrator. Provider adapters will normalize licensed football and basketball data and news into source-linked records. Supabase Free will store structured records and media assets. Editorial agents will turn those records into draft stories and visuals. Fact checking and human approval will gate the publishing queue. A publisher will send approved assets to Facebook and later to X. The Render dashboard will support authenticated review and operational visibility.

Use UTC timestamps, stable source IDs, and idempotent writes so retries can resume without duplicating records or posts. Treat publishing as an explicit opt-in and retain platform post IDs for reconciliation. Keep publishing credentials scoped to the publishing job and redact them from logs.

## Facebook connection diagnostics

The manual GitHub Actions workflow runs only on main. The connection agent reads typed configuration from the step environment and uses a read-only Graph API adapter to inspect the Page token and retrieve Page identity. It checks the issuing app, token type, expiration, and required scopes, and writes a sanitized job summary. The FastAPI health check remains independent of this integration.

See the [Facebook integration guide](FACEBOOK_INTEGRATION.md) for workflow instructions, credential rotation, and troubleshooting.

## Facebook publication

The publisher agent validates content and computes a stable publication key and approval fingerprint. Dry runs end before any external call. The future live path checks recorded approval and the Page token, then requires a durable registry to claim and record the attempt before the Graph API adapter issues a write. Ambiguous results keep their claim until reconciliation. The local in-memory registry supports tests. Supabase persistence and production activation are future work.

See the [publisher guide](FACEBOOK_PUBLISHER.md) for the persistence contract and operational controls.

## Durable Supabase persistence

PostgreSQL RPCs claim publication keys and commit state transitions with append-only attempt events. Unknown attempts remain blocked until an operator records evidence. A trusted approval repository supplies exact-content approvals, and private Storage buckets hold content-addressed PNG and JPEG assets. Supabase diagnostics run separately from the FastAPI liveness check. See the [Supabase integration guide](SUPABASE_INTEGRATION.md).

## Controlled publication lifecycle

The preparation workflow stores an immutable edition and verified private media, and supplies an exact preview for editorial review. A database transaction locks the approval, claims the edition, and persists the dispatch authorization and attempt before the external Facebook request. The live workflow is gated by a protected GitHub Environment and separately enabled flags. Read-back verification follows durable outcome persistence. See the [runbook](FIRST_LIVE_PUBLICATION.md).

## Universal Marketing Content Studio

The preparation service accepts uploaded bytes through a media-source contract, normalizes manual images, and uses the existing draft and private Storage adapters. Offline previews carry the exact output bytes and fingerprint. The dispatch transaction locks the story as well as the edition so an unresolved attempt cannot be bypassed with a new edition.

Categorized drafts bind the campaign category into the approval fingerprint and persist it as immutable edition metadata. Select the launch or corporate template, upload a PNG or JPEG, or prepare a text-only draft.

## Administration dashboard

The FastAPI Hub checks membership and role server-side, uses hashed opaque sessions, and reuses the immutable draft, private media, and editorial approval architecture. Recruitment links attach atomically to editions. The browser never dispatches publication.
