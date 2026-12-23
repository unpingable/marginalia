# SPDX-License-Identifier: Apache-2.0
"""The boundary between noticing an interpretation and rewriting canon.

An analysis pass can offer its own readings of an author's world rules as defects
needing repair: disputing the scope of "all golems", reading an exclusion as a
sufficient condition, then citing counterexamples to a claim the author never
made. Other findings in the same pass can be mechanical and provable, such as a
world fact stored under a prohibition or a promotion that dropped its subject.

The invariant: a model may notice an interpretation. It may not promote that
interpretation into authority over the author's canon.
"""

from __future__ import annotations

from writer_fixtures import generation_writer_lock

from gov_webui.writer_lock import WriterLock

import json
from pathlib import Path

import pytest

from gov_webui.canon_review_store import (
    DIAGNOSTIC_ONLY_WARRANTS,
    MUTATION_ADMISSIBLE_WARRANTS,
    CanonResolutionStandsError,
    CanonReviewStore,
    evidence_fingerprint,
)


@pytest.fixture()
def store(tmp_path: Path) -> CanonReviewStore:
    return CanonReviewStore(
        tmp_path / "canon-review.json",
        project_id="saltmere",
        writer_lock=generation_writer_lock(tmp_path / "canon-review.json", create=True),
    )


# =============================================================================
# The two warrant classes are disjoint and mean opposite things
# =============================================================================


def test_warrant_classes_are_disjoint() -> None:
    assert not (MUTATION_ADMISSIBLE_WARRANTS & DIAGNOSTIC_ONLY_WARRANTS)


def test_an_interpretation_cannot_authorize_a_canon_edit(store: CanonReviewStore) -> None:
    """The central failure, stated as a property."""
    for warrant in sorted(DIAGNOSTIC_ONLY_WARRANTS):
        candidate = store.add(
            kind="world_rule",
            subject="golems",
            statement=f"a reading reached via {warrant}",
            warrant=warrant,
            target_anchor_id="forbid-1",
        )
        assert candidate.mutation_admissible is False


def test_source_fidelity_findings_remain_actionable(store: CanonReviewStore) -> None:
    """The boundary must not make the debugger timid about provable defects."""
    for warrant in sorted(MUTATION_ADMISSIBLE_WARRANTS - {"author_statement"}):
        candidate = store.add(
            kind="world_rule",
            subject="Wren",
            statement=f"a defect shown against the source via {warrant}",
            warrant=warrant,
            target_anchor_id="rule-1",
        )
        assert candidate.mutation_admissible is True


# =============================================================================
# Strengthening an implication into a sufficient condition
# =============================================================================


def test_implication_is_not_strengthened_into_sufficiency(store: CanonReviewStore) -> None:
    """Source states an exclusion. Sufficiency is the model's addition.

    "Since golems have never been alive, they cannot hear music" gives a
    necessary condition at most. Reading it as "having been alive is sufficient
    for hearing music", then citing a living person who hears nothing, argues
    against a proposition the author never wrote.
    """
    candidate = store.add(
        kind="world_rule",
        subject="hearing music",
        statement=(
            "the rule is defective: a living character has no ear for music, "
            "which contradicts having-been-alive enabling perception"
        ),
        warrant="strengthened_proposition",
        target_anchor_id="forbid-1",
        relied_on=["having been alive is sufficient for hearing music"],
    )

    assert candidate.mutation_admissible is False
    assert candidate.warrant in DIAGNOSTIC_ONLY_WARRANTS
    # It survives as something the author can read and answer.
    assert store.get(candidate.id).statement == candidate.statement


def test_a_proposal_targeting_an_anchor_needs_a_reason(store: CanonReviewStore) -> None:
    """Rewriting stored canon is a claim about it, not a bare author statement."""
    with pytest.raises(ValueError, match="source-fidelity warrant"):
        store.add(
            kind="world_rule",
            subject="golems",
            statement="reworded rule",
            target_anchor_id="forbid-1",
        )


def test_unknown_warrants_are_refused(store: CanonReviewStore) -> None:
    with pytest.raises(ValueError, match="unknown canon review warrant"):
        store.add(kind="world_rule", statement="x", warrant="seems_wrong_to_me")


# =============================================================================
# Author resolutions stick
# =============================================================================


