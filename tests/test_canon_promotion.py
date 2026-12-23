# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from gov_webui.canon_review_store import (
    CanonReviewStore,
    CanonReviewStoreError,
)
from gov_webui.writer_continuity import Anchor, AnchorType, Severity, create_registry
from gov_webui.writer_lock import WriterLock


@pytest.fixture
def promotion_case(tmp_path: Path):
    context_root = tmp_path / "context"
    writer_lock = WriterLock(context_root, create=True)
    review_path = context_root / "marginalia" / "canon-review.json"

    def fresh_review_store():
        return CanonReviewStore(
            review_path,
            project_id="project-one",
            writer_lock=writer_lock,
        )

    review_store = fresh_review_store()
    capture = review_store.add(
        kind="world_rule",
        subject="Halo",
        statement="Halo cannot serve again.",
    )
    request = SimpleNamespace(
        capture_type="world_rule",
        name="Halo",
        description="Halo cannot serve again.",
        project_id="project-one",
        closes_category="military service",
    )
    return SimpleNamespace(
        context_root=context_root,
        writer_lock=writer_lock,
        fresh_review_store=fresh_review_store,
        review_store=review_store,
        capture=capture,
        request=request,
        registry=create_registry(context_root / ".governor", writer_lock=writer_lock),
        journal_path=context_root / "marginalia" / "canon-promotions.json",
        intended_anchor_id="rule-1",
    )


def _intent(promotion_case) -> dict:
    payload = json.loads(promotion_case.journal_path.read_text(encoding="utf-8"))
    return payload["intents"][promotion_case.capture.id]


def _assert_promotion_reconciled(promotion_case) -> None:
    review_store = promotion_case.fresh_review_store()
    from gov_webui.canon_promotion import CanonPromotionStore

    CanonPromotionStore(
        promotion_case.context_root,
        review_store,
        promotion_case.writer_lock,
    ).reconcile()

    reopened_review = promotion_case.fresh_review_store()
    capture = reopened_review.get(promotion_case.capture.id)
    assert capture.status == "accepted"
    assert capture.promoted_to == promotion_case.intended_anchor_id
    assert reopened_review.explicit_closure_anchor_ids("military service") == [
        promotion_case.intended_anchor_id
    ]

    registry = create_registry(
        promotion_case.context_root / ".governor",
        writer_lock=promotion_case.writer_lock,
    )
    anchor = registry.get(promotion_case.intended_anchor_id)
    assert anchor is not None
    assert anchor.description == "Halo: Halo cannot serve again."
    assert len(registry.all()) == 1
    assert (
        not promotion_case.journal_path.exists()
        or promotion_case.capture.id
        not in json.loads(promotion_case.journal_path.read_text(encoding="utf-8"))["intents"]
    )


@pytest.mark.parametrize(
    "stage",
    ["intent-created", "anchor-written", "closure-written", "review-accepted", "intent-cleanup"],
)
def test_interrupted_promotion_reconciles_with_exact_anchor(promotion_case, monkeypatch, stage):
    from gov_webui.canon_promotion import CanonPromotionStore
    from gov_webui.writer_continuity import AnchorRegistry

    promotions = CanonPromotionStore(
        promotion_case.context_root,
        promotion_case.review_store,
        promotion_case.writer_lock,
    )
    real_replace = os.replace
    journal_replacements = 0

    def fail_journal_cleanup(source, destination):
        nonlocal journal_replacements
        if Path(destination) == promotion_case.journal_path:
            journal_replacements += 1
            if journal_replacements == 2:
                if stage == "intent-cleanup":
                    real_replace(source, destination)
                raise OSError(f"injected {stage}")
        real_replace(source, destination)

    def fail_anchor(self, path):
        raise OSError("injected intent-created")

    def fail_closure(self, anchor_id, category):
        raise OSError("injected anchor-written")

    def fail_review(self, candidate_id, **kwargs):
        raise OSError("injected closure-written")

    with monkeypatch.context() as patch:
        if stage == "intent-created":
            patch.setattr(AnchorRegistry, "save", fail_anchor)
        elif stage == "anchor-written":
            patch.setattr(CanonReviewStore, "record_explicit_closure", fail_closure)
        elif stage == "closure-written":
            patch.setattr(CanonReviewStore, "resolve", fail_review)
        else:
            patch.setattr(os, "replace", fail_journal_cleanup)

        try:
            promotions.accept(
                promotion_case.capture.id,
                promotion_case.request,
                promotion_case.registry,
            )
        except OSError:
            pass

    if stage == "intent-cleanup":
        assert (
            promotion_case.capture.id
            not in json.loads(promotion_case.journal_path.read_text(encoding="utf-8"))["intents"]
        )
    else:
        intent = _intent(promotion_case)
        assert intent["project_id"] == "project-one"
        assert intent["capture_fingerprint"] == promotion_case.capture.fingerprint()
        assert intent["anchor"]["id"] == promotion_case.intended_anchor_id
        assert intent["closes_category"] == "military service"
    assert promotion_case.journal_path.stat().st_mode & 0o777 == 0o600

    _assert_promotion_reconciled(promotion_case)


