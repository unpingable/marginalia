# Marginalia household operations

The current household deployment uses `/opt/marginalia-stack/marginalia-compose` as
its operator entrypoint. It selects the canonical release recipes, including
the staged peer images and current web/provider overrides. Use this wrapper
with the usual Compose subcommands; a bare `docker compose` in a source
checkout does not select the installed release. Inspect `config --images` and
execution custody before any replacement. The release's predecessor wrapper
is retained for the recorded rollback procedure.

The web image includes the pinned public tokenizer tables under
`/opt/marginalia/tokenizer-cache`, selected by `TIKTOKEN_CACHE_DIR`. Cold
readiness therefore requires no tokenizer download. Build-time generation and
an actual network-disabled/read-only encoder check cover all registered
encodings. Do not replace a missing table with a different tokenizer or weaken
the real context-preparation readiness check.

Marginalia's Compose deployment has five processes built from the same image:

- `marginalia` runs the writing-room API and application acceptance boundary.
- `marginalia-generation` runs Docket custody and the Marginalia executor.
- `marginalia-providerd` runs ag-ng's credential-isolated provider service.
- `marginalia-backup` reads `/data` and performs enabled workspace schedules.
- `marginalia-synthetic` submits bounded isolated probes through the same
  durable generation path.

The web and generation worker share `marginalia_data`; the backup worker mounts
it read-only. Providerd has a separate state volume and shares only its Unix
socket with the worker. A Docker-managed NFS volume (recommended) or host bind
is mounted at `/backups`; no backup operation rewrites the live data volume.

For container diagnosis, use `./provider-inspect.sh CONTAINER...`. It reports
only the image identity, lifecycle/health state, restart count, runtime, and
mount destinations with their write flags. It deliberately omits the full
container environment, mount sources, labels, and configuration JSON. Never use
an unrestricted `docker inspect` or environment dump in qualification records.

## Configure the backup destination

Copy `.env.example` to the untracked `.env` and configure the NFS export:

```bash
MARGINALIA_BACKUP_NFS_HOST=198.51.100.10
MARGINALIA_BACKUP_NFS_EXPORT=/mnt/nfs1/marginalia
MARGINALIA_BACKUP_NFS_VERSION=4
MARGINALIA_BACKUP_NFS_VOLUME=marginalia_backups_nfs
MARGINALIA_BACKUP_REQUIRE_REMOTE=true
MARGINALIA_DEPLOYMENT_ID=household-compose
```

The start scripts automatically include `docker-compose.nfs.yml` when either
NFS variable is set and require both values. Docker mounts that export directly,
so confined Docker daemons do not depend on their view of the host mount
namespace. Marginalia will not fall back to container storage when
`MARGINALIA_BACKUP_REQUIRE_REMOTE=true`; the API reads Linux mount metadata and
refuses backup creation unless `/backups` is on NFS, CIFS/SMB, or SSHFS.

For a conventional Docker installation, a host-mounted NAS remains available
as a fallback: leave the NFS variables unset and set
`MARGINALIA_BACKUP_HOST_PATH=/mnt/nfs1/marginalia`. Confirm that mount first:

```bash
findmnt -T /mnt/nfs1/marginalia
test -d /mnt/nfs1/marginalia
test -w /mnt/nfs1/marginalia
```

In the UI, choose a workspace, open **Backups**, and set its schedule, UTC
hour, retention, and NAS subdirectory. A workspace is disabled by default.
Manual **Back up now** works independently of the schedule switch and always
verifies the archive before reporting success.

## Startup and migration safety

Every web start migrates the state layout and runs this before serving requests:

```bash
python3 -m gov_webui.ops \
  --data-root /data \
  --context-id erin-writing \
  preflight --apply-migrations
```

Preflight rejects unreadable records and schema versions newer than the image.
The schema-1-to-2 library migration first writes
`library.pre-schema-2.json`, then atomically writes the new library and a
`library.migration-1-2.json` SHA-256 receipt. It assigns existing content to
the `Erin` workspace; it does not rewrite session, canon, manuscript, or
artifact content. Explicit apply mode also opens existing generation and
executor-attempt stores under the root writer lock when their integrity checks
pass and their schemas have supported migrations. It reruns the complete
preflight afterward. Dry-run inspection remains read-only, and future or
malformed schemas are never migrated.

Inspect the same checks without applying a migration:

```bash
docker compose exec -T marginalia \
  python3 -m gov_webui.ops --data-root /data \
  --context-id erin-writing preflight
```

