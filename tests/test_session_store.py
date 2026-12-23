# SPDX-License-Identifier: Apache-2.0
"""Conversation model-selection and provenance persistence tests."""

from __future__ import annotations

from writer_fixtures import generation_writer_lock

from gov_webui.writer_lock import WriterLock

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from gov_webui.library_store import LibraryStore, LibraryStoreError
from gov_webui.session_store import (
    CandidateWriteResult,
    SessionMessage,
    SessionStore,
    SessionWriteResult,
)


def test_exact_provider_model_provenance_round_trips(tmp_path: Path) -> None:
    store = SessionStore(
        tmp_path / "sessions",
        writer_lock=generation_writer_lock(tmp_path / "sessions", create=True),
    )
    session = store.create("context", model="selection-a")
    generated = SessionMessage.create(
        "assistant",
        "First result",
        model="selection-a",
        provider_id="provider-a",
        model_id="upstream-a",
    )
    assert store.append_message(session.id, generated)

    loaded = store.get(session.id)
    assert loaded is not None
    assert loaded.messages[0].to_dict() == generated.to_dict()
    assert loaded.messages[0].provider_id == "provider-a"
    assert loaded.messages[0].model_id == "upstream-a"


def test_message_accounting_round_trips_without_affecting_legacy_records(tmp_path: Path) -> None:
    store = SessionStore(
        tmp_path / "sessions",
        writer_lock=generation_writer_lock(tmp_path / "sessions", create=True),
    )
    session = store.create("context", model="selection-a")
    generated = SessionMessage.create(
        "assistant",
        "Measured result",
        accounting={
            "reported_total_tokens": 123,
            "cost_status": "unavailable",
            "cost_usd": None,
        },
    )
    assert store.append_message(session.id, generated)
    assert store.get(session.id).messages[0].accounting == generated.accounting


def test_previous_image_rewrite_reconstructs_only_proven_accounting() -> None:
    message = SessionMessage.from_dict(
        {
            "id": "candidate-message",
            "role": "assistant",
            "content": "Retained response",
            "timestamp": "2026-09-07T00:00:00+00:00",
            "model": "writer-selection",
            "provider_id": "provider-a",
            "model_id": "upstream-a",
            "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
            "generation_candidate_id": "sha256:" + "a" * 64,
        }
    )

    assert message.accounting == {
        "provider_id": "provider-a",
        "model_id": "upstream-a",
        "configured_provider_id": "provider-a",
        "configured_model_id": "upstream-a",
        "observed_provider_id": None,
        "observed_model_id": None,
        "observed_identity_status": "unavailable",
        "estimated_prompt_tokens": None,
        "reported_prompt_tokens": 7,
        "reported_completion_tokens": 3,
        "reported_total_tokens": 10,
        "reported_source": "normalized",
        "cost_status": "unavailable",
        "cost_usd": None,
        "cost_note": "The provider did not report cost and no price estimate is configured.",
        "latency_ms": None,
    }


def test_model_switch_changes_future_selection_not_history(tmp_path: Path) -> None:
    store = SessionStore(
        tmp_path / "sessions",
        writer_lock=generation_writer_lock(tmp_path / "sessions", create=True),
    )
    session = store.create("context", model="selection-a")
    assert store.append_message(
        session.id,
        SessionMessage.create(
            "assistant",
            "Before switch",
            model="selection-a",
            provider_id="provider-a",
            model_id="upstream-a",
        ),
    )

    assert store.update_model(session.id, "selection-b")
    assert store.append_message(
        session.id,
        SessionMessage.create(
            "assistant",
            "After switch",
            model="selection-b",
            provider_id="provider-b",
            model_id="upstream-b",
        ),
    )

    loaded = store.get(session.id)
    assert loaded is not None
    assert loaded.model == "selection-b"
    assert [(message.provider_id, message.model_id) for message in loaded.messages] == [
        ("provider-a", "upstream-a"),
        ("provider-b", "upstream-b"),
    ]


