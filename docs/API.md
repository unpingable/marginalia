# Marginalia M1 API

This is the ordinary fiction-product surface. Mutating endpoints require
`Authorization: Bearer <token>` when `GOVERNOR_AUTH_TOKEN` is set.

## Conversational research

See [Research Mode](RESEARCH_MODE.md) for writer instructions and retrieval setup.

| Endpoint | Method | Purpose |
|---|---|---|
| `/v1/research/capability` | GET | Discover whether the public lookup adapter is configured |
| `/sessions/{id}/mode` | PUT | Set `mode` to `writing` or `research` at `expected_revision` |
| `/sessions/{id}/direction` | PUT | Experimental. Set or clear `scene_direction` and `craft_note` at `expected_revision`; omitted fields are unchanged. See [scene direction](SCENE-DIRECTION.md) |
| `/sessions/{id}/research/cancel` | POST | Fence Research acceptance at `expected_revision` |
| `/v1/research/notes` | POST | Save an accepted Research reply using `project_id`, `session_id`, and `message_id` |

A Research request to `/v1/chat/completions` adds `mode: "research"`,
`expected_revision`, and an approved `public_search` to the ordinary
session-backed request. Either mode can include a same-project
`research_note_id` for the next prompt. A disabled or failed adapter returns
`research_unavailable`. A public query containing a detected private passage
returns `research_query_private`. A completion fenced by a changed revision
follows the existing `stale_context` contract.

## Creative project

| Endpoint | Method | Purpose |
|---|---|---|
| `/v1/project` | GET | Read the active context's project brief, collaborator stance, and voice/style guidance |
| `/v1/project` | PUT | Atomically update all three fields, optionally with `expected_version` |
| `/v1/project/export` | GET | Export the complete portable project record as JSON |
| `/v1/project/export.zip` | GET | Download readable Markdown plus the complete JSON record |
| `/v1/project/snapshots` | GET / POST | List or create immutable named checkpoints |
| `/v1/project/snapshots/{id}` | GET | Verify and read one checkpoint |
| `/v1/projects` | GET / POST | List projects or create an isolated fiction project |
| `/v1/projects/{id}` | PATCH | Rename, archive, or restore a project |
| `/v1/workspaces` | GET / POST | List or create no-auth contextual household workspaces |
| `/v1/workspaces/{id}` | PATCH | Rename a workspace or configure its backup policy |
| `/v1/workspaces/{id}/backups` | GET / POST | List or create verified workspace backups |
| `/v1/workspaces/{id}/backups/{file}/verify` | POST | Verify archive checksums and application state in an isolated restore |
| `/v1/workspaces/{id}/backups/{file}/restore-test` | POST | Rebuild and validate the backup in an isolated temporary root |
| `/v1/search` | GET | Search conversations, messages, artifacts, manuscript nodes, and canon |
| `/v1/entities` | GET | List accepted characters with exploration backlinks |

### Export schemas and checkpoints

`GET /v1/project/export` and `GET /v1/project/export.zip` accept `schema=1` or
`schema=2`; the default is 2. Schema 1 preserves the legacy fields and does not
include artifact working copies or top-level `prompt_drafts`. Schema 2,
`marginalia.creative-project-export/v2`, is additive. Each artifact has a nullable
`working_copy` with `content`, `base_version`, `revision`, and `updated_at`.
Committed `revisions` are unchanged. Top-level `prompt_drafts` includes editing
and submitted drafts using their public metadata, never `capability` or
`capability_hash`.

Capture holds the data-root lock exclusively until the complete payload is
materialized. JSON and ZIP rendering happen after capture unlocks. Named
checkpoints always capture schema 2, then publish the immutable payload after
capture unlocks. Readable Markdown prefers working-copy text and marks it with
`Working copy differs from committed revision` when it differs from the latest
committed revision.