## Previous-image rollback barrier

Do not start a previous image merely because its readers accept the current
files. First announce a quiet window and stop every current web, worker,
maintenance, and backup writer. Disable new dispatch and complete or reconcile
all non-terminal provider work with the current image. Mixed old/new writers
are unsupported.

On a disposable copy of the state, the compatibility gate can be run with the
current source as:

```bash
python3 tools/previous_image_probe.py quiescent /path/to/disposable-data
```

The wrapper takes exclusive current-root ownership, reconciles canon promotion
intents and session tombstones, runs read-only preflight, and refuses any
unresolved intent, tombstone, native custody, or pending library migration. It
returns no success when validation fails. `tests/test_previous_image_compatibility.py`
uses the same barrier before previous-source write probes and reopens every
result with current-source stores. Its exact previous source is
`b46e9d3cf295af82fd6453c885cf6b03be52d3c3`.

For a live rollback, perform the equivalent reconciliation on the stopped
current deployment, verify a backup, and prove the same checks on an isolated
copy before permitting any previous-image writer. Do not delete recovery
records to make the barrier pass. Production/NFS locking and special-file
behavior require their own configured-storage witnesses.

## Health and operational provenance

- `/health/live` proves the web process is alive.
- `/health/ready` requires the ag-ng provider socket, Docket custody, model
  catalog, and durable records to be ready; it returns HTTP 503 otherwise. Its separate
  `context_preparation` field reports whether long-fiction derived context is
  ready, required, or currently running without declaring the whole appliance
  unhealthy while resumable preparation is pending. Its `provider_readiness`
  field reports the worker's endpoint-readiness projection as `fresh`,
  `stale`, or `absent`; the projection informs model availability but never
  gates readiness.
- `/health` retains the concise runtime/provider report.
- `/v1/system` reports application version, image/build/deployment identity,
  supported schemas, preflight results, and backup destination state.

The Docker health check uses `/health/ready`. Build SHA, build time, image ref,
and deployment ID are also stored in every backup manifest.

## Research on the household appliance

Use the existing household URL for writer acceptance. Enable the Wikipedia
adapter with `MARGINALIA_RESEARCH_RETRIEVAL=wikipedia` in the web overlay.
[Research Mode](RESEARCH_MODE.md) describes the composer and its disclosure
boundary. The supported generation worker and enrolled provider daemon
continue to handle inference.

For the first upgrade from a release predating typed Research records, a
cold copy of the stopped application volume provides a direct recovery
point. Copy to a separate volume and verify the copy before mounting it in
the successor. Preserve the starting volume, previous image and previous
launcher together. Keep the provider runtime, authorization and remote
backup volumes in their existing custody. A release that keeps the pinned
provider binary and policy can leave that daemon running.

For a retrieval-only recovery, leave the current application and data
schema in use and remove the retrieval setting from the web overlay.
For a previous-image rollback, stop the current writers and preserve their
volume and a fresh backup first. The original launcher and original volume
recover the pre-upgrade workspace. Keep the later volume intact so writing
created after the cutover can be reopened and exported using the compatible
image.

## Live updates and incident retention

The appliance is a multi-process custody system. Replacing web does not abandon
worker custody, but replacing provider or worker during an active call may leave
a provider outcome unknown. Unknown is not automatically retryable. Do not
rebuild or recreate a household stack while someone is writing. Announce a
quiet window, turn off new project dispatches, inspect all non-terminal work,
take and verify a backup, and then replace every service with the same qualified
digest. A zero count is a preflight signal, not a drain lock.

For an announced maintenance window, create
`/data/.marginalia/shared/maintenance.txt` in the application volume. Its first 500
characters become a non-dismissible, non-narrative browser notice; generation
returns typed retryable `service_maintenance` without calling a provider, while
read-only browsing and backup remain available. Remove the file after health,
context validation, and deployment checks pass. The browser preserves an
unsubmitted prompt across the notice and refresh.

Full generation diagnostics are written to container logs while the writer sees
only a safe incident ID and failure class. Docker removes those logs when it
removes the old container. Capture the old container's logs before replacement
or configure deployment-level log retention if post-replacement incident
correlation is required. Incident diagnostics are operational metadata and must
never be copied into sessions, canon, artifacts, or model context.

## Generation worker liveness

Scheduler construction first acquires the dedicated non-blocking owner lock at
`/data/.marginalia/shared/generation-worker-owner.lock` and holds it for the
process lifetime. A contender logs `generation_worker_inactive` and neither
publishes a heartbeat nor dispatches work. `run_once()` remains a synchronous
one-shot operation and does not claim scheduler ownership.