def test_a_dismissed_reading_is_not_reopened_from_identical_evidence(
    store: CanonReviewStore,
) -> None:
    """The author answered "all golems". A later pass must not re-ask."""
    first = store.add(
        kind="world_rule",
        subject="golems",
        statement="the rule should apply only to the golems currently named",
        warrant="scope_interpretation",
        target_anchor_id="forbid-1",
    )
    store.resolve(first.id, status="dismissed")

    with pytest.raises(CanonResolutionStandsError, match="already dismissed"):
        store.add(
            kind="world_rule",
            subject="golems",
            statement="the rule should apply only to the golems currently named",
            warrant="scope_interpretation",
            target_anchor_id="forbid-1",
        )


def test_reaching_the_same_claim_by_another_route_does_not_reopen_it(
    store: CanonReviewStore,
) -> None:
    """Stickiness is keyed to the evidence, not to the argument made from it."""
    first = store.add(
        kind="world_rule",
        subject="golems",
        statement="the rule should apply only to the golems currently named",
        warrant="scope_interpretation",
        target_anchor_id="forbid-1",
    )
    store.resolve(first.id, status="dismissed")

    with pytest.raises(CanonResolutionStandsError):
        store.add(
            kind="world_rule",
            subject="golems",
            statement="  The rule should apply ONLY to the golems currently named  ",
            warrant="inferred_implication",  # different route, same claim
            target_anchor_id="forbid-1",
        )


def test_genuinely_new_evidence_may_still_be_raised(store: CanonReviewStore) -> None:
    """A closed question stays closed; a different one does not."""
    first = store.add(
        kind="world_rule",
        subject="golems",
        statement="the rule should apply only to the golems currently named",
        warrant="scope_interpretation",
        target_anchor_id="forbid-1",
    )
    store.resolve(first.id, status="dismissed")

    later = store.add(
        kind="world_rule",
        subject="golems",
        statement="a newly written scene states that one golem hears a song",
        warrant="contradictory_state",
        target_anchor_id="forbid-1",
    )
    assert later.status == "pending"


def test_fingerprint_ignores_the_warrant_and_normalises_whitespace() -> None:
    a = evidence_fingerprint(kind="world_rule", subject="Golems", statement="x  y", target="f-1")
    b = evidence_fingerprint(kind="world_rule", subject="golems", statement=" x y ", target="f-1")
    assert a == b


# =============================================================================
# Mixed pass: mechanical findings survive, interpretive ones are suppressed
# =============================================================================


def test_a_mixed_pass_keeps_the_provable_and_suppresses_the_interpretive(
    store: CanonReviewStore,
) -> None:
    """Two provable defects and three readings in one pass."""
    findings = [
        ("category_misclassification", "a world fact is stored under a prohibition category"),
        ("dropped_subject", "promotion dropped the subject 'Wren:' from this rule"),
        ("scope_interpretation", "'all golems' probably means only the named golems"),
        ("strengthened_proposition", "having been alive should be sufficient for perception"),
        ("ontology_clarification", "music should be described as memory rather than sound"),
    ]
    candidates = [
        store.add(
            kind="world_rule",
            subject="saltmere",
            statement=statement,
            warrant=warrant,
            target_anchor_id="forbid-1" if "prohibition" in statement else "rule-1",
        )
        for warrant, statement in findings
    ]

    actionable = [c.statement for c in candidates if c.mutation_admissible]
    diagnostics = [c.statement for c in candidates if not c.mutation_admissible]

    assert actionable == [
        "a world fact is stored under a prohibition category",
        "promotion dropped the subject 'Wren:' from this rule",
    ]
    assert len(diagnostics) == 3
    # Nothing is silently discarded; the author still sees every reading.
    assert len(store.list(status="pending")) == 5


# =============================================================================
# Records written before warrants existed
# =============================================================================


def test_existing_records_load_as_author_statements(tmp_path: Path) -> None:
    """Prior candidates all came from prose capture, which is authorial."""
    path = tmp_path / "canon-review.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "next_sequence": 2,
                "updated_at": "2026-09-01T00:00:00+00:00",
                "items": {
                    "cap-1": {
                        "id": "cap-1",
                        "project_id": "saltmere",
                        "kind": "character",
                        "statement": "Casper: considerate",
                        "status": "pending",
                        "created_at": "2026-09-01T00:00:00+00:00",
                        "updated_at": "2026-09-01T00:00:00+00:00",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    item = CanonReviewStore(
        path, project_id="saltmere", writer_lock=generation_writer_lock(path, create=True)
    ).get("cap-1")
    assert item.warrant == "author_statement"
    assert item.mutation_admissible is True
    assert item.target_anchor_id is None