The exact previous-source compatibility participant reads v2 checkpoint payloads
without discarding working copies or public drafts. No capability or capability
hash is added to make that possible. Old-source writes are permitted only after
current-version reconciliation and the quiescence barrier in
[Operations](OPERATIONS.md#previous-image-rollback-barrier); mixed old/new
writers are not supported.

Project-aware endpoints select their project with `project_id`, but the two
families differ and the difference is not interchangeable:

- **Collection creates and project-scoped writes** (`POST /v1/artifacts`,
  `POST /v1/manuscript`, `POST /sessions/`, `PUT /v1/generation/settings`)
  read `project_id` from the **request body**.
- **Every per-resource route addressed by id** — including all
  `/v1/artifacts/{artifact_id}` methods (`GET`, `PUT`, `PATCH`, `DELETE`,
  `working-copy`, `version/{version}`, `compare`, `restore`,
  `canon-comparison`) — reads `project_id` only as a **query parameter**.
  These request models have no `project_id` field, so a body value is ignored
  and the call resolves against the default project. That normally surfaces as
  `404 artifact_not_found`, because artifact ids are project-local.

The project file is context-bound. A stale update
returns `409`; a file whose embedded context does not match the selected
context also fails closed. Existing conversations are enrolled into the
`Default project` without rewriting their session files.

## Governed conversation

| Endpoint | Method | Purpose |
|---|---|---|
| `/v1/chat/completions` | POST | Generate a governed fiction response with a typed terminal outcome |
| `/v1/models` | GET | Discover models advertised by AG's configured provider |
| `/v1/backends` | GET | Report the provider that actually owns governed execution |
| `/v1/backends/switch` | POST | Always returns `409`; provider configuration belongs to AG |
| `/v1/governed-chat/pending` | GET | Observe actionable pending state in the active context |
| `/v1/governed-chat/resolve` | POST | Correct, revise a rule, or explicitly proceed in that same context |
| `/v1/prompt-drafts` | POST | Create an opaque-capability pre-conversation draft |
| `/v1/prompt-drafts/{id}` | GET / PUT / DELETE | Restore, CAS-save, or exactly discard one draft |
| `/v1/historical-receipts/export` | GET | Export the preserved pre-ag-ng `receipt_v1` archive as canonical JSONL |
| `/v1/historical-receipts/verify` | POST | Verify the preserved on-disk receipt chain without granting it runtime authority |
| `/v1/historical-receipts/verify-upload` | POST | Verify a supplied historical JSONL chain without importing it |

Authority receipts remain part of the application/AG correctness contract but
are not presented as ordinary writing UI.

Terminal outcomes are explicitly `authored`, `blocked`, or `failure`.
Failures use a non-2xx response with `failure_type`, a safe `message`,
`retryable`, and an `incident_id` that correlates with full server logs; they
never contain `choices`. A session-backed request supplies `session_id`
and exactly one new user message. Marginalia commits that prompt and the
validated authored response together only on `authored`; all other outcomes
leave durable conversation history unchanged. The final append is a durable
revision compare-and-swap. If another tab or API writer changes the session
first, Marginalia returns a `409` failure with `failure_type=stale_context`.
`stream=true` retains SSE
framing but waits for the transactional `chat.send` result before emitting
content because AG contract v1 does not type provider failures in partial
chunks.

## Pre-conversation prompt drafts

Typing before a conversation exists creates no session, message, or provider
request. It is saved as a project-scoped sidecar record and addressed by an
unguessable bearer capability held only in that tab's URL fragment. `PUT` and
`DELETE` require the current revision; delete also requires the exact content
SHA-256. The capability is a possession boundary for the ordinary single-user
deployment, not multi-user authentication: copying the restored-tab URL shares
access. There is deliberately no list endpoint. A blank new tab restores no
draft; a browser may restore an exact draft only by restoring that tab URL.

A `blocked` durable outcome carries `failure_type` from the same taxonomy as
failures, so a context race is machine-identifiable without matching on prose.
A generation whose session revision, accepted canon, or project guidance moved
while the provider was working reports `failure_type=stale_context` and commits
nothing. `failure_type` is `null` for a deliberate story-boundary block that
the writer resolves through the pending-review card.

Clients must inspect `outcome` before reading `choices`. Only `authored`
responses carry assistant choices. Blocked and failure payloads are operational
states, and SSE clients receive the same outcome discriminator after terminal
validation rather than incremental provider deltas.

## Conversations

| Endpoint | Method | Purpose |
|---|---|---|
| `/sessions/` | GET / POST | Search, filter, sort, or create conversations in a project |
| `/sessions/{id}` | GET / PATCH / DELETE | Read, rename, pin, archive, move, or remove one conversation |
| `/sessions/{id}/messages` | POST | Import one message; assistant text requires `outcome=authored` |
| `/sessions/{id}/fork` | POST | Fork through `message_id`, retaining explicit parent metadata |
| `/v1/conversations/tree` | GET | Read explicit parent/child branch structure |

`GET /sessions/` supports `view=active|archived|pinned|all`, `q`, and
`sort=updated_desc|updated_asc|title`. Deletes are immediate at the API layer;
the writing-room UI requires confirmation.

Session payloads include a monotonically increasing `revision`. Direct message
imports, title/model updates, project moves, and successful generated turns
advance it. Assistant imports require `outcome=authored`; operational strings
cannot be imported through that role without the explicit authored assertion.

## Story bible and canon capture

| Endpoint | Method | Purpose |
|---|---|---|
| `/v1/story/characters` | GET / POST | List or add Characters |
| `/v1/story/characters/{id}` | DELETE | Remove a Character |
| `/v1/story/world-rules` | GET / POST | List or add World Rules |
| `/v1/story/forbidden` | GET / POST | List or add negative constraints |
| `/v1/story/capture/scan` | POST | Find canon candidates in a response |
| `/v1/story/captures` | GET | List pending canon candidates |
| `/v1/story/capture/{id}` | PATCH | Correct a pending suggestion without accepting it |
| `/v1/story/capture/{id}/accept` | POST | Accept a candidate into canon |
| `/v1/story/capture/{id}/reject` | POST | Dismiss a candidate |

The historical `/governor` naming is an internal package/API migration seam;
the served product language is Canon. Model output is only a pending candidate
until the writer explicitly accepts it.

## Exploratory artifacts

| Endpoint | Method | Purpose |
|---|---|---|
| `/v1/artifacts` | GET / POST | Filter/search or create typed artifacts |
| `/v1/artifacts/{id}` | GET / PUT / PATCH / DELETE | Read, revise, organize, trash, or remove an artifact |
| `/v1/artifacts/{id}/working-copy` | PUT / DELETE | Revision-CAS autosave or discard mutable text without creating a revision |
| `/v1/artifacts/{id}/version/{version}` | GET | Read a historical revision |
| `/v1/artifacts/{id}/compare` | GET | Compare two committed revisions |
| `/v1/artifacts/{id}/canon-comparison` | GET | Deterministically check draft/working-copy text against accepted canon |
| `/v1/artifacts/{id}/canon-proposal` | POST | Create a provenance-linked pending canon review item |
| `/v1/artifacts/{id}/version/{version}/restore` | POST | Restore old text as a new revision |
| `/v1/artifacts/{id}/generated-revision` | POST | Explicitly append one retained assistant message to its exact observed draft base |

`GET /v1/artifacts` supports `view=active|trash|all`, `q`, `status`, and
`tag`. Status values are `idea`, `drafting`, `revised`, and `final`. Trash is
reversible; hard deletion remains an explicit API operation.

Committing a revision clears the autosaved working copy. When the working copy
holds text the commit would not preserve, `PUT /v1/artifacts/{id}` and
`POST /v1/artifacts/{id}/version/{version}/restore` fail closed with `409`
`divergent_working_copy` instead of discarding it. The response `details`
carry `working_copy_base_version`, `current_version`, and
`resolution: "discard_working_copy"`. Resend with `discard_working_copy: true`
to accept the loss deliberately. A working copy identical to the committed
text is not a divergence and never blocks an ordinary save.

Every mutable working-copy request carries the `working_copy_revision` it observed
from an artifact read. A successful save or discard advances that token. A stale
token returns `409 stale_working_copy`; fetch the artifact to see the current saved
copy, retain the local text, and retry only with the freshly observed token.

Allowed `artifact_type` values are `draft`, `scene`, `character`,
`world_rule`, and `note`. A promoted output records `conversation_id`,
`source_message_ids`, and `captured_at` as immutable origin provenance. Saving
an artifact never promotes it into canon.

An outline-generated passage is never applied automatically. The writer may explicitly
append it as a new immutable revision only with the exact artifact base version and
working-copy revision observed before generation. The server reads the retained assistant
message itself, records the user action/base/result/source on that revision, and returns
`409 stale_generated_revision_base` with the proposal locator if the draft advanced.
The writer must explicitly rebase/retry or create a separate exploratory artifact.

## Manuscript

| Endpoint | Method | Purpose |
|---|---|---|
| `/v1/manuscript` | GET / POST | List or add part/chapter/scene nodes |
| `/v1/manuscript/{id}` | PATCH / DELETE | Rename, relink, update status, or remove a node |
| `/v1/manuscript/{id}/move` | POST | Reparent/reorder a node with cycle protection |
| `/v1/manuscript/compile` | GET | Compile the current artifact text as Markdown or DOCX |

Manuscript nodes reference artifact IDs. Reordering the manuscript never
duplicates or changes artifact content.

## Service information

| Endpoint | Method | Purpose |
|---|---|---|
| `/` | GET | Marginalia writing room |
| `/health` | GET | AG contract and provider readiness |
| `/health/live` | GET | Process liveness for restart decisions |
| `/health/ready` | GET | Provider/daemon and durable-schema readiness, with HTTP 503 on failure |
| `/v1/system` | GET | Deployment identity, schema/preflight state, and backup destination status |
| `/api/info` | GET | Product identity and reachable product endpoints |

## Quarantined donor routes

Old code-builder, research, dashboard, intent-compiler, raw-receipt, and generic
administration routes remain in source only to keep their historical tests
available during staged deletion. They return `404` in a normal Marginalia
runtime and are omitted from `/api/info`. The narrow
`/v1/historical-receipts/*` readers above are the sole product boundary for
preserved classic receipts; they cannot authorize ag-ng work. The test-only
Classic donor routes are frozen source history and cannot be enabled by runtime
configuration.

## Long-session generation outcomes

When a project has bounded context enabled, preflight may add these operational
failures:

| HTTP | `failure_type` | Meaning |
|---|---|---|
| 503 | `context_maintenance` | A required source-valid summary could not be prepared or loaded |
| 422 | `context_too_large` | Mandatory project/canon/prompt or recent context cannot fit the configured allocation |

Both payloads retain the normal typed failure shape and contain no `choices`.
They commit neither the pending user prompt nor assistant text. The writer's
draft stays in browser draft state for retry.

Session-backed `stream=true` requests are rejected because transactional
session commit and typed finality cannot safely expose partial output under the
current AG contract. Stateless streaming remains terminally gated. Clients
must not treat an HTTP success code, an SSE data frame, or locally rendered
status prose as authored content without `outcome=authored`.