The owner publishes `marginalia.generation-worker-heartbeat/v1` to
`/data/.marginalia/shared/generation-worker-heartbeat.json` through the atomic
publication helper after each polling round. The document contains
`instance_id`, `started_at`, `heartbeat_at`, and `sequence`. The first sequence
is not progress-ready; a later sequence is required. Freshness expires after
`max(15, 3 * MARGINALIA_GENERATION_POLL_SECONDS)` seconds. Timestamp advance
without sequence progress, sequence reset, instance replacement, malformed or
future-dated records, and backward wall-clock adjustment are all not ready.
Replacement requires a fresh timestamp and an advancing sequence from the new
instance. Provider execution continues independently of polling and discovery.

`/health/ready`, `/v1/generation/settings`, new dispatch admission, and composer
availability all require that progress. Health and evidence inspection, UNKNOWN
reconciliation, and read-only history remain available when the worker is
unavailable.

## Provider readiness projection

The web process deliberately holds no provider credentials, so the generation
worker projects providerd's content-free endpoint readiness into the shared
application volume at `/data/.marginalia/shared/provider-readiness.json`,
once at startup and about every
`MARGINALIA_PROVIDER_READINESS_INTERVAL_SECONDS` (default 30). The file holds
endpoint ids and statuses only — `ready`, `credential_unavailable`, or
`command_unavailable` — never credential values or paths. The write is atomic
(tmp + rename); a failed refresh keeps the previous file.

The web composes the projection into `/v1/models` and model selection: a model
whose endpoint is not ready is reported `available: false` with a typed reason,
and selecting it is refused with the typed `provider_unavailable` outcome
before any dispatch is reserved. A missing projection or one older than
`MARGINALIA_PROVIDER_READINESS_STALE_SECONDS` (default 120) fails open to
configured catalog availability, because the executor and gateway now classify
a providerd pre-send refusal as a definitive `provider_unavailable` failure
rather than wedging custody as unknown.

## Unknown custody: reconcile backoff and operator settlement

A dispatch whose provider outcome is `unknown` retains custody; it is never
retried automatically and never settled by elapsed time. The worker re-drives
reconciliation under a persisted per-request exponential backoff instead of
every poll, so a stuck request cannot hot-loop command logs or journal churn:

- `MARGINALIA_GENERATION_RECONCILE_BASE_SECONDS` (default 5) is the first
  delay; each still-unresolved drive doubles it up to
  `MARGINALIA_GENERATION_RECONCILE_MAX_SECONDS` (default 300). Both bounds and
  the per-request `next_reconcile_at`/`reconcile_attempts` bookkeeping live in
  `generation.sqlite` (schema 6) and survive worker restarts; the bookkeeping
  clears when the request leaves `unknown`.
- `MARGINALIA_GENERATION_COMMAND_TIMEOUT_SECONDS` (default 300) bounds every
  `ag-loopctl` invocation so a hung command cannot block the worker loop.
- Repeated identical command results are written once, and at most
  `MARGINALIA_GENERATION_COMMAND_LOG_RETENTION` (default 100)
  stdout/stderr/command triples are retained per dispatch, oldest pruned.

When typed evidence establishes that no request was sent — providerd's
definitive pre-dispatch refusal, a connect-class transport failure, or an
operator's own attestation — one exact unknown dispatch can be settled as
`provider_unavailable`:

```bash
docker compose exec -T marginalia-generation \
  python3 -m gov_webui.ops --data-root /data \
  settle-unknown-dispatch \
  --request-id gen_... --dispatch-id dsp_... \
  --expected-updated-at 2026-09-16T00:00:00+00:00 \
  --ground providerd_refused_before_send
```

Grounds are `providerd_refused_before_send`,
`providerd_transport_connect_predispatch`, and `operator_attested_no_send`. The
command is a dry run unless `--apply` is given. It locates the one generation
store holding the request, verifies the live providerd phase through
`ag-providerctl` against the claimed ground, and refuses when providerd holds a
completed or terminal response, when a candidate exists, when either row is no
longer `unknown`, or when `updated_at` moved past the operator's evidence
snapshot. Applying writes the same `dispatch_failed` event shape as a qualified
failure, with the disposition and typed ground recorded in the event detail.
The connect-class transport path also settles through ordinary reconciliation:
a worker that fetches connect-class evidence for an unknown dispatch applies
the same transition itself.