def test_legacy_message_without_provenance_remains_honestly_unrecorded(
    tmp_path: Path,
) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    path = sessions / "legacy.json"
    path.write_text(
        json.dumps(
            {
                "id": "legacy",
                "context_id": "context",
                "title": "Legacy",
                "created_at": "2026-01-01T00:00:00+00:00",
                "updated_at": "2026-01-01T00:00:00+00:00",
                "model": "historical-alias",
                "message_count": 1,
                "messages": [
                    {
                        "id": "old-message",
                        "role": "assistant",
                        "content": "Old result",
                        "timestamp": "2026-01-01T00:00:00+00:00",
                        "model": "historical-alias",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    loaded = SessionStore(sessions, writer_lock=generation_writer_lock(sessions, create=True)).get(
        "legacy"
    )
    assert loaded is not None
    assert loaded.messages[0].model == "historical-alias"
    assert loaded.messages[0].provider_id is None
    assert loaded.messages[0].model_id is None

    # A normal rewrite does not invent provenance from current configuration.
    assert SessionStore(
        sessions, writer_lock=generation_writer_lock(sessions, create=True)
    ).update_title("legacy", "Still readable")
    rewritten = json.loads(path.read_text(encoding="utf-8"))
    assert "provider_id" not in rewritten["messages"][0]
    assert "model_id" not in rewritten["messages"][0]
    assert rewritten["revision"] == 1


def test_revision_cas_rejects_a_second_writer_from_the_same_snapshot(
    tmp_path: Path,
) -> None:
    sessions = tmp_path / "sessions"
    first_store = SessionStore(sessions, writer_lock=generation_writer_lock(sessions, create=True))
    second_store = SessionStore(sessions, writer_lock=generation_writer_lock(sessions, create=True))
    session = first_store.create("context", model="selection-a")
    expected_revision = session.revision

    first = [SessionMessage.create("user", "First prompt")]
    second = [SessionMessage.create("user", "Stale prompt")]
    assert (
        first_store.append_messages_if_revision(session.id, expected_revision, first)
        is SessionWriteResult.COMMITTED
    )
    assert (
        second_store.append_messages_if_revision(session.id, expected_revision, second)
        is SessionWriteResult.CONFLICT
    )

    durable = first_store.get(session.id)
    assert durable is not None
    assert durable.revision == expected_revision + 1
    assert [message.content for message in durable.messages] == ["First prompt"]


def test_direct_append_invalidates_an_in_flight_generation_revision(tmp_path: Path) -> None:
    store = SessionStore(
        tmp_path / "sessions",
        writer_lock=generation_writer_lock(tmp_path / "sessions", create=True),
    )
    session = store.create("context", model="selection-a")
    expected_revision = session.revision

    assert store.append_message(session.id, SessionMessage.create("user", "Imported turn"))
    assert (
        store.append_messages_if_revision(
            session.id,
            expected_revision,
            [SessionMessage.create("assistant", "Stale generated passage")],
        )
        is SessionWriteResult.CONFLICT
    )
    durable = store.get(session.id)
    assert durable is not None
    assert [message.content for message in durable.messages] == ["Imported turn"]


def test_candidate_identity_is_idempotent_before_revision_check(tmp_path: Path) -> None:
    store = SessionStore(
        tmp_path / "sessions",
        writer_lock=generation_writer_lock(tmp_path / "sessions", create=True),
    )
    session = store.create("context")
    message = SessionMessage.create("assistant", "Candidate", generation_candidate_id="candidate-1")
    first = store.append_candidate_if_revision(
        session.id, session.revision, "candidate-1", [message]
    )
    assert first == (CandidateWriteResult.COMMITTED, message.id)

    second = store.append_candidate_if_revision(
        session.id,
        session.revision,
        "candidate-1",
        [SessionMessage.create("assistant", "Replacement", generation_candidate_id="candidate-1")],
    )

    assert second == (CandidateWriteResult.ALREADY_COMMITTED, message.id)
    assert len(store.get(session.id).messages) == 1


def test_move_removes_the_old_commit_target_and_preserves_the_new_state(tmp_path: Path) -> None:
    source = SessionStore(
        tmp_path / "source", writer_lock=generation_writer_lock(tmp_path / "source", create=True)
    )
    target = SessionStore(
        tmp_path / "target", writer_lock=generation_writer_lock(tmp_path / "target", create=True)
    )
    session = source.create("old-context", model="selection-a")
    expected_revision = session.revision
    metadata_committed = False

    def commit_metadata() -> None:
        nonlocal metadata_committed
        metadata_committed = True

    moved = source.move_to(session.id, target, "new-context", commit_metadata)

    assert moved is not None
    assert metadata_committed
    assert source.get(session.id) is None
    assert target.get(session.id) == moved
    assert moved.context_id == "new-context"
    assert moved.revision == expected_revision + 1
    assert (
        source.append_messages_if_revision(
            session.id,
            expected_revision,
            [SessionMessage.create("assistant", "Stale generated passage")],
        )
        is SessionWriteResult.NOT_FOUND
    )


@pytest.fixture
def deletion_case(tmp_path: Path):
    context_root = tmp_path / "context"
    writer_lock = WriterLock(context_root, create=True)

    def fresh_session_store():
        return SessionStore(context_root / "sessions", writer_lock=writer_lock)

    def fresh_library_store():
        return LibraryStore(
            context_root / "marginalia" / "library.json",
            default_context_id="context",
            writer_lock=writer_lock,
        )

    session_store = fresh_session_store()
    library_store = fresh_library_store()
    session = session_store.create("context", title="Keep until lifecycle commits")
    library_store.add_conversation(session.id, "default")
    return SimpleNamespace(
        context_root=context_root,
        writer_lock=writer_lock,
        fresh_session_store=fresh_session_store,
        fresh_library_store=fresh_library_store,
        session_store=session_store,
        library_store=library_store,
        session=session,
        live_path=context_root / "sessions" / f"{session.id}.json",
        tombstone_path=context_root / "sessions" / ".deleted" / f"{session.id}.json",
    )


@pytest.mark.parametrize(
    "failure_stage",
    ["before_move", "after_move", "before_lifecycle", "after_lifecycle", "cleanup"],
)
def test_delete_with_lifecycle_recovers_fresh_state(deletion_case, monkeypatch, failure_stage):
    real_replace = os.replace
    real_unlink = Path.unlink

    def fail_move(source, destination):
        if (
            Path(source) == deletion_case.live_path
            and Path(destination) == deletion_case.tombstone_path
        ):
            if failure_stage == "after_move":
                real_replace(source, destination)
            raise OSError(f"injected {failure_stage}")
        real_replace(source, destination)

    def fail_cleanup(path, *args, **kwargs):
        if path == deletion_case.tombstone_path:
            raise OSError("injected cleanup")
        return real_unlink(path, *args, **kwargs)

    def remove_lifecycle():
        if failure_stage == "before_lifecycle":
            raise OSError("injected before_lifecycle")
        deletion_case.library_store.remove_conversation(deletion_case.session.id)
        if failure_stage == "after_lifecycle":
            raise OSError("injected after_lifecycle")

    with monkeypatch.context() as patch:
        if failure_stage in {"before_move", "after_move"}:
            patch.setattr(os, "replace", fail_move)
        elif failure_stage == "cleanup":
            patch.setattr(Path, "unlink", fail_cleanup)

        if failure_stage in {"before_move", "after_move", "before_lifecycle"}:
            with pytest.raises(OSError):
                deletion_case.session_store.delete_with_lifecycle(
                    deletion_case.session.id,
                    remove_lifecycle,
                    has_lifecycle=deletion_case.library_store.has_conversation,
                )
        else:
            assert deletion_case.session_store.delete_with_lifecycle(
                deletion_case.session.id,
                remove_lifecycle,
                has_lifecycle=deletion_case.library_store.has_conversation,
            )

    expected = {
        "before_move": (True, True, False),
        "after_move": (True, True, False),
        "before_lifecycle": (True, True, False),
        "after_lifecycle": (False, False, True),
        "cleanup": (False, False, True),
    }[failure_stage]
    session_present, lifecycle_present, tombstone_present = expected
    reopened_session = deletion_case.fresh_session_store().get(deletion_case.session.id)
    lifecycle = deletion_case.fresh_library_store().snapshot().conversations
    assert (reopened_session is not None) is session_present
    assert (deletion_case.session.id in lifecycle) is lifecycle_present
    assert deletion_case.tombstone_path.exists() is tombstone_present


@pytest.mark.parametrize("lifecycle_present", [True, False])
def test_restart_reconciliation_restores_only_uncommitted_deletion(
    deletion_case, lifecycle_present
):
    deletion_case.tombstone_path.parent.mkdir(parents=True)
    os.replace(deletion_case.live_path, deletion_case.tombstone_path)
    if not lifecycle_present:
        deletion_case.library_store.remove_conversation(deletion_case.session.id)

    session_store = deletion_case.fresh_session_store()
    library_store = deletion_case.fresh_library_store()
    session_store.reconcile_deletions(library_store.has_conversation)
    session_store.reconcile_deletions(library_store.has_conversation)

    session = session_store.get(deletion_case.session.id)
    assert (session is not None) is lifecycle_present
    assert (deletion_case.session.id in library_store.snapshot().conversations) is lifecycle_present
    assert not deletion_case.tombstone_path.exists()


def test_restore_failure_keeps_tombstone_and_fails_readiness(deletion_case, monkeypatch):
    deletion_case.tombstone_path.parent.mkdir(parents=True)
    os.replace(deletion_case.live_path, deletion_case.tombstone_path)
    real_replace = os.replace

    def fail_restore(source, destination):
        if Path(source) == deletion_case.tombstone_path:
            raise OSError("injected restore failure")
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_restore)
    with pytest.raises(OSError):
        deletion_case.fresh_session_store().reconcile_deletions(
            deletion_case.library_store.has_conversation
        )

    assert deletion_case.fresh_session_store().get(deletion_case.session.id) is None
    assert deletion_case.tombstone_path.exists()
    assert deletion_case.session.id in deletion_case.fresh_library_store().snapshot().conversations


def test_unreadable_lifecycle_keeps_tombstone_and_fails_readiness(deletion_case):
    deletion_case.tombstone_path.parent.mkdir(parents=True)
    os.replace(deletion_case.live_path, deletion_case.tombstone_path)
    deletion_case.library_store.path.write_text("not valid lifecycle JSON", encoding="utf-8")

    with pytest.raises(LibraryStoreError):
        deletion_case.fresh_session_store().reconcile_deletions(
            deletion_case.library_store.has_conversation
        )

    assert deletion_case.fresh_session_store().get(deletion_case.session.id) is None
    assert deletion_case.tombstone_path.exists()


def test_unreadable_tombstone_is_never_cleaned_as_committed(deletion_case):
    from gov_webui.session_store import SessionDeletionError

    deletion_case.tombstone_path.parent.mkdir(parents=True)
    os.replace(deletion_case.live_path, deletion_case.tombstone_path)
    deletion_case.tombstone_path.write_text("not a valid session", encoding="utf-8")
    deletion_case.library_store.remove_conversation(deletion_case.session.id)

    with pytest.raises(SessionDeletionError):
        deletion_case.session_store.delete_with_lifecycle(
            deletion_case.session.id,
            lambda: None,
            has_lifecycle=deletion_case.library_store.has_conversation,
        )

    assert deletion_case.tombstone_path.exists()


def test_append_reconciles_post_replacement_failure(tmp_path, monkeypatch):
    from gov_webui.session_store import SessionMessage

    sessions_dir = tmp_path / "sessions"
    store = SessionStore(
        sessions_dir, writer_lock=generation_writer_lock(sessions_dir, create=True)
    )
    session = store.create("context-a", title="Before failure")
    real_replace = os.replace

    def fail_after_replace(source, destination):
        real_replace(source, destination)
        if Path(destination).name == f"{session.id}.json":
            raise OSError("injected post-replacement failure")

    monkeypatch.setattr(os, "replace", fail_after_replace)
    store.append_message(session.id, SessionMessage.create("user", "Must not duplicate"))

    reopened = SessionStore(sessions_dir)
    persisted = reopened.get(session.id)
    assert [message.content for message in persisted.messages] == ["Must not duplicate"]
    assert persisted.revision == 1