def test_conflicting_anchor_and_intent_are_both_preserved(promotion_case, monkeypatch):
    from gov_webui.canon_promotion import CanonPromotionConflictError, CanonPromotionStore
    from gov_webui.writer_continuity import AnchorRegistry

    def fail_anchor(self, path):
        raise OSError("injected intent-created")

    with monkeypatch.context() as patch:
        patch.setattr(AnchorRegistry, "save", fail_anchor)
        with pytest.raises(OSError):
            CanonPromotionStore(
                promotion_case.context_root,
                promotion_case.review_store,
                promotion_case.writer_lock,
            ).accept(
                promotion_case.capture.id,
                promotion_case.request,
                promotion_case.registry,
            )

    intended = _intent(promotion_case)["anchor"]
    registry = create_registry(
        promotion_case.context_root / ".governor",
        writer_lock=promotion_case.writer_lock,
    )
    registry.register(
        Anchor(
            id=promotion_case.intended_anchor_id,
            anchor_type=AnchorType.DEFINITION,
            description="Different durable canon.",
            severity=Severity.WARN,
        )
    )
    registry.save(promotion_case.context_root / ".governor" / "continuity" / "anchors.json")

    with pytest.raises(CanonPromotionConflictError):
        CanonPromotionStore(
            promotion_case.context_root,
            promotion_case.fresh_review_store(),
            promotion_case.writer_lock,
        ).reconcile()

    preserved = create_registry(
        promotion_case.context_root / ".governor",
        writer_lock=promotion_case.writer_lock,
    )
    assert (
        preserved.get(promotion_case.intended_anchor_id).description == "Different durable canon."
    )
    assert _intent(promotion_case)["anchor"] == intended
    assert promotion_case.fresh_review_store().get(promotion_case.capture.id).status == "pending"


def test_changed_capture_fingerprint_fails_without_overwriting_either_record(
    promotion_case, monkeypatch
):
    from gov_webui.canon_promotion import CanonPromotionConflictError, CanonPromotionStore
    from gov_webui.writer_continuity import AnchorRegistry

    def fail_anchor(self, path):
        raise OSError("injected intent-created")

    with monkeypatch.context() as patch:
        patch.setattr(AnchorRegistry, "save", fail_anchor)
        with pytest.raises(OSError):
            CanonPromotionStore(
                promotion_case.context_root,
                promotion_case.review_store,
                promotion_case.writer_lock,
            ).accept(
                promotion_case.capture.id,
                promotion_case.request,
                promotion_case.registry,
            )

    intended = _intent(promotion_case)["anchor"]
    changed_review = promotion_case.fresh_review_store()
    changed_review.update(
        promotion_case.capture.id,
        statement="A different statement must not inherit the old promotion.",
    )

    with pytest.raises(CanonPromotionConflictError):
        CanonPromotionStore(
            promotion_case.context_root,
            changed_review,
            promotion_case.writer_lock,
        ).reconcile()

    assert _intent(promotion_case)["anchor"] == intended
    changed = promotion_case.fresh_review_store().get(promotion_case.capture.id)
    assert changed.status == "pending"
    assert changed.statement == "A different statement must not inherit the old promotion."


def test_registry_replace_failure_preserves_previous_valid_json(tmp_path, monkeypatch):
    context = tmp_path / "context"
    writer_lock = WriterLock(context, create=True)
    registry = create_registry(context / ".governor", writer_lock=writer_lock)
    registry.register(
        Anchor(
            id="world-1",
            anchor_type=AnchorType.DEFINITION,
            description="Original canon.",
            severity=Severity.WARN,
        )
    )
    path = context / ".governor" / "continuity" / "anchors.json"
    registry.save(path)
    registry.register(
        Anchor(
            id="world-2",
            anchor_type=AnchorType.DEFINITION,
            description="Uncommitted canon.",
            severity=Severity.WARN,
        )
    )

    def fail_replace(source, destination):
        if Path(destination) == path:
            raise OSError("injected anchors-before-replace")
        os.replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError):
        registry.save(path)

    assert json.loads(path.read_text(encoding="utf-8"))["anchors"][0]["description"] == (
        "Original canon."
    )
    assert len(json.loads(path.read_text(encoding="utf-8"))["anchors"]) == 1