A terminal provider response that is complete but carries no authored text —
for example a reasoning-first model that spends the whole output budget before
emitting prose (`finish_reason=length` with null content) — is definitive
execution evidence, not custody ambiguity: reconciliation classifies it as a
retryable `provider_execution` failure and applies the same evidence-gated
settlement when the dispatch is already `unknown`. The failure reason names
the finish condition so the writer can retry with a larger output budget or
another model.

Generation-control semantics are end-to-end: a project pause disables the composer
and exposes its authorized enable control; operator maintenance shows the maintenance
notice; provider unavailability and execution failure remain distinct typed outcomes.
Changing a backend generation policy requires a matching UI state and an integration
qualification case. An HTTP success from the web process alone does not establish this
semantic parity.

## Manual backup, verification, and restore rehearsal

The UI is the normal path. The equivalent operator commands are:

```bash
docker compose exec -T marginalia \
  python3 -m gov_webui.ops --data-root /data --backup-root /backups \
  --context-id erin-writing backup --workspace-id erin

docker compose exec -T marginalia \
  python3 -m gov_webui.ops --data-root /data --backup-root /backups \
  --context-id erin-writing verify /backups/erin/ARCHIVE.zip

docker compose exec -T marginalia \
  python3 -m gov_webui.ops --data-root /data --backup-root /backups \
  --context-id erin-writing restore-test /backups/erin/ARCHIVE.zip
```

Each ZIP contains a workspace-scoped library, all project context files,
project snapshots, and shared evidence/receipt files. `manifest.json` hashes
every member; the adjacent `.sha256` file hashes the complete ZIP. A restore
rehearsal extracts into a temporary empty root, validates every JSON record,
loads real session objects, and refuses a backup missing any enrolled
conversation file.

## Disaster restore without overwriting the old volume

Never restore into the live volume. Create a separate candidate volume and
restore there first:

```bash
docker volume create marginalia_restore_candidate
docker run --rm \
  --volume marginalia_backups_nfs:/backups:ro \
  --volume marginalia_restore_candidate:/restore \
  marginalia:local \
  python3 -m gov_webui.ops --backup-root /backups \
  --context-id erin-writing restore /backups/erin/ARCHIVE.zip \
  --target-data-root /restore

docker run --rm \
  --volume marginalia_restore_candidate:/data \
  marginalia:local \
  python3 -m gov_webui.ops --data-root /data \
  --context-id erin-writing preflight
```

Only after both commands pass should an operator point a temporary Compose
override at `marginalia_restore_candidate`, start it on a different port, and
verify the writing in the browser. Keep the original volume until that
verification and an additional backup both succeed.

## Routine checks

```bash
docker compose ps
curl -fsS http://127.0.0.1:8000/health/live
curl -fsS http://127.0.0.1:8000/health/ready
curl -fsS http://127.0.0.1:8000/v1/system
docker compose logs --tail=100 marginalia-backup
docker compose logs --tail=100 marginalia-generation
docker compose logs --tail=100 marginalia-providerd
docker compose logs --tail=100 marginalia-synthetic
tail -n 20 /backups/marginalia-synthetics.jsonl
```

An enabled schedule that cannot write logs a failed `backup_attempt` and keeps
polling. It never disables retention, changes application behavior, or writes
to `/data`.

See [RELIABILITY.md](RELIABILITY.md) for exact timeout layers, what each health
signal proves, synthetic cadence, and PASS semantics.

## Non-urgent operational TODOs

- [x] Enable a `main` branch ruleset that requires the `quality`, `test`, and
  `container` GitHub Actions checks while retaining an explicit, bounded
  administrator/emergency bypass. Public PR #2 and ruleset 25199414 implement
  the pin and required checks; administrator bypass applies to pull requests.
- [x] Route recurring synthetic failures through the existing operator Slack
  route. The scheduled observer consumes the existing JSONL; two consecutive
  failures notify the operator and a successful probe clears the alert. Source
  and observer freshness are supervised separately. Installation, verification
  and rollback are in [synthetic monitoring](../tools/monitoring/README.md).
- [x] Perform and document a blank-host restore drill from Marginalia backups.
  Rebuild the service on a clean host, verify the restored writing and service
  readiness, retain the original data throughout the drill, and record the
  backup identifier, image identifier, duration, and outcome.
  The [October 16 observations](BACKLOG-EXECUTION-2026-10-16.md) verified all
  66,371 members, keyed decryption, real external readiness and the exact
  560-message browser view; 98 original authored-file hashes were unchanged.
  The original guest-local observer stayed incomplete; its failed/incomplete
  verdicts were preserved, and the separate operator-path observation passed.
  Test VM outbound filtering can block Docker's loopback proxy. Observe the
  actual published operator endpoint; do not weaken readiness or infer a pass
  from a process alone. The drill did not exercise production failover or paid
  inference. Recovery keys remain separate from image and backup archives.

