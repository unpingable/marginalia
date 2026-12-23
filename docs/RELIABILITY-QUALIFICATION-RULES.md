# Qualification dimensions that must remain coupled

The September campaign measured many useful invariants. October escaped defects
show that validating each layer separately missed the deployed combination of
browser origin, asynchronous ownership, provider custody, and process lifetime.
This is a qualification rule set, not a promise that every future defect is covered.

| Escaped defect | Missing dimension or assumption | Reusable qualification rule |
| --- | --- | --- |
| First submit failed on LAN HTTP | localhost browser tests ran in a trustworthy origin with crypto helpers unavailable at the household origin | Exercise the actual deployed origin and capability set. A localhost pass cannot substitute for non-localhost plain HTTP. Compare delivery bytes/digests and randomness properties when providing compatibility fallbacks. |
| Terminal typed HTTP 200 error remained UNKNOWN | mock providers returned exceptions or ordinary status errors instead of exact protocol-terminal event custody carrying an error envelope | Test exact deployed transport receipts: HTTP status, upstream error code, terminal marker, digest, malformed/untyped negative controls, and subsequent independent work. Keep unavailable evidence unavailable. |
| Restart lost required summary coverage | ordinary maintenance tests started clean or checkpointed completed chunks without validating every interrupted source/coverage transition | Derive owned work from actual durable state. Inject death before the first await, between chunks, after completion and before acknowledgement, and across source-prefix changes. Test ownership recovery for more objects than a startup admission batch. |
| Timeout left a descendant holding resources | subprocess tests observed leader exit and output without following child process groups or independent resource use | Qualify owned descendants, TERM-ignore, closed pipes, kernel resource ownership and immediate independent continuation. Record the separate-session boundary and kernel assumptions; leader exit is insufficient. |
| Browser recovery displaced submitted input | successful-submit fixtures omitted reopening during delayed asynchronous session binding | Couple draft identity to exact project/session and hold session GETs while user actions arrive. Test failed/abandoned loads, overlap, bounded timeout, and post-load input preservation. |
| Closed response body remained UNKNOWN forever | UNKNOWN fixtures represented held work that could later finish, rather than an immutable incomplete transport receipt | Close a real HTTP response after headers and before its declared body finishes. Distinguish remote execution uncertainty, locally closed delivery, and live Reserved work. Test originating browser waiting, fresh-browser reload, new-ID admission, exact replay and revision acceptance separately. |

For sustained concurrency and lifecycle qualification:

1. Hold project A at an actual external I/O boundary while B requests fresh work,
   reads existing custody and reloads. Measure both queueing and useful progress.
   Do not infer concurrency from a configured numeric ceiling.
2. Keep the authoritative writer serialized over short state transitions. Prove
   that unrelated external I/O does not hold its lock; reverse completion order
   must preserve cumulative budgets and exact reserved dispatch identity.
3. Exercise duplicate owners in separate processes, not only repeated calls in
   one event loop. Kernel/lease ownership must survive stale in-memory snapshots
   and become reclaimable after the original process dies.
4. Admit new projects while earlier work is still active. A pool that joins a
   fixed batch before scanning again is still a cross-project blocking mechanism.
5. Hold readiness, expiry-audit, and durable-store boundaries independently.
   Auxiliary work must not consume the generation admission/settlement owner.
   Measure and name configured global bounds when capacity is legitimately full.
6. Inject crashes before starting, during execution, after side effects and before
   acknowledgement. Preserve uncertain custody; rejoin exact identities rather
   than treating owner loss as permission to replay externally visible work.
7. Cross actual context-preparation boundaries repeatedly. A long history whose
   policy never schedules maintenance is a distinct qualification case. Report
   policy, coverage floors, tasks, checkpoints and completion/ownership identity.
8. Freeze incident bytes, then advance/restart the project and retry reporting.
   Every disclosure projection independently enforces its bounds. Test malformed
   diagnostics even if today's producer already normalizes them.
9. Keep browser API substitutes, actual adapter/durable-store tests, exact companion
   process fixtures and real provider journeys separately labeled. A substitute
   can establish user interaction behavior but cannot prove daemon concurrency,
   compaction, provider failure semantics or deployment recovery.
10. Accept receipts independently: source and installed-code hashes, executable
    identity, terminal records, history prefixes, input preservation, request
    multiplicity and recovery. Passing counts alone are insufficient.
11. Do not equate a released provider slot with a recovered conversation. Exercise
    each non-authored outcome through the browser and server together; an enabled
    Send button, a warning that submission is unsafe, and permissive new-ID
    admission can disagree. A permanent receipt cannot improve through repeated
    fetches. Preserve the uncertainty and identify any required product decision.
12. Preserve response status and permitted request IDs at the boundary where they
    first become available. A body-read failure can discard already received
    headers. Record absent custody fields explicitly; neither configured route
    identity nor application HTTP status substitutes for upstream observations.


13. Capture actual backup namespaces while an actual concurrent writer publishes
    and prunes operational records. Freeze enumeration and byte capture together;
    test the deployed read-only mount separately from mode bits. Observer
    contention must not undo completed provider/governance work or discard its
    unique observation. Retain arbitrary-file mutation refusal controls.
14. Cross every durable write boundary between closure proof and executor
    acknowledgement. Kill the process after proof persistence, reopen both
    journals, and prove automatic local-only sealing without provider fetch,
    replay, new governance authority, or rewriting historical uncertainty.
15. Exercise exact HTTP completion metadata as well as transport failure.
    Nonempty length-limited output is incomplete even when HTTP succeeded.
    Browser recovery, canonical exclusion and preservation of the old occurrence
    must agree across reload, restart and subsequent ordinary input.


16. Test resource release independently of garbage-collection timing. Record
    descriptor limits and live descriptor ownership while repeatedly reading
    many stores and reclaiming closed work. A database transaction context does
    not imply connection closure. Qualify lexical release, commit, rollback,
    initialization errors and explicitly owned raw connections; retain exact
    SQLite error codes and an independent OS descriptor check. Do not explain
    an earlier failure as resource exhaustion without its contemporaneous trace.

Use bounded deterministic held/released fixtures to partition provider/network
latency, scheduler queue latency, lock waits and durable-state contention. Remote
provider wall time includes network and upstream processing unless the provider
exposes narrower timings; do not manufacture a precision the evidence lacks.

Formalization consideration: unique ownership, bounded admission, reservation
accounting and evidence/authority separation merit small bounded state models
where practical. Bind model assumptions to process tests and exact source hashes.
A model of atomic transitions does not prove filesystem durability, kernel signal
delivery, transport deadlines, fairness or real-world provider availability.

This document's final acceptance is tied to the second campaign report and exact
source/result identities. It adds reusable required dimensions; it does not weaken
existing negative controls or reinterpret operational failures as successful turns.
