# SPDX-License-Identifier: Apache-2.0
"""The twelve approved temporal cases, finite order model and persistence boundary."""

from itertools import permutations
import hashlib
import json

import pytest
from writer_fixtures import generation_writer_lock

from gov_webui.canon_context import (
    Claim,
    ContextDocument,
    ContextInput,
    Event,
    EventOrder,
    classify,
)
from gov_webui.project_state import canon_fingerprint
from test_marginalia_product import product_client as _product_client


@pytest.fixture()
def product_client(request):
    fixture = request.getfixturevalue("_product_client")
    _, adapter = fixture
    adapter._get_canon_review_store()
    return fixture


def document(*claims, world=(), narrative=()):
    return ContextDocument(
        context_id="fixture",
        events=[Event(id=name, label=name) for name in ("early", "middle", "late")],
        world_before=list(world),
        narrative_before=list(narrative),
        claims=list(claims),
    )


def claim(id="a", **changes):
    return Claim(
        id=id, anchor_id="world-1", subject="Halo", predicate="rank", value="Sergeant", **changes
    )


def kinds(value):
    return [item["classification"] for item in classify(value, value.claims)]


def observed_claim(client):
    value = claim().model_dump()
    anchors = client.get("/v1/story/canon-context").json()["anchors"]
    value["source_sha256"] = next(
        a["source_sha256"] for a in anchors if a["id"] == value["anchor_id"]
    )
    return value


def test_01_late_reveal_can_have_earlier_world_truth():
    value = document(
        claim(valid_from="early", revealed_at="late"),
        claim("b", valid_from="early", revealed_at="early"),
        world=[("early", "late")],
        narrative=[("early", "late")],
    )
    assert kinds(value) == ["later_revelation"]
    assert value.claims[0].valid_from == "early"


def test_02_property_change_across_disjoint_intervals():
    a = claim(valid_until="middle")
    b = a.model_copy(
        update={"id": "b", "value": "Captain", "valid_until": "", "valid_from": "middle"}
    )
    assert kinds(document(a, b)) == ["temporal_transition"]


def test_03_character_knows_after_acquisition():
    value = document(
        claim(perspective="knowledge", observer="Inez", valid_from="middle", used_at="late"),
        world=[("middle", "late")],
    )
    assert kinds(value) == []


def test_04_speech_before_knowledge_is_flagged():
    value = document(
        claim(perspective="knowledge", observer="Inez", valid_from="middle", used_at="early"),
        world=[("early", "middle")],
    )
    assert kinds(value) == ["knowledge_before_acquisition"]


def test_05_observer_disagreement_is_not_world_contradiction():
    a = claim(perspective="belief", observer="Inez")
    b = a.model_copy(update={"id": "b", "observer": "Nouran", "value": "Captain"})
    assert kinds(document(a, b)) == ["observer_disagreement"]


def test_06_subtype_refinement_is_an_explicit_author_link():
    a = claim()
    b = a.model_copy(
        update={
            "id": "b",
            "predicate": "subtype",
            "value": "synthetic",
            "relation": "refinement",
            "related_to": "a",
        }
    )
    assert kinds(document(a, b)) == ["refinement"]


def test_07_same_time_incompatible_values_are_contradiction():
    a = claim(valid_from="early", valid_until="late")
    b = a.model_copy(update={"id": "b", "value": "Captain"})
    assert kinds(document(a, b, world=[("early", "late")])) == ["contradiction"]


def test_08_explicit_supersession_is_distinct_from_revelation():
    a = claim()
    b = a.model_copy(
        update={"id": "b", "value": "Captain", "relation": "supersession", "related_to": "a"}
    )
    assert kinds(document(a, b)) == ["supersession"]


def test_09_absent_metadata_preserves_old_prompt_and_fingerprint(product_client):
    client, adapter = product_client
    project = adapter._project_record(None)
    client.post("/v1/story/world-rules", json={"rule": "Magic requires training."})
    ctx, _ = adapter._resolve_context(project.id)
    raw = (ctx.governor_dir / "continuity" / "anchors.json").read_bytes()
    expected = "sha256:" + hashlib.sha256(b"marginalia.canon-fingerprint/v1\0" + raw).hexdigest()
    before = adapter._build_fiction_canon_context_message(project.id)
    assert "author_context" not in before["content"]
    assert canon_fingerprint(ctx.root) == expected
    assert client.get("/v1/story/canon-context").status_code == 200
    assert not (ctx.root / "marginalia" / "canon-context.json").exists()
    result = client.put("/v1/story/canon-context", json={"expected_version": 0})
    assert result.status_code == 200
    assert canon_fingerprint(ctx.root) == expected
    assert adapter._build_fiction_canon_context_message(project.id) == before


