from writer_fixtures import generation_writer_lock
from gov_webui.writer_lock import WriterLock
# SPDX-License-Identifier: Apache-2.0

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from gov_webui.canon_review_store import (
    CanonReviewNotFoundError,
    CanonReviewStore,
    CanonReviewStoreError,
)


def test_candidates_survive_restart_with_source_metadata(tmp_path: Path) -> None:
    path = tmp_path / "canon-review.json"
    store = CanonReviewStore(
        path, project_id="novel", writer_lock=generation_writer_lock(path, create=True)
    )
    item = store.add(
        kind="character",
        confidence=0.91,
        subject="Elena",
        statement="Elena refuses to carry a gun.",
        conversation_id="conversation-1",
        message_id="message-2",
        spans=[[0, 34]],
        draft={"name": "Elena"},
    )

    restored = CanonReviewStore(
        path, project_id="novel", writer_lock=generation_writer_lock(path, create=True)
    )
    loaded = restored.get(item.id)
    assert loaded == item
    assert loaded.status == "pending"
    assert loaded.conversation_id == "conversation-1"
    assert loaded.message_id == "message-2"


def test_resolutions_are_durable_and_not_repeatable(tmp_path: Path) -> None:
    path = tmp_path / "canon-review.json"
    store = CanonReviewStore(
        path, project_id="novel", writer_lock=generation_writer_lock(path, create=True)
    )
    accepted = store.add(kind="world_rule", statement="Magic leaves ash.")
    dismissed = store.add(kind="note", statement="Maybe the moon is green.")

    store.resolve(accepted.id, status="accepted", promoted_to="world-1")
    store.resolve(dismissed.id, status="dismissed")

    restored = CanonReviewStore(
        path, project_id="novel", writer_lock=generation_writer_lock(path, create=True)
    )
    assert restored.list(status="pending") == []
    assert restored.get(accepted.id).promoted_to == "world-1"
    assert restored.get(dismissed.id).status == "dismissed"
    with pytest.raises(ValueError, match="already accepted"):
        restored.resolve(accepted.id, status="dismissed")


def test_sequence_and_project_scope_are_stable(tmp_path: Path) -> None:
    path = tmp_path / "canon-review.json"
    first = CanonReviewStore(
        path, project_id="novel", writer_lock=generation_writer_lock(path, create=True)
    )
    assert first.add(kind="note", statement="One").id == "cap-1"
    second = CanonReviewStore(
        path, project_id="novel", writer_lock=generation_writer_lock(path, create=True)
    )
    assert second.add(kind="note", statement="Two").id == "cap-2"
    assert all(item.project_id == "novel" for item in second.list(status="all"))


def test_missing_candidate_is_explicit(tmp_path: Path) -> None:
    store = CanonReviewStore(
        tmp_path / "canon-review.json",
        project_id="novel",
        writer_lock=generation_writer_lock(tmp_path / "canon-review.json", create=True),
    )
    with pytest.raises(CanonReviewNotFoundError):
        store.get("cap-404")


def test_pending_candidate_can_be_edited_but_resolved_candidate_cannot(tmp_path: Path) -> None:
    store = CanonReviewStore(
        tmp_path / "canon-review.json",
        project_id="novel",
        writer_lock=generation_writer_lock(tmp_path / "canon-review.json", create=True),
    )
    candidate = store.add(kind="character", subject="Elna", statement="Elna is a pilot.")
    updated = store.update(
        candidate.id,
        subject="Elena",
        statement="Elena is a lighthouse keeper.",
    )
    assert updated.subject == "Elena"
    assert updated.statement == "Elena is a lighthouse keeper."
    store.resolve(candidate.id, status="dismissed")
    with pytest.raises(ValueError, match="already dismissed"):
        store.update(candidate.id, statement="Too late")


@pytest.fixture
def review_case(tmp_path: Path):
    path = tmp_path / "canon-review.json"
    writer_lock = WriterLock(tmp_path, create=True)

    def fresh_store():
        return CanonReviewStore(path, project_id="novel", writer_lock=writer_lock)

    store = fresh_store()
    candidate = store.add(kind="character", subject="Wren", statement="Wren is a pilot.")
    return SimpleNamespace(path=path, store=store, fresh_store=fresh_store, candidate=candidate)


def _review_items(store):
    return [item.model_dump(mode="json") for item in store.list(status="all")]


@pytest.mark.parametrize("operation", ["add", "update", "resolve"])
@pytest.mark.parametrize("failure", ["before_replace", "after_replace"])
def test_failed_review_save_reconciles_cached_and_fresh_state(
    review_case, monkeypatch, operation, failure
):
    store = review_case.store
    baseline = _review_items(store)
    real_replace = os.replace

    def fail_replace(source, destination):
        if Path(destination) == review_case.path:
            if failure == "after_replace":
                real_replace(source, destination)
            raise OSError(f"injected {failure}")
        real_replace(source, destination)

    def mutate():
        if operation == "add":
            return store.add(kind="world_rule", statement="Magic leaves ash.")
        if operation == "update":
            return store.update(review_case.candidate.id, statement="Wren is a medic.")
        return store.resolve(
            review_case.candidate.id,
            status="accepted",
            promoted_to="char-wren",
        )

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_replace)
        if failure == "before_replace":
            with pytest.raises(CanonReviewStoreError):
                mutate()
        else:
            mutate()

    original = _review_items(store)
    fresh = _review_items(review_case.fresh_store())
    assert original == fresh

    if failure == "after_replace":
        if operation == "add":
            assert len(original) == len(baseline) + 1
        elif operation == "update":
            assert original[0]["statement"] == "Wren is a medic."
        else:
            assert original[0]["status"] == "accepted"
            assert original[0]["promoted_to"] == "char-wren"
        return

    assert original == baseline
    follow_up = store.add(kind="note", statement="Follow-up")
    assert follow_up.id == "cap-2"
    persisted = _review_items(review_case.fresh_store())
    assert len(persisted) == len(baseline) + 1
    persisted_candidate = next(item for item in persisted if item["id"] == review_case.candidate.id)
    if operation == "add":
        assert "Magic leaves ash." not in {item["statement"] for item in persisted}
    elif operation == "update":
        assert persisted_candidate["statement"] == "Wren is a pilot."
    else:
        assert persisted_candidate["status"] == "pending"
