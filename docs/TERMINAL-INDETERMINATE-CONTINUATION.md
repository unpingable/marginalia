# Interrupted generation and continuation

Operator decision: 2026-10-04, including the subsequent ordinary-user UX amendment.

Uncertainty about an old response must not permanently disable its project. An
occurrence stays UNKNOWN when its outcome cannot be established. That is distinct
from whether execution remains active. New work must refuse while execution may
still be active; absence of a process, elapsed time, or an error message alone is
not proof of closure.

The existing native provider custody protocol can establish local closure: an
exact-dispatch, digest-verified Available event is published after native inference
ownership has ended. A transport-failure or incomplete response receipt preserves uncertainty
about the response and upstream outcome. It is not proof of upstream cancellation,
nonexecution, or unbilled work. Reserved custody without that receipt remains
unproven and does not permit competing execution.

After proved closure, normal new input is allowed automatically. The writing
surface retains the submitted input outside canonical history, shows “Response
interrupted”, and restores the composer. It requires no special recovery action
or knowledge of custody terminology. Reload and restart preserve both the
interrupted occurrence and the ability to continue.

The original input, UNKNOWN status, request/provider identities, timestamps,
accounting and custody evidence remain intact. Continuation does not accept an
incomplete response, change UNKNOWN into success or failure, or replay the old
request. An optional user-initiated retry must create a new occurrence with explicit
diagnostic linkage. Partial text, if retained, remains explicitly incomplete and
outside canonical history. Missing provider status/IDs remain missing.

Browser and API must use the same projection and admission rule. New request
admission is atomic per session; exact old request identity remains idempotent.
The durable closure record binds the original request and dispatch to verified
provider evidence. It accepts only current native event variants with strict
shape, byte/digest and size checks. Native HTTP delivery can end while its response
still lacks a qualified terminal completion; that response remains UNKNOWN too.
Exact incomplete evidence is retained in the project store within the native
custody bound; browser and incident projections do not disclose those raw bytes.
The record adds an observation without rewriting historical custody. An authorized
fallback that is still owed retains session ownership until it settles; accepting
new input cannot race a deferred fallback into competing provider execution.
Incident reporting remains diagnostic only and grants no repair/deployment authority.

Qualification must exercise originating browser submission, terminal interruption,
ordinary next input, reload, backend restart, active/unproven refusal, concurrent
admission, exact-request deduplication, substituted/corrupt closure evidence, and
unchanged old UNKNOWN/canonical history. The original turn-24 occurrence is a
production verification target, never an instruction to resubmit that occurrence.

A nonempty response explicitly stopped by OpenAI `finish_reason: length` or
Anthropic `stop_reason: max_tokens` is incomplete. New occurrences retain that
response as indeterminate rather than canon. Previously accepted history is not
rewritten. Omitted completion metadata keeps the existing qualified contract.

Closure persistence and executor journal sealing are separate durable writes.
If the process dies between them, the worker discovers the exact existing
EXECUTING attempt by native dispatch identity and completes only local journal
bookkeeping from its existing bound executor plan. It does not prepare a new
AG/Docket run, fetch or submit inference, rewrite an older governance receipt,
or change the historical UNKNOWN. Ambiguous or substituted attempt identity
refuses sealing. After sealing, the old occurrence owns no recurring work.

Backup capture and command-log retention coordinate through a bounded directory
inode lock. Capture holds a shared lock over enumeration and byte capture;
publication and pruning hold an exclusive lock over only local log changes.
Provider/governance subprocesses run outside this lock. If capture contention
outlasts the publication bound, exact completed command output is retained in
private content-addressed command-observation custody and the actual result is
consumed. These observations require operator disposition after their diagnostic
or replay dependency ends; there is no automatic broad cleanup. Missing files,
pathname replacement, content mutation and malformed evidence remain refusals.


Repeated closure discovery and generation-store operations must release their
SQLite connections at the end of their owned scope, independently of garbage
collection. The transaction context still commits or rolls back before closing.
Callers deliberately acquiring a raw connection outside a context retain their
explicit lifetime. Native read-only journal discovery closes its handle too.
This resource rule adds no dispatch or reconciliation authority.