@pytest.mark.parametrize("target", ["review", "authority", "anchors"])
def test_post_replace_uncertainty_reloads_committed_canon_state(
    promotion_case, monkeypatch, target
):
    destination = {
        "review": promotion_case.context_root / "marginalia" / "canon-review.json",
        "authority": promotion_case.context_root / "marginalia" / "canon-authority.json",
        "anchors": promotion_case.context_root / ".governor" / "continuity" / "anchors.json",
    }[target]
    real_replace = os.replace

    def replace_then_fail(source, destination_path):
        if Path(destination_path) == destination:
            real_replace(source, destination_path)
            raise OSError(f"injected {target}-after-replace")
        real_replace(source, destination_path)

    monkeypatch.setattr(os, "replace", replace_then_fail)
    if target == "review":
        promotion_case.review_store.resolve(
            promotion_case.capture.id,
            status="accepted",
            promoted_to="rule-1",
        )
        assert promotion_case.fresh_review_store().get(promotion_case.capture.id).status == (
            "accepted"
        )
    elif target == "authority":
        assert promotion_case.review_store.allocate_anchor_id("rule", set()) == "rule-1"
        assert promotion_case.review_store.allocate_anchor_id("rule", set()) == "rule-2"
    else:
        promotion_case.registry.register(
            Anchor(
                id="rule-1",
                anchor_type=AnchorType.DEFINITION,
                description="Committed canon.",
                severity=Severity.WARN,
            )
        )
        promotion_case.registry.save(destination)
        reopened = create_registry(
            promotion_case.context_root / ".governor",
            writer_lock=promotion_case.writer_lock,
        )
        assert reopened.get("rule-1").description == "Committed canon."


def test_failed_review_replace_reloads_cached_state(promotion_case, monkeypatch):
    path = promotion_case.context_root / "marginalia" / "canon-review.json"

    def fail_replace(source, destination):
        if Path(destination) == path:
            raise OSError("injected review-before-replace")
        os.replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(CanonReviewStoreError):
        promotion_case.review_store.resolve(
            promotion_case.capture.id,
            status="accepted",
            promoted_to="rule-1",
        )

    assert promotion_case.review_store.get(promotion_case.capture.id).status == "pending"
    assert promotion_case.fresh_review_store().get(promotion_case.capture.id).status == "pending"


def _crash_accept_after_intent(context_root: Path) -> None:
    from gov_webui.canon_promotion import CanonPromotionStore
    from gov_webui.writer_continuity import AnchorRegistry

    writer_lock = WriterLock(context_root, create=True)
    review_store = CanonReviewStore(
        context_root / "marginalia" / "canon-review.json",
        project_id="project-one",
        writer_lock=writer_lock,
    )
    registry = create_registry(context_root / ".governor", writer_lock=writer_lock)
    request = SimpleNamespace(
        capture_type="world_rule",
        name="Halo",
        description="Halo cannot serve again.",
        project_id="project-one",
        closes_category="military service",
    )

    def crash_before_anchor(self, path):
        os._exit(0)

    AnchorRegistry.save = crash_before_anchor
    CanonPromotionStore(context_root, review_store, writer_lock).accept("cap-1", request, registry)


def _reconcile_in_process(context_root: Path, barrier, outcomes) -> None:
    from gov_webui.canon_promotion import CanonPromotionStore

    writer_lock = WriterLock(context_root, create=True)
    review_store = CanonReviewStore(
        context_root / "marginalia" / "canon-review.json",
        project_id="project-one",
        writer_lock=writer_lock,
    )
    barrier.wait(timeout=10)
    try:
        CanonPromotionStore(context_root, review_store, writer_lock).reconcile()
    except Exception as error:
        outcomes.put(("reconcile", type(error).__name__, str(error)))
    else:
        outcomes.put(("reconcile", "reconciled", ""))


