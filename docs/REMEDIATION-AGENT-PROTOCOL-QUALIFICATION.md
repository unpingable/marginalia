# Agent sealing protocol qualification

The real incident in `real-remediation-loop/4f6a7f81-32e0-4e8f-b6c9-7fae91b8cf05`
produced a new failing/passing witness and the exact reference restoration, but
attempted to seal using a witness pathname, then before classification. The
second refusal lacked an actionable fixed reason. Classification consumed the
twelfth and final model call; the incident closed `REPAIR_FAILED` without deploy.
The bounded exchange projection has SHA256
`32231b713eae544d582fccab9bb2829d08a024c9519e7b30ee8de688512340c9`.

The protocol now identifies evidence IDs as the exact `run_tests.receipt_sha256`
values and explains that classification must precede sealing. The existing
`candidate_requires_known_class_and_new_regression` reason joins the fixed model
feedback enumeration. Tools, budgets, evidence custody, classification checks,
new-witness checks and exact-reference restoration requirements are unchanged.

Formalization consideration (decision owner: Root): source predecessor
`71b95da20832cb46ed32493bf5ece21e8d03aa2d`; original agent-file SHA256
`7e99d6ae58be889555da343136749c699245a87f469e1f3fcdee28fcdc4437f1`;
focused resulting agent-file SHA256
`bc9758ea4ea7b24b2ba9572fbbce2ec1bda4b90d690a5ed573e06853906d002b`.
Proposition: protocol clarification and one fixed refusal enum improve recovery
guidance without granting authority or relaxing candidate acceptance. Practical
tests and prose suffice for this constant-only change: a deterministic replay of
the observed refusal sequence fails before the change and passes afterward;
unclassified/missing-witness sealing still refuses; unrelated exception prose
remains generic. This does not prove a model will choose the right next action or
complete within its budget.

Focused qualification: nine cases passed, including a nine-turn local replay
with held failing/passing receipts and idempotent result retrieval. These are
typed fixture receipts, not real-provider or deployment evidence. Source/test
hashes, raw logs, storage disposition and the lane notice live in campaign
`protocol-feedback-focused/64608f3e-6037-4662-a0e4-33b531623898` custody. Root must
qualify the resulting runtime artifact and rerun the real incident loop before
claiming end-to-end closure.

Root review removed the literal protocol substring assertion and applied the required
Ruff formatting before broader qualification. The recorded behavioral replay and
both refusal controls remain. The committed agent-file SHA256 is
`f94ec7ceaca5acd23f1159b85bec63a34d111b3510681e85533b287897e48a6d`; focused receipts preserve their exact earlier source identity.

## New witness must precede the source patch

The third real loop, `real-remediation-loop/8c75e502-a023-4227-9eca-472737913e59`,
attempted the correct source restoration before creating a new baseline-failing
witness. The existing prerequisite guard refused both source-patch attempts, but
generic feedback led to repeated reads and exhaustion of the unchanged twelve-call
budget. It closed `REPAIR_FAILED` without deployment. Its bounded exchange
projection SHA256 is `eeb3e5294adb19f1602a57a84928c75e6ae5c4bdd49c182c37ca2234bf0e1590`.

The same `apply_patch` operation creates a new synthetic witness using the admitted
witness path, `before_sha256=null`, and an insertion into an absent file. The
protocol now states that operation explicitly and orders witness creation and a
baseline failure before any source patch. Only the existing fixed
`independent_reproduction_and_new_negative_witness_required` reason is newly
disclosed; its guard and all tools, authority and budgets remain unchanged.

Formalization consideration (decision owner: Root): predecessor
`78617be43ca83b3ca58b1c8aa860069805071315`; original agent SHA256
`f94ec7ceaca5acd23f1159b85bec63a34d111b3510681e85533b287897e48a6d`;
resulting agent SHA256
`c121e6062395053b2a2f6d4f86ca23968dab9fe741bc5be7d9d0d7bf04f78e0c`.
The proposition remains bounded: fixed prerequisite feedback permits useful
diagnosis while preserving refusal before independent reproduction and a new
negative witness. A deterministic seven-turn recorded-order case fails before
this change and passes afterward, preserving the original source/evidence at
the refused action, then producing the negative/positive witness and a sealed
proposal. Existing reproduction and sealing refusal controls also pass: four
focused cases total. Practical tests and prose suffice for this constant-only
change; they do not prove that a real model follows the instructions or converges
within its budget. Exact source/test identities, raw records and temporary-storage
disposition reside in `witness-order-feedback-focused/3cf4bde1-57e1-4403-bfb8-fc0a47c06b2d`.
Root's broader artifact qualification and real loop remain required.