## Bounded-context rollout

Back up and verify the target workspace before activation. Context planning,
validation, deactivation, and activation do not call a provider. Only
`context-build` invokes the dedicated maintenance model.

```bash
docker compose exec -T marginalia python3 -m gov_webui.ops \
  --data-root /data --context-id erin-writing \
  context-plan --project-id PROJECT_ID

docker compose exec -T marginalia python3 -m gov_webui.ops \
  --data-root /data --context-id erin-writing \
  --model-config /path/to/models.json \
  --maintenance-model claude-context-summary \
  context-build --project-id PROJECT_ID

docker compose exec -T marginalia python3 -m gov_webui.ops \
  --data-root /data --context-id erin-writing \
  context-validate --project-id PROJECT_ID

docker compose exec -T marginalia python3 -m gov_webui.ops \
  --data-root /data --context-id erin-writing \
  context-activate --project-id PROJECT_ID
```

The report uses hashed session references and token/message counts, never story
text. Build work is resumable and idempotent: rerunning reuses source-identical
chunks, validated pairwise merges, dense-child reductions, and already-valid
summaries. Proactive builds target a bounded lookahead beyond the next immediate
request. Interactive generation never performs remote summary maintenance
inline; when coverage is behind it returns a fast typed preparation outcome and
schedules checkpointed work outside the request. Activation fails closed unless
every session that currently needs compaction has a source-valid summary
covering at least the required prefix.

Planning sizes each session against the same inputs the runtime uses: the
project's real fixed context blocks and the tokenizer of the model that session
will next use. `summary_ready` is therefore three-valued. `true` means proven
sufficient, `false` proven short, and `null` not provable from the available
configuration — for example when no model catalog is configured, so the session
tokenizer cannot be resolved. The accompanying `estimated` field says which
inputs were used. Only `true` counts toward the top-level `ready`, and the CLI
exit code follows that verdict, so `context-validate` can now exit non-zero
where an older build reported ready from placeholder sizing. Activation refuses
an unprovable verdict rather than treating it as ready. Readiness is evaluated
against a minimal prompt because no real prompt exists at planning time; a long
prompt can still require more coverage, and generation reports that exact
requirement when it happens rather than wedging.

Derived files live under:

```text
/data/.governor/CONTEXT/marginalia/context/
├── policy.json
├── SESSION.summary.json
└── SESSION.work.json
```

They are included in verified backups and restore rehearsals, but remain
rebuildable derived/operational state. They are not sessions, canon, artifacts,
search results, manuscript nodes, or authored context.

Rollback is immediate and provider-free:

```bash
docker compose exec -T marginalia python3 -m gov_webui.ops \
  --data-root /data --context-id erin-writing \
  context-deactivate --project-id PROJECT_ID
```

Deactivation leaves durable history and derived files intact. Monitor
content-free `context_allocation` logs (full, summary, recent, prompt, and
predicted-provider token counts), maintenance failures, and provider latency.
Do not raise provider timeouts, delete history, or activate a project whose
validation report is not ready.


## Host storage reserve

Operator-confirmed policy, 2026-10-04: keep at least **60 GiB free separately
on `/` and `/data`** (64,424,509,440 bytes on each filesystem). This is the
established late-September campaign floor, not a value inferred from today's
capacity. Cleanup may restore that reserve; campaigns must not lower it.

Prefer `/data` for worktrees, build caches, fixtures and temporary build
artifacts. Before material allocation, the campaign storage owner records free
blocks/inodes, active tenants and aggregate expected allocation, then rechecks
immediately before allocation. Root filesystem headroom is not permission to
place active campaign builds there. Existing installed runtime destinations,
such as the Docker daemon's fixed image store, require their own bounded
allocation accounting. Do not silently relocate them or prune unrelated data.

`/mnt/nfs1` may hold durable archive artifacts after mount/capacity/custody
verification. Active builds and correctness must not depend on NFS availability.
Every nontrivial campaign includes exact-object storage closeout, retaining
required evidence, unique commits and verified rollback while disposing only
owned outputs whose dependencies have ended. Missing tenant measurements and
concurrent host allocations remain explicit unknowns.