def test_10_inferred_temporal_relation_acquires_no_mutation_authority(product_client):
    client, adapter = product_client
    project = adapter._project_record(None).id
    item = adapter._get_canon_review_store(project).add(
        kind="world_rule",
        subject="Halo",
        statement="changed rank later",
        warrant="inferred_implication",
    )
    assert (
        client.post(f"/v1/story/capture/{item.id}/accept", json={"project_id": project}).status_code
        == 422
    )
    response = client.put(
        "/v1/story/canon-context", json={"expected_version": 0, "warrant": "inferred_implication"}
    )
    assert response.status_code == 422


def test_11_flashback_narrative_order_is_independent_of_world_order():
    value = document(
        claim(valid_from="early", narrative_at="late"),
        world=[("early", "late")],
        narrative=[("late", "early")],
    )
    assert kinds(value) == []
    assert EventOrder({"early", "late"}, value.world_before).before("early", "late")
    assert EventOrder({"early", "late"}, value.narrative_before).before("late", "early")


def test_12_partial_order_needs_no_dates_and_unknown_stays_unknown():
    a = claim(valid_from="early", valid_until="late")
    b = a.model_copy(update={"id": "b", "value": "Captain", "valid_from": "middle"})
    assert kinds(document(a, b)) == ["order_unknown"]


def test_corrected_classification_has_its_own_diagnostic():
    a = claim()
    b = a.model_copy(
        update={
            "id": "b",
            "value": "Captain",
            "relation": "classification_correction",
            "related_to": "a",
        }
    )
    assert kinds(document(a, b)) == ["classification_correction"]


def test_finite_order_model_all_three_event_graphs_and_linear_extensions():
    events = {"a", "b", "c"}
    possible = list(permutations(sorted(events), 2))
    acyclic = 0
    for bits in range(1 << len(possible)):
        edges = [edge for index, edge in enumerate(possible) if bits & (1 << index)]
        extensions = [
            ordering
            for ordering in permutations(sorted(events))
            if all(ordering.index(a) < ordering.index(b) for a, b in edges)
        ]
        if not extensions:
            with pytest.raises(ValueError, match="cycle"):
                EventOrder(events, edges)
            continue
        acyclic += 1
        order = EventOrder(events, edges)
        for a, b in possible:
            forced = all(extension.index(a) < extension.index(b) for extension in extensions)
            assert order.before(a, b) == forced, (edges, a, b)
    assert acyclic == 25


def test_cas_source_binding_and_clearing_preserve_anchors(product_client):
    client, adapter = product_client
    client.post("/v1/story/world-rules", json={"rule": "Halo is Sergeant until the promotion."})
    ctx, _ = adapter._resolve_context()
    path = ctx.governor_dir / "continuity" / "anchors.json"
    original = path.read_bytes()
    old_fingerprint = canon_fingerprint(ctx.root)
    request = {"expected_version": 0, "claims": [observed_claim(client)]}
    response = client.put("/v1/story/canon-context", json=request)
    assert response.status_code == 200, response.text
    result = response.json()
    assert len(result["document"]["claims"][0]["source_sha256"]) == 64
    assert canon_fingerprint(ctx.root) != old_fingerprint
    assert "author_context" in adapter._build_fiction_canon_context_message()["content"]
    assert any(
        "author_context" in block["content"] for block in adapter._fixed_context_messages(None)
    )
    assert client.put("/v1/story/canon-context", json=request).status_code == 409
    assert path.read_bytes() == original
    cleared = client.put("/v1/story/canon-context", json={"expected_version": 1})
    assert cleared.status_code == 200
    assert cleared.json()["document"]["version"] == 2
    assert canon_fingerprint(ctx.root) == old_fingerprint
    assert path.read_bytes() == original
    # A stale editor cannot exploit clearing as revision reset.
    assert client.put("/v1/story/canon-context", json=request).status_code == 409


def test_changed_anchor_is_stale_and_excluded_until_explicit_reentry(product_client):
    client, adapter = product_client
    client.post("/v1/story/world-rules", json={"rule": "Halo is Sergeant."})
    result = client.put(
        "/v1/story/canon-context", json={"expected_version": 0, "claims": [observed_claim(client)]}
    ).json()
    ctx, _ = adapter._resolve_context()
    from gov_webui.writer_continuity import create_registry

    registry = create_registry(ctx.governor_dir, writer_lock=adapter._get_writer_lock())
    anchor = registry.get("world-1")
    anchor.description = "Halo is Captain."
    registry.save(ctx.governor_dir / "continuity" / "anchors.json")
    view = client.get("/v1/story/canon-context").json()
    assert view["stale_claims"] == ["a"]
    assert view["diagnostics"] == []
    prompt = adapter._build_fiction_canon_context_message()["content"]
    assert '"value":"Sergeant"' not in prompt
    assert (
        client.put(
            "/v1/story/canon-context",
            json={"expected_version": 1, "claims": result["document"]["claims"]},
        ).status_code
        == 422
    )