def _mutate_review_in_process(context_root: Path, action: str, barrier, outcomes) -> None:
    from gov_webui.canon_promotion import CanonPromotionStore
    from gov_webui.project_state import project_state_lock

    writer_lock = WriterLock(context_root, create=True)
    review_store = CanonReviewStore(
        context_root / "marginalia" / "canon-review.json",
        project_id="project-one",
        writer_lock=writer_lock,
    )
    promotions = CanonPromotionStore(context_root, review_store, writer_lock)
    barrier.wait(timeout=10)
    try:
        with writer_lock.shared(), project_state_lock(context_root):
            promotions.ensure_no_intent("cap-1")
            review_store.reload()
            if action == "reject":
                review_store.resolve("cap-1", status="dismissed")
            else:
                review_store.update("cap-1", statement="Replacement must not win.")
    except Exception as error:
        outcomes.put((action, type(error).__name__, str(error)))
    else:
        outcomes.put((action, "mutated", ""))


@pytest.mark.parametrize("action", ["reject", "edit"])
def test_multiprocess_accept_recovery_blocks_dismissal_and_edit(promotion_case, action):
    import multiprocessing

    process_context = multiprocessing.get_context("fork")
    crashed_accept = process_context.Process(
        target=_crash_accept_after_intent,
        args=(promotion_case.context_root,),
    )
    crashed_accept.start()
    crashed_accept.join(timeout=10)
    assert not crashed_accept.is_alive()
    assert _intent(promotion_case)["anchor"]["id"] == "rule-1"

    barrier = process_context.Barrier(3)
    outcomes = process_context.Queue()
    reconciler = process_context.Process(
        target=_reconcile_in_process,
        args=(promotion_case.context_root, barrier, outcomes),
    )
    mutator = process_context.Process(
        target=_mutate_review_in_process,
        args=(promotion_case.context_root, action, barrier, outcomes),
    )
    reconciler.start()
    mutator.start()
    barrier.wait(timeout=10)
    reconciler.join(timeout=10)
    mutator.join(timeout=10)
    for process in (reconciler, mutator):
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
        assert not process.is_alive()

    results = {}
    for _ in range(2):
        operation, outcome, detail = outcomes.get(timeout=5)
        results[operation] = (outcome, detail)
    assert results["reconcile"][0] == "reconciled", results
    assert results[action] in [
        ("CanonPromotionPendingError", "capture cap-1 has an unfinished canon promotion"),
        ("ValueError", "canon review candidate already accepted"),
    ], results

    capture = promotion_case.fresh_review_store().get("cap-1")
    assert capture.status == "accepted"
    assert capture.promoted_to == "rule-1"
    assert capture.statement == "Halo cannot serve again."
    registry = create_registry(
        promotion_case.context_root / ".governor",
        writer_lock=promotion_case.writer_lock,
    )
    assert [anchor.id for anchor in registry.all()] == ["rule-1"]
    assert (
        "cap-1"
        not in json.loads(promotion_case.journal_path.read_text(encoding="utf-8"))["intents"]
    )


def test_cleanup_read_failure_does_not_reverse_accepted_review(promotion_case, monkeypatch):
    from gov_webui.canon_promotion import CanonPromotionError, CanonPromotionStore

    promotions = CanonPromotionStore(
        promotion_case.context_root,
        promotion_case.review_store,
        promotion_case.writer_lock,
    )
    real_load = promotions._load_journal
    loads = 0

    def fail_cleanup_read():
        nonlocal loads
        loads += 1
        if loads == 2:
            raise CanonPromotionError("injected cleanup read failure")
        return real_load()

    monkeypatch.setattr(promotions, "_load_journal", fail_cleanup_read)
    assert (
        promotions.accept(
            promotion_case.capture.id,
            promotion_case.request,
            promotion_case.registry,
        )
        == "rule-1"
    )
    assert promotion_case.fresh_review_store().get("cap-1").status == "accepted"
    _assert_promotion_reconciled(promotion_case)


def test_authority_pre_replace_failure_preserves_sequence_and_cached_state(
    promotion_case, monkeypatch
):
    path = promotion_case.context_root / "marginalia" / "canon-authority.json"
    assert promotion_case.review_store.allocate_anchor_id("rule", set()) == "rule-1"

    def fail_replace(source, destination):
        if Path(destination) == path:
            raise OSError("injected authority-before-replace")
        os.replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_replace)
        with pytest.raises(CanonReviewStoreError):
            promotion_case.review_store.allocate_anchor_id("rule", set())

    assert promotion_case.review_store.allocate_anchor_id("rule", set()) == "rule-2"
    assert promotion_case.fresh_review_store().allocate_anchor_id("rule", set()) == "rule-3"
