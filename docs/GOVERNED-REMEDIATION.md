# Marginalia governed remediation

Implementation lane: `repair/governed-self-remediation-20261004`, beginning at
`86f927acfe3b5d326f01abbc243de858591d893b`. The reliability deployment remains
separately qualified. This document specifies authority; it does not assert that
the end-to-end remediation campaign has passed.

## Reporting and evidence

“Report this failure” authorizes investigation of that bounded occurrence. It
does not grant source, credential or deployment authority. Original incident
bytes remain immutable. Remediation stores their hash and appends a separate
audited chain of ownership, diagnosis, reproduction, source, test, artifact,
deployment, verification and disposition receipts. Multiple reports of the same
project/session/occurrence share one remediation identity.

The original envelope holds the available timestamp, occurrence/project/revision,
provider/model route, observed outcome, bounded diagnostics, description and
deployed source identity. Unexposed upstream status and request/error IDs remain
explicitly absent; application HTTP status must not be substituted for upstream
HTTP status. Later findings cannot overwrite the original uncertainty.

## Operator authority

A separately installed, owner-only policy chooses one repository, exact incident
baseline, qualified reference, controller digests, runners, provider route,
resource budgets and deployment target. Policy, runners, controller code and
credentials are outside the candidate worktree. Reporting content cannot choose
or replace any of them.

The first automatic repair class is exact restoration of one enrolled Python
function from a previously qualified reference. Every other source byte and mode
must remain unchanged. The agent must produce a new bounded JSON regression
witness that concretely fails before restoration and passes afterward. Changes
to any other function, semantics, persistent format, dependencies, infrastructure,
account policy or authority require human review. A provider outage is a valid
external-failure disposition and does not justify source changes.

The remote coding agent receives approved public source, synthetic reproduction
inputs and a restricted diagnostic metadata projection. Household prose, user
testimony, raw errors/logs, authentication material and unrelated project state
remain local. The JSON tool protocol permits bounded file reads/searches,
hash-bound edits, fixed tests, classification and candidate sealing. It has no
shell, arbitrary filesystem, policy, deployment or credential tool.

Search returns a zero-based UTF-8 byte offset for each matching line. File reads
use that byte coordinate; search line numbers are for display only.

The witness-path example is rendered from the validated operator policy, never
incident data. Model feedback distinguishes only the fixed refusals
`invalid_action_json`, `witness_file_id` and `evidence_not_held`; all other
exception messages remain undisclosed. The strict JSON, path, evidence and
budget boundaries remain unchanged.

Trusted mechanics use the current native AG/Docket boundary for each distinct
reproduction, coding, qualification, build, deployment, verification and rollback
occurrence. SQLite records are custody and ownership records, not a replacement
authorization mechanism. Reusing the operator's physical signing identity does
not grant that identity to the model. The fixed controller may use only its
predefined Marginalia deployment boundary; no incident expands that boundary.

## Execution and recovery

Candidate code runs in a separate container: network disabled, source/runner/input
mounts read-only, filesystem read-only, UID 1000, capabilities dropped, bounded
memory/PIDs/tmpfs/logs and an intrinsic deadline. It receives no production
volumes, credentials, host home or Docker socket. The trusted deployment
controller and the coding model have different execution and authority boundaries.

An isolated target may retain the operator-enrolled native OpenRouter credential
bind already present on its provider container. Only that provider role, the
fixed `/run/credentials/marginalia-providerd/openrouter-api-key` destination,
explicit read-only configuration and the identical existing read-only bind
declaration qualify. The container must use the enrolled predecessor or a
candidate named by this target's recorded deployment intent. Duplicate binds,
other services, changed sources/destinations and writable binds refuse. Frozen
operator Compose hashes choose this handle; incident and model content cannot.
No credential bytes are read, copied or disclosed by this admission check.

This retention rule repairs the installer/validator mismatch witnessed in the
2026-10-05 real remediation run: the installer already authorized this exact
external bind, while the validator rejected it before replacing any service.
Mount metadata proves the declaration, not atomic identity of the host file.
The protected credential source remains under trusted operator custody and must
stay stable during replacement. This does not claim to contain concurrent root
mutation of that source or expand the coding agent's filesystem access.

Formalization consideration (owner: Root): base source
`e93516bda1d20b6f8ca7c24727060dbc6884c57b`; result identity is recorded in the
repair receipt. Proposition: every admitted outside-fixture bind satisfies the
single retained provider-handle predicates above. Parameterized positive and
negative vectors test each predicate, including recorded candidate rollback
eligibility; prose records the trusted-host assumption. Practical tests are
sufficient for this narrow declaration check. Atomic host pathname/content
custody is outside this proposition and remains unproved by Docker metadata.

One incident has one active owner. A global coding slot bounds model work, and a
global deployment slot remains held through verification or rollback. Kernel
locks serialize overlapping local supervisors; leases alone never establish
execution death. Before effects, the executor records exact plan/dispatch,
boot/PID namespace, PID/start-time and process-group identity. Original group
closure, every original provider call, and every original test container require
separate proof. A missing acknowledgement never authorizes replay.

An optional operator-installed runtime-owner descriptor names the exact original
controller container and image with its boot/PID namespace. Its pathname is
supplied by the fixed service environment in `MARGINALIA_REMEDIATION_RUNTIME_OWNER`,
outside source/candidate custody. No model tool sets environment variables. Only
the stopped original enrolled container can establish closure across PID
namespaces. Missing identity, inaccessible evidence or contradictory custody
requires reconciliation; no elapsed-time guess releases resources.

