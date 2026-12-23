# Reporting an operational failure

Use **Report this failure** on a generation failure, blocked response, or unknown
outcome. Describe what you observed, then choose **Save report**. Marginalia shows
an `incident-*` handle when the report has been saved durably on this machine.

`Saved for diagnosis` means local evidence exists. This first version does not
invoke a coding agent or another model, send the report elsewhere, change story
state, or deploy a repair. An operator can inspect the saved report through
`GET /v1/incidents/{incident_id}?project_id={project_id}` and use its identifiers
to investigate under the existing repair and deployment workflow.

The report contains the selected project/session/generation or refusal identity,
frozen original generation revision and context fingerprints where available,
bounded event and dispatch identities, provider diagnostics exposed by the
execution path, capture deployment identity, and your note. Actual provider HTTP
status remains separate from an upstream error code. Exposed request/error IDs
and UTC observation times are preserved. Original generation deployment remains
explicitly unavailable when older records never retained it.

Story history, assembled prompts, raw provider response bodies, arbitrary logs,
and credentials are not automatically attached. Your note is included as your
observation; avoid pasting material you do not want retained. Notes are limited
to 4,000 characters, reports to 64,000 bytes. Provider diagnostics retain the latest
available observation; event/dispatch lists are bounded and say when older
entries are omitted. The report is a reproducible diagnostic handle, not a full
narrative replay bundle.

Reports remain immutable after later project changes. Retrying the same report
submission returns the saved evidence, including if the original unknown outcome
has since recovered. A first report after recovery can still name a historical
failure proved by the server's event ledger; its current status and historical
failure event are recorded separately. A clean success with no recorded
operational failure is outside this first version.

Report evidence is project scoped and participates in existing workspace
backup/restore. Testimony and source facts are separate. Reporting itself grants
no repair, canon, disclosure, or deployment authority; any separately authorized
repair campaign retains its own tests, review and promotion boundaries.