@pytest.mark.parametrize(
    "change",
    [
        {"world_before": [["early", "late"], ["late", "early"]]},
        {"narrative_before": [["missing", "early"]]},
        {
            "claims": [claim(valid_from="late", valid_until="early").model_dump()],
            "world_before": [["early", "late"]],
        },
        {"events": [{"id": "same", "label": "one"}, {"id": "same", "label": "two"}]},
    ],
)
def test_invalid_structure_is_refused_without_writing(change, product_client):
    client, adapter = product_client
    ctx, _ = adapter._resolve_context()
    request = {
        "expected_version": 0,
        "events": [{"id": x, "label": x} for x in ("early", "late")],
        **change,
    }
    assert client.put("/v1/story/canon-context", json=request).status_code == 422
    assert not (ctx.root / "marginalia" / "canon-context.json").exists()


def test_context_binding_refuses_copied_document(product_client):
    client, adapter = product_client
    client.put("/v1/story/canon-context", json={"expected_version": 0})
    ctx, _ = adapter._resolve_context()
    path = ctx.root / "marginalia" / "canon-context.json"
    payload = json.loads(path.read_text())
    payload["context_id"] = "different-project"
    path.write_text(json.dumps(payload))
    assert client.get("/v1/story/canon-context").status_code == 409
    with pytest.raises(ValueError, match="another project"):
        canon_fingerprint(ctx.root)


def test_context_change_blocks_a_candidate_frozen_before_the_edit(tmp_path):
    from test_generation_acceptance import _candidate
    from gov_webui.canon_context import replace_context
    from gov_webui.generation_acceptance import AcceptanceStatus, accept_candidate

    context, sessions, session, generations, evidence, candidate = _candidate(tmp_path)
    replace_context(
        context,
        ContextInput(events=[Event(id="arrival", label="Arrival")]),
        0,
        writer_lock=generation_writer_lock(context),
    )
    result = accept_candidate(
        generation_store=generations,
        evidence_store=evidence,
        session_store=sessions,
        context_root=context,
        project_id="project",
        candidate_id=candidate.id,
    )
    assert result.status is AcceptanceStatus.BLOCKED
    assert result.reason == "accepted canon changed"
    assert sessions.get(session.id).messages == []


def test_concurrent_editors_cannot_both_commit_the_same_version(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from gov_webui.canon_context import VersionConflict, read_context, replace_context

    context = tmp_path / "project"

    def write(name):
        try:
            return replace_context(
                context,
                ContextInput(events=[Event(id=name, label=name)]),
                0,
                writer_lock=generation_writer_lock(context),
            ).version
        except VersionConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(write, ["a", "b"]))
    assert sorted(map(str, results)) == ["1", "conflict"]
    assert read_context(context).version == 1


def test_unknown_own_interval_cannot_establish_a_transition():
    a = claim(valid_from="early", valid_until="middle")
    b = a.model_copy(
        update={"id": "b", "value": "Captain", "valid_from": "late", "valid_until": ""}
    )
    assert kinds(document(a, b, world=[("middle", "late")])) == ["order_unknown"]


@pytest.mark.parametrize("send_observed_digest", [False, True])
def test_new_claim_rejects_a_fact_changed_since_the_editor_loaded(
    product_client, send_observed_digest
):
    client, adapter = product_client
    assert (
        client.post(
            "/v1/story/characters", json={"name": "Halo", "description": "Sergeant"}
        ).status_code
        == 200
    )
    loaded = client.get("/v1/story/canon-context").json()
    fact = next(a for a in loaded["anchors"] if a["id"] == "char-halo")
    assert "Sergeant" in fact["description"]
    assert (
        client.post(
            "/v1/story/characters", json={"name": "Halo", "description": "Captain"}
        ).status_code
        == 200
    )
    metadata = {
        "id": "rank",
        "anchor_id": "char-halo",
        "subject": "Halo",
        "predicate": "rank",
        "value": "Sergeant",
    }
    if send_observed_digest:
        metadata["source_sha256"] = fact["source_sha256"]
    response = client.put(
        "/v1/story/canon-context", json={"expected_version": 0, "claims": [metadata]}
    )
    assert response.status_code == 422
    assert client.get("/v1/story/canon-context").json()["document"]["version"] == 0
    # Explicit reload and re-entry confirms the displayed current fact.
    fresh = client.get("/v1/story/canon-context").json()
    current = next(a for a in fresh["anchors"] if a["id"] == "char-halo")
    metadata.update(value="Captain", source_sha256=current["source_sha256"])
    saved = client.put(
        "/v1/story/canon-context", json={"expected_version": 0, "claims": [metadata]}
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["stale_claims"] == []