Cross-namespace owner recovery requires a private PID namespace, an unprivileged
container, no automatic or recorded restart, and valid original start/finish
timestamps. Shared PID namespaces and missing profile evidence refuse closure.
This relies on the current Linux namespace-init retirement contract and the
trusted Docker lifecycle observation; it does not claim a direct physical
cgroup-empty measurement. Household replacement requires its separate qualified
producer fence and native-provider census.

Recovery inspects the original native dispatch and existing lower-level
receipts. It may append observational custody; it cannot start another model
call, test, build, rollout or retry merely to determine what happened. Completed
receipts are bound to original input, full frozen source, witness, runner,
profile and producer identities. Original coding baseline trees and independent
baseline trees may differ; their valid receipts are checked separately.

## Promotion and closure

Only a clean committed repair with an independent failing/passing witness and
passing frozen qualification may build. Deployment requires exact source and
artifact identity, a verified predecessor/rollback point and the fixed target.
Deployment success is distinct from repair success. Verification checks the
original reproduction, readiness, unrelated-project operation, input custody
and unchanged canonical history. Only then can the incident close as
`REPAIRED_AND_VERIFIED`.

A failed verification authorizes a separately admitted rollback occurrence,
followed by a new verification occurrence. The failed outcome remains failed.
The same failed repair cannot repeatedly redeploy. Attempt/action/model/token,
storage and runtime budgets remain cumulative. Exhaustion requires explicit
operator review, rather than resetting a budget or silently retrying.

Terminal dispositions include repaired/verified, repair failed, deployment
failed/rolled back, not reproduced, external failure, expected behavior,
indeterminate and human review required. Operator status exposes owner, lease,
reproduction, repair commit, qualification, deployment, verification, rollback
and review requirements without exposing original testimony or credentials.

## Hard review gates and current qualification boundary

Stop before destructive live-data changes, migrations/incompatible state,
weakened correctness/durability/provenance/privacy/security, new product semantics,
privilege or credential expansion, account/billing changes, infrastructure outside
Marginalia, unreliable rollback or unknown deployment identity. Stop when existing
invariants do not select between materially different repair designs.

Household automatic rollout currently refuses: a chat maintenance marker alone
does not fence background context/synthetic or previously admitted work. Isolated
target qualification cannot certify that household fence. End-to-end model repair,
deployment, verification, rollback and worker-loss campaign receipts remain
required before this lane may claim completion.

Host storage keeps at least 60 GiB free separately on `/` and `/data`; campaign
storage uses `/data` under aggregate admission and exact-object closeout. The
canonical reserve is recorded in `docs/OPERATIONS.md`.


## Terminal pre-effect deployment refusal

A closed deployment executor may have refused before recording the inner target
intent. Its immutable occurrence remains failed; recovery must not replay it or
leave the shared deployment slot permanently occupied. The observer first proves
original execution closure, retained same-boot execution identity, validated outer
intent and original build/qualification bindings. Under the existing target lock,
GET-only observation must establish unchanged ready predecessor identity and no
records in that exact candidate/source attempt directory. Missing evidence,
possibly active execution, another host boot, any inner record, divergent target
or unavailable readiness stays indeterminate. No candidate verification is
invented for the unchanged predecessor.

The registry releases only the exact occupied slot for that terminal failed
occurrence, matching its own successful build, enrolled predecessor and canonical
proof digest. Release appends an idempotent event; it does not rewrite the original
incident/result or grant another deployment. Recovery then closes REPAIR_FAILED.
A later independent incident still requires the ordinary complete pipeline.

Formalization consideration: source predecessor 3db1dc6; resulting commit is
recorded in campaign qualification custody. Proposition: pre-effect release
implies a closed original attempt, absent inner mutation intent and unchanged
ready enrolled predecessor, while preserving failed history and unrelated slot
ownership. Scope assumes protected target records were not independently deleted
or replaced and all target effects follow the durable inner intent; same-boot
checking excludes host-power-loss ambiguity. Practical deterministic process,
intent, tuple, owner-generation, digest, duplicate-release and interrupted-closure
cases suffice for this bounded repair. They do not prove arbitrary Root writers
or filesystem loss cannot erase evidence. Decision owner: Root. No new schema,
authority, retry semantic or runtime is introduced.


## Candidate source belongs to the current incident

The installed pipeline and validated action plan select the current job checkout:
`jobs_root / job_id / candidate`. The target adapter retains its immutable profile
and binds that exact source path separately. Binding must remain within the same
operator-enrolled jobs namespace as the original profile source, use a valid job
identity and normalized paths, and refuse symbolic links in the path. Deployment
still independently verifies the clean commit against the built source revision.
Incident text, provider output and ambient environment cannot select the path.
This prevents a later incident from being checked against the first incident's
checkout without loosening the existing source or filesystem boundary.

Formalization consideration: source predecessor ac4dfa43; resulting source and
qualification identities are recorded in campaign custody. Proposition: a native
controller's target source binding equals its validated current job's candidate,
inside the enrolled jobs namespace, while the frozen target profile and clean
commit checks remain intact. Decision owner: Root. A deterministic two-job witness
and source/path/job/dirty-commit negative cases suffice for this bounded binding
repair. Protected operator custody and controller/plan validation remain explicit
assumptions; these cases do not establish safety under arbitrary Root replacement
of the enrolled namespace. No new report authority, schema or runtime is added.
