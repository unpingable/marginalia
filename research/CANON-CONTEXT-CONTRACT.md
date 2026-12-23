# Canon context: optional author metadata

Activated by the owner on 2026-10-16. This implements the classification half
of the existing canon plan and its twelve temporal cases. It does not activate
Gutenberg or the separate model challenger campaign.

## Inventory and crosswalk

At Marginalia base `410513763197e20c1fb0e12982f2010e5f418bed`, live
`fixed_context.accepted_canon_message` renders accepted anchors for generation
and operator budget planning. `project_state.canon_fingerprint` freezes their
identity at admission and acceptance. `canon_review_store` and `canon_scope`
already protect author promotion, explicit category closure and retirement.
Those guards remain authoritative; a diagnostic is never a mutation warrant.

Continuity source `250ba122e0f53ec91c1880305247fb7689b398b8`,
`src/continuity/memory/policy.py` SHA256
`883a65e8fdd513f6861c9f292204055845a4f8d7dc551864cd44f597181f0b32`,
requires explicit promotion before inferred material becomes actionable.
`src/continuity/rely_export.py` SHA256
`35b71e070103d4263818bca06f47119ec1724e12dcac7241e9b9340f97b011a6`
separates observation from later reliance. These are conceptual constraints,
not a new runtime dependency or a fiction chronology implementation.

Skunkworks source `f761e5ca318a69ec8de32b62d82c8349ef7cc5e5` contains
`playground/LeanProofs/Scratch/TemporalCustody.lean` SHA256
`3453f3325090e39798d328702a2821dea3c16a8f5a2a046dd6879c74c9c231cf`
and `formalization/Calculi/Scratch/TemporalTrajectory.lean` SHA256
`d1ca007ba61132751a994aad1dfe9d31d7662a1f5989b65adda269a8da3f0061`.
Their declarations separate citation-time validity from execution-time
admissibility and local freshness from composed trajectory freshness. These
Scratch research models are not imported into the current product, and this
lane does not claim to have kernel-checked them. Their numeric expiry semantics
do not define fictional world time. TemporalClosureKernel and Alibi host
diagnostics address different operational questions and are not reused.

[OWL's open-world distinction](https://www.w3.org/TR/owl2-primer/) supports the
existing refusal to infer exhaustive categories from observed members.
[OWL-Time](https://www.w3.org/TR/owl-time/) distinguishes interval relationships
and ordering. Neither document supplies a product dependency or a conformance
claim. WLP remains retired. No cross-repository format is introduced.

## Representation and behavior

One optional, versioned, context-bound `marginalia/canon-context.json` contains
named events, independent world and narrative partial orders, and structured
claims linked to exact accepted fact anchors. Claim fields separate subject,
property, value, scope, world truth from knowledge/belief/perception, observer,
validity bounds, revelation, narrative position and an optional scene-use event.
Canon registration order establishes no temporal relation. No calendar dates,
natural-language inference, bulk migration or ontology engine is introduced.

Authors supply metadata through an explicit editor. Server-computed anchor
digests returned with the displayed facts bind each save to the author's observed
source, including new claims and explicit re-entry. Missing or changed observed
digests are refused rather than stamped against an unseen current fact.
Removed or changed anchors make their metadata
stale: it is shown for correction and excluded from prompt/classification.
Full replacement uses a project lock and expected-version compare-and-swap;
invalid references, cycles and reversed intervals are refused. File replacement
is atomic and synced. Reads do not create this file. Clearing metadata preserves
the revision counter but restores the legacy prompt and fingerprint.

Validity intervals are start-inclusive and end-exclusive. Unknown endpoint
ordering stays unknown; no pair is called contradictory without provable
overlap and matching subject/property/scope/perspective/observer. Unequal
values are alternatives for one author-selected property, not semantic negation
in arbitrary prose. Authors should use a single-valued property for comparisons.
Disjoint intervals are transitions only after each interval's non-emptiness is
established. An unknown start relative to its own end cannot establish a
transition merely because that end precedes another interval's start.
Distinct observers can disagree without a
world contradiction. Explicit author links distinguish refinement, corrected
classification and supersession; they label diagnostics only and do not retire
anchors. Later revelation compares narrative order, never world validity.
Knowledge use is checked against an explicitly authored acquisition/loss window
in world order. Unknown applicability is reported, not guessed.

Only active metadata enters the shared fixed context, so all existing budget
paths count it. Any nonempty stored metadata participates in the frozen canon
fingerprint, including stale metadata conservatively. With no metadata, prompt
bytes and fingerprints remain exactly as before. No model output can write
this structure or acquire a new promotion warrant through it.

## Formalization consideration

Decision owner: Codex implementing the owner-approved scope. Durable proposition:
reachability in an acyclic authored graph means precedence in every consistent
linear extension; incomparable events remain unknown. A bounded exhaustive test
enumerates every three-event directed graph and every linear extension,
independently checking reachability, cycle refusal and unknown order. This is
finite evidence, not a proof for arbitrary graph size. Limits of 64 events,
128 edges per ordering and 128 claims bound rendering and pair comparisons.
The twelve named temporal fixtures plus the existing six ontology authority
cases cover intended classifications and the mutation boundary. API tests cover
CAS, source changes, context mismatch, absent-file behavior and fingerprints.
These bounded checks and explicit prose suffice for this local feature. General
temporal/epistemic logic and cross-language proofs remain outside this claim.

## Rollback and custody

Old images ignore this optional file. Before any author opts in, the immediate
inverse remains exact. After opt-in, rollback must export metadata, stop new
admission and settle existing requests, then explicitly disable metadata before
running an old image; do not claim an old image preserves temporal behavior.
Returning to the new image can restore the exported file after source checks.
The new image can disable metadata through its normal editor without altering
accepted anchors. No historical qualification verdict is changed.
