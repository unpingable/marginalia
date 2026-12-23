# SPDX-License-Identifier: Apache-2.0
"""Tests for the versioned artifact store."""

from writer_fixtures import generation_writer_lock

from pathlib import Path
from gov_webui.writer_lock import WriterLock

import hashlib
import json
import os
import threading

import pytest

from gov_webui.artifact_store import (
    ArtifactContentMissingError,
    ArtifactNotFoundError,
    ArtifactStore,
    ArtifactValidationError,
    ArtifactVersionNotFoundError,
    StaleArtifactVersionError,
    StaleWorkingCopyRevisionError,
)


@pytest.fixture
def store_factory(tmp_path):
    writer_lock = WriterLock(tmp_path, create=True)

    def factory():
        return ArtifactStore(tmp_path, writer_lock=writer_lock)

    return factory


@pytest.fixture
def store(store_factory):
    """Create an ArtifactStore rooted in a temp directory."""
    return store_factory()


# ------------------------------------------------------------------
# 1. create writes metadata and v1 content
# ------------------------------------------------------------------


def test_create_artifact_writes_metadata_and_v1_content(store):
    meta, content, idx_ver = store.create(
        title="Hello", content="world", kind="text", language="", source="manual"
    )
    assert meta.id
    assert meta.title == "Hello"
    assert meta.kind == "text"
    assert meta.current_version == 1
    assert len(meta.versions) == 1
    assert meta.versions[0].version == 1
    assert meta.versions[0].source == "manual"
    assert content == "world"
    assert idx_ver >= 2  # bootstrap=1, after create >=2


# ------------------------------------------------------------------
# 2. update creates new version; old version remains readable
# ------------------------------------------------------------------


def test_update_creates_new_version_and_old_version_remains_readable(store):
    meta, _, _ = store.create(title="Draft", content="v1 content", kind="markdown", language="")
    aid = meta.id

    meta2, content2, _ = store.update(
        aid, content="v2 content", expected_current_version=1, expected_working_copy_revision=0
    )
    assert meta2.current_version == 2
    assert content2 == "v2 content"
    assert len(meta2.versions) == 2

    # Old version still readable
    old = store.get_version(aid, 1)
    assert old == "v1 content"


# ------------------------------------------------------------------
# 3. stale version raises structured error
# ------------------------------------------------------------------


def test_stale_version_raises_structured_error(store):
    meta, _, _ = store.create(title="Doc", content="a", kind="text", language="")
    aid = meta.id

    # Update to v2
    store.update(aid, content="b", expected_current_version=1, expected_working_copy_revision=0)

    # Now try with stale version 1
    with pytest.raises(StaleArtifactVersionError) as exc_info:
        store.update(aid, content="c", expected_current_version=1, expected_working_copy_revision=1)

    err = exc_info.value
    assert err.artifact_id == aid
    assert err.expected_current_version == 1
    assert err.current_version == 2
    assert err.index_version >= 3


# ------------------------------------------------------------------
# 4. list_all returns metadata only, sorted by updated_at desc
# ------------------------------------------------------------------


def test_list_all_returns_metadata_only_sorted_by_updated_desc(store):
    store.create(title="First", content="a", kind="text", language="")
    store.create(title="Second", content="b", kind="text", language="")
    store.create(title="Third", content="c", kind="text", language="")

    summaries, idx_ver = store.list_all()
    assert len(summaries) == 3
    # Most recently created should be first
    assert summaries[0].title == "Third"
    assert summaries[-1].title == "First"
    # Summaries should not have versions list (it's ArtifactSummary, not ArtifactMeta)
    assert not hasattr(summaries[0], "versions")


# ------------------------------------------------------------------
# 5. delete removes from index
# ------------------------------------------------------------------


def test_delete_removes_from_index(store):
    meta, _, _ = store.create(title="Gone", content="bye", kind="text", language="")
    aid = meta.id

    deleted, idx_ver = store.delete(aid)
    assert deleted is True

    with pytest.raises(ArtifactNotFoundError):
        store.get(aid)

    summaries, _ = store.list_all()
    assert len(summaries) == 0


# ------------------------------------------------------------------
# 6. get specific version returns correct content
# ------------------------------------------------------------------


def test_get_specific_version_returns_correct_content(store):
    meta, _, _ = store.create(title="Doc", content="v1", kind="text", language="")
    aid = meta.id
    store.update(aid, content="v2", expected_current_version=1, expected_working_copy_revision=0)
    store.update(aid, content="v3", expected_current_version=2, expected_working_copy_revision=1)

    assert store.get_version(aid, 1) == "v1"
    assert store.get_version(aid, 2) == "v2"
    assert store.get_version(aid, 3) == "v3"


# ------------------------------------------------------------------
# 7. persist and reload roundtrip
# ------------------------------------------------------------------


def test_persist_and_reload_roundtrip(tmp_path):
    store1 = ArtifactStore(tmp_path, writer_lock=generation_writer_lock(tmp_path, create=True))
    meta, _, _ = store1.create(title="Persist", content="data", kind="markdown", language="md")
    aid = meta.id

    # Create a new store from the same directory
    store2 = ArtifactStore(tmp_path, writer_lock=generation_writer_lock(tmp_path, create=True))
    meta2, content2, _ = store2.get(aid)
    assert meta2.title == "Persist"
    assert meta2.kind == "markdown"
    assert content2 == "data"


# ------------------------------------------------------------------
# 8. create with invalid kind raises validation error
# ------------------------------------------------------------------


def test_create_invalid_kind_raises_validation_error(store):
    with pytest.raises(ArtifactValidationError, match="Invalid kind"):
        store.create(title="Bad", content="x", kind="spreadsheet", language="")


# ------------------------------------------------------------------
# 9. create with oversized content raises validation error
# ------------------------------------------------------------------


def test_create_oversized_content_raises_validation_error(tmp_path):
    store = ArtifactStore(
        tmp_path, max_content_bytes=100, writer_lock=generation_writer_lock(tmp_path, create=True)
    )
    with pytest.raises(ArtifactValidationError, match="Content size"):
        store.create(title="Big", content="x" * 200, kind="text", language="")


# ------------------------------------------------------------------
# 10. get missing artifact raises artifact not found
# ------------------------------------------------------------------


def test_get_missing_artifact_raises_artifact_not_found(store):
    with pytest.raises(ArtifactNotFoundError) as exc_info:
        store.get("nonexistent123")
    assert exc_info.value.artifact_id == "nonexistent123"


# ------------------------------------------------------------------
# 11. missing content file raises content missing
# ------------------------------------------------------------------


def test_missing_content_file_raises_content_missing(store):
    meta, _, _ = store.create(title="Orphan", content="here", kind="text", language="")
    aid = meta.id

    # Delete the content file behind the store's back
    content_path = store._content_path(aid, 1)
    os.unlink(content_path)

    with pytest.raises(ArtifactContentMissingError) as exc_info:
        store.get(aid)
    err = exc_info.value
    assert err.artifact_id == aid
    assert err.version == 1


# ------------------------------------------------------------------
# 12. thread safety: concurrent creates do not corrupt index
# ------------------------------------------------------------------


def test_thread_safety_concurrent_creates_do_not_corrupt_index(tmp_path):
    store = ArtifactStore(tmp_path, writer_lock=generation_writer_lock(tmp_path, create=True))
    errors = []
    count = 20

    def create_one(i):
        try:
            store.create(title=f"Thread-{i}", content=f"content-{i}", kind="text", language="")
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=create_one, args=(i,)) for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == [], f"Errors during concurrent creates: {errors}"

    summaries, _ = store.list_all()
    assert len(summaries) == count


# ------------------------------------------------------------------
# 13. promote source provenance
# ------------------------------------------------------------------


def test_promote_source_provenance(store):
    meta, _, _ = store.create(
        title="From Chat",
        content="promoted text",
        kind="markdown",
        artifact_type="scene",
        project_id="project-1",
        language="",
        source="promote",
        message_id="msg-abc-123",
        conversation_id="conversation-1",
        source_message_ids=["msg-abc-123"],
    )

    assert meta.versions[0].source == "promote"
    assert meta.versions[0].message_id == "msg-abc-123"
    assert meta.artifact_type == "scene"
    assert meta.project_id == "project-1"
    assert meta.provenance.conversation_id == "conversation-1"
    assert meta.provenance.message_ids == ["msg-abc-123"]
    assert meta.provenance.captured_at

    # Reload and verify persistence
    meta2, _, _ = store.get(meta.id)
    assert meta2.versions[0].source == "promote"
    assert meta2.versions[0].message_id == "msg-abc-123"
    assert meta2.provenance.conversation_id == "conversation-1"


# ------------------------------------------------------------------
# 14. source_turn_seq round-trip
# ------------------------------------------------------------------


def test_source_turn_seq_round_trip(store):
    """Create with source_turn_seq → read back → field present. Without → None."""
    meta, _, _ = store.create(
        title="With Turn",
        content="turn content",
        kind="text",
        language="",
        source="promote",
        source_turn_seq=5,
    )
    assert meta.versions[0].source_turn_seq == 5

    # Reload from disk
    meta2, _, _ = store.get(meta.id)
    assert meta2.versions[0].source_turn_seq == 5

    # Update with source_turn_seq
    meta3, _, _ = store.update(
        meta.id, content="v2", source_turn_seq=10, expected_working_copy_revision=0
    )
    assert meta3.versions[1].source_turn_seq == 10

    # Create without source_turn_seq → None
    meta4, _, _ = store.create(title="No Turn", content="x", kind="text", language="")
    assert meta4.versions[0].source_turn_seq is None


# ------------------------------------------------------------------
# 15. source_turn_seq missing on old versions (backward compat)
# ------------------------------------------------------------------


def test_source_turn_seq_missing_on_old_versions(tmp_path):
    """Index entries written without source_turn_seq field load as None."""
    import json

    store = ArtifactStore(tmp_path, writer_lock=generation_writer_lock(tmp_path, create=True))
    index_path = tmp_path / ".governor" / "artifacts" / "index.json"

    # Write an index entry manually without source_turn_seq
    index_data = {
        "version": 2,
        "updated_at": "2025-01-01T00:00:00+00:00",
        "artifacts": {
            "old123456ab": {
                "id": "old123456ab",
                "title": "Legacy",
                "kind": "text",
                "language": "",
                "current_version": 1,
                "versions": [
                    {
                        "version": 1,
                        "created_at": "2025-01-01T00:00:00+00:00",
                        "content_hash": "abcdef0123456789",
                        "source": "manual",
                        "message_id": None,
                        # No source_turn_seq field at all
                    }
                ],
                "created_at": "2025-01-01T00:00:00+00:00",
                "updated_at": "2025-01-01T00:00:00+00:00",
            }
        },
    }
    index_path.write_text(json.dumps(index_data))

    # Write content file
    content_dir = tmp_path / ".governor" / "artifacts" / "content" / "old123456ab"
    content_dir.mkdir(parents=True, exist_ok=True)
    (content_dir / "v1.txt").write_text("legacy content")

    # Reload store and read — should not crash, field defaults to None
    store2 = ArtifactStore(tmp_path, writer_lock=generation_writer_lock(tmp_path, create=True))
    meta, content, _ = store2.get("old123456ab")
    assert meta.versions[0].source_turn_seq is None
    assert meta.artifact_type == "draft"
    assert meta.project_id == ""
    assert meta.provenance.conversation_id is None
    assert meta.provenance.message_ids == []
    assert meta.status == "idea"
    assert meta.tags == []
    assert meta.trashed_at is None
    assert meta.working_copy_updated_at is None
    assert content == "legacy content"


def test_working_copy_autosaves_without_revision_and_clears_on_commit(store):
    meta, _, _ = store.create(title="Draft", content="Committed", kind="markdown")
    saved, _ = store.save_working_copy(
        meta.id,
        content="Uncommitted typing",
        base_version=1,
        expected_working_copy_revision=0,
    )
    assert saved.current_version == 1
    assert saved.working_copy_updated_at
    assert store.get_working_copy(meta.id) == ("Uncommitted typing", 1)
    assert store.get(meta.id)[1] == "Committed"

    committed, content, _ = store.update(
        meta.id,
        content="Uncommitted typing",
        expected_current_version=1,
        expected_working_copy_revision=1,
        source="edit",
    )
    assert committed.current_version == 2
    assert content == "Uncommitted typing"
    assert store.get_working_copy(meta.id) == (None, None)


def test_working_copy_rejects_stale_base_and_can_be_discarded(store):
    meta, _, _ = store.create(title="Draft", content="One")
    store.save_working_copy(
        meta.id, content="Typing", base_version=1, expected_working_copy_revision=0
    )
    discarded, _ = store.discard_working_copy(meta.id, expected_working_copy_revision=1)
    assert discarded.current_version == 1
    assert store.get_working_copy(meta.id) == (None, None)
    store.update(
        meta.id, content="Two", expected_current_version=1, expected_working_copy_revision=2
    )
    with pytest.raises(StaleArtifactVersionError):
        store.save_working_copy(
            meta.id, content="Stale", base_version=1, expected_working_copy_revision=2
        )


def test_working_copy_cas_preserves_winner_and_requires_fresh_retry(store):
    meta, _, _ = store.create(title="Draft", content="One")
    store.save_working_copy(
        meta.id, content="first writer", base_version=1, expected_working_copy_revision=0
    )
    with pytest.raises(StaleWorkingCopyRevisionError) as conflict:
        store.save_working_copy(
            meta.id, content="second writer", base_version=1, expected_working_copy_revision=0
        )
    assert store.get_working_copy(meta.id) == ("first writer", 1)
    assert conflict.value.current_working_copy_revision == 1
    saved, _ = store.save_working_copy(
        meta.id, content="second writer", base_version=1, expected_working_copy_revision=1
    )
    assert saved.working_copy_revision == 2
    assert store.get_working_copy(meta.id) == ("second writer", 1)


def test_legacy_index_rewrite_preserves_cas_and_generated_revision_custody(tmp_path):
    """A rollback rewrite must not cause CAS ABA or lose generated-source custody."""
    governor_dir = tmp_path / "governor"
    store = ArtifactStore(
        governor_dir, writer_lock=generation_writer_lock(governor_dir, create=True)
    )
    meta, _, _ = store.create(title="Scene", content="v1", kind="markdown")
    revised, _, _ = store.apply_generated_revision(
        meta.id,
        content="v2 generated proposal",
        base_version=1,
        expected_current_version=1,
        expected_working_copy_revision=0,
        source_conversation_id="conversation-1",
        source_message_id="message-1",
    )
    observed_revision = revised.working_copy_revision

    # Emulate the canonical rollback image accepting a manual v3 while
    # serializing only fields known by its older Pydantic model.
    raw = json.loads(store._index_path.read_text(encoding="utf-8"))
    raw_meta = raw["artifacts"][meta.id]
    raw_meta.pop("working_copy_revision")
    for version in raw_meta["versions"]:
        version.pop("revision_provenance", None)
    now = "2026-09-21T12:00:00+00:00"
    rollback_content = "v3 from rollback image"
    raw_meta["current_version"] = 3
    raw_meta["versions"].append(
        {
            "version": 3,
            "created_at": now,
            "content_hash": hashlib.sha256(rollback_content.encode()).hexdigest()[:16],
            "source": "manual",
            "message_id": None,
            "source_turn_seq": None,
        }
    )
    raw_meta["updated_at"] = now
    raw["version"] += 1
    raw["updated_at"] = now
    store._write_content(meta.id, 3, rollback_content)
    store._index_path.write_text(json.dumps(raw), encoding="utf-8")

    reopened = ArtifactStore(
        governor_dir, writer_lock=generation_writer_lock(governor_dir, create=True)
    )
    after_rollback, content, index_version = reopened.get(meta.id)
    assert content == rollback_content
    assert after_rollback.working_copy_revision == index_version
    assert after_rollback.working_copy_revision != observed_revision
    assert after_rollback.versions[1].revision_provenance == {
        "user_action": "apply_generated_revision",
        "base_artifact_id": meta.id,
        "base_version": 1,
        "result_artifact_id": meta.id,
        "result_version": 2,
        "source_conversation_id": "conversation-1",
        "source_message_id": "message-1",
    }
    with pytest.raises(StaleWorkingCopyRevisionError):
        reopened.save_working_copy(
            meta.id,
            content="stale writer",
            base_version=3,
            expected_working_copy_revision=observed_revision,
        )
    saved, _ = reopened.save_working_copy(
        meta.id,
        content="fresh writer",
        base_version=3,
        expected_working_copy_revision=index_version,
    )
    assert saved.working_copy_revision == index_version + 1


def test_stale_working_copy_discard_cannot_erase_newer_text(store):
    meta, _, _ = store.create(title="Draft", content="One")
    store.save_working_copy(
        meta.id, content="newer", base_version=1, expected_working_copy_revision=0
    )
    with pytest.raises(StaleWorkingCopyRevisionError):
        store.discard_working_copy(meta.id, expected_working_copy_revision=0)
    assert store.get_working_copy(meta.id) == ("newer", 1)


@pytest.mark.parametrize(
    "artifact_type",
    ["draft", "scene", "character", "world_rule", "note"],
)
def test_writer_artifact_types_round_trip(store, artifact_type):
    meta, _, _ = store.create(
        title="Kept output",
        content="Persistent exploration",
        artifact_type=artifact_type,
    )
    assert store.get(meta.id)[0].artifact_type == artifact_type


def test_invalid_writer_artifact_type_is_rejected(store):
    with pytest.raises(ArtifactValidationError, match="Invalid artifact type"):
        store.create(title="No", content="x", artifact_type="canon")


def test_artifact_lifecycle_metadata_is_durable_without_new_revision(tmp_path):
    store = ArtifactStore(tmp_path, writer_lock=generation_writer_lock(tmp_path, create=True))
    meta, _, _ = store.create(
        title="Scene",
        content="Draft words",
        artifact_type="scene",
        status="drafting",
        tags=["Elena", " ending ", "elena"],
    )
    updated, _ = store.set_lifecycle(
        meta.id,
        status="revised",
        tags=["Elena", "Final act"],
        trashed=True,
    )
    assert updated.current_version == 1
    assert updated.status == "revised"
    assert updated.tags == ["Elena", "Final act"]
    assert updated.trashed_at

    restored = ArtifactStore(
        tmp_path, writer_lock=generation_writer_lock(tmp_path, create=True)
    ).get(meta.id)[0]
    assert restored.status == "revised"
    assert restored.tags == ["Elena", "Final act"]
    assert restored.trashed_at == updated.trashed_at


def test_invalid_artifact_status_is_rejected(store):
    with pytest.raises(ArtifactValidationError, match="Invalid status"):
        store.create(title="No", content="x", status="published")


@pytest.mark.parametrize("failure", ["before_index", "after_index"])
def test_artifact_commit_reconciles_fresh_state(store_factory, monkeypatch, failure):
    store = store_factory()
    artifact, _, _ = store.create(title="Scene", content="v1")
    store.save_working_copy(
        artifact.id,
        content="autosaved v2",
        base_version=1,
        expected_working_copy_revision=0,
    )
    real_replace = os.replace

    def fail_index(source, destination):
        if Path(destination).name == "index.json":
            if failure == "after_index":
                real_replace(source, destination)
            raise OSError(f"injected {failure}")
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_index)
    if failure == "before_index":
        with pytest.raises(OSError):
            store.update(
                artifact.id,
                content="v2",
                discard_working_copy=True,
                expected_current_version=1,
                expected_working_copy_revision=1,
            )
    else:
        committed, content, _ = store.update(
            artifact.id,
            content="v2",
            discard_working_copy=True,
            expected_current_version=1,
            expected_working_copy_revision=1,
        )
        assert (committed.current_version, content) == (2, "v2")

    reopened = store_factory()
    meta, content, _ = reopened.get(artifact.id)
    expected = (1, "v1") if failure == "before_index" else (2, "v2")
    assert (meta.current_version, content) == expected
    expected_working = ("autosaved v2", 1) if failure == "before_index" else (None, None)
    assert reopened.get_working_copy(artifact.id) == expected_working


def test_artifact_commit_reconciles_provenance_failure(store_factory, monkeypatch):
    store = store_factory()
    artifact, _, _ = store.create(title="Scene", content="v1")
    store.save_working_copy(
        artifact.id,
        content="autosaved v2",
        base_version=1,
        expected_working_copy_revision=0,
    )

    def fail_provenance(provenance):
        raise OSError("injected provenance failure")

    monkeypatch.setattr(store, "_write_revision_provenance", fail_provenance)
    with pytest.raises(OSError, match="provenance"):
        store.update(
            artifact.id,
            content="v2",
            discard_working_copy=True,
            expected_current_version=1,
            expected_working_copy_revision=1,
        )

    reopened = store_factory()
    meta, content, _ = reopened.get(artifact.id)
    assert (meta.current_version, content) == (1, "v1")
    assert reopened.get_working_copy(artifact.id) == ("autosaved v2", 1)


@pytest.mark.parametrize("operation", ["commit", "discard"])
def test_artifact_metadata_commit_defers_working_cleanup(store_factory, monkeypatch, operation):
    store = store_factory()
    artifact, _, _ = store.create(title="Scene", content="v1")
    store.save_working_copy(
        artifact.id,
        content="autosaved v2",
        base_version=1,
        expected_working_copy_revision=0,
    )
    working_path = store._working_path(artifact.id)
    real_unlink = Path.unlink

    def fail_working_unlink(path, *args, **kwargs):
        if path == working_path:
            raise OSError("injected working-copy cleanup failure")
        return real_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_working_unlink)
        if operation == "commit":
            committed, content, _ = store.update(
                artifact.id,
                content="v2",
                discard_working_copy=True,
                expected_current_version=1,
                expected_working_copy_revision=1,
            )
            assert (committed.current_version, content) == (2, "v2")
        else:
            discarded, _ = store.discard_working_copy(artifact.id, expected_working_copy_revision=1)
            assert discarded.current_version == 1

        reopened = store_factory()
        expected_version = 2 if operation == "commit" else 1
        assert reopened.get(artifact.id)[0].current_version == expected_version
        assert reopened.get_working_copy(artifact.id) == (None, None)

    store_factory()
    assert not working_path.exists()


def test_immutable_conflict_leaves_unreferenced_orphan_unpromoted(store_factory):
    store = store_factory()
    artifact, _, _ = store.create(title="Scene", content="v1")
    store.save_working_copy(
        artifact.id,
        content="autosaved v2",
        base_version=1,
        expected_working_copy_revision=0,
    )
    orphan = store._content_path(artifact.id, 2)
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_text("unreferenced orphan", encoding="utf-8")

    with pytest.raises(FileExistsError):
        store.update(
            artifact.id,
            content="v2",
            discard_working_copy=True,
            expected_current_version=1,
            expected_working_copy_revision=1,
        )

    assert orphan.read_text(encoding="utf-8") == "unreferenced orphan"
    reopened = store_factory()
    meta, content, _ = reopened.get(artifact.id)
    assert (meta.current_version, content) == (1, "v1")
    assert reopened.get_working_copy(artifact.id) == ("autosaved v2", 1)


def test_artifact_create_reconciles_fresh_state(store_factory, monkeypatch):
    store = store_factory()
    real_replace = os.replace

    def fail_published_index(source, destination):
        if Path(destination).name == "index.json":
            real_replace(source, destination)
            raise OSError("injected after_index")
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_published_index)
    artifact, content, _ = store.create(title="Scene", content="v1")
    assert (artifact.current_version, content) == (1, "v1")

    reopened = store_factory()
    meta, content, _ = reopened.get(artifact.id)
    assert (meta.current_version, content) == (1, "v1")


@pytest.mark.parametrize("failure", ["before_index", "after_index"])
def test_working_discard_reconciles_fresh_state(store_factory, monkeypatch, failure):
    store = store_factory()
    artifact, _, _ = store.create(title="Scene", content="v1")
    store.save_working_copy(
        artifact.id,
        content="autosaved v2",
        base_version=1,
        expected_working_copy_revision=0,
    )
    real_replace = os.replace

    def fail_index(source, destination):
        if Path(destination).name == "index.json":
            if failure == "after_index":
                real_replace(source, destination)
            raise OSError(f"injected {failure}")
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_index)
    if failure == "before_index":
        with pytest.raises(OSError):
            store.discard_working_copy(artifact.id, expected_working_copy_revision=1)
    else:
        discarded, _ = store.discard_working_copy(artifact.id, expected_working_copy_revision=1)
        assert discarded.working_copy_updated_at is None

    reopened = store_factory()
    expected = ("autosaved v2", 1) if failure == "before_index" else (None, None)
    assert reopened.get_working_copy(artifact.id) == expected


@pytest.mark.parametrize("failure", ["before_index", "after_index"])
def test_autosave_reconciles_fresh_state(store_factory, monkeypatch, failure):
    store = store_factory()
    artifact, _, _ = store.create(title="Scene", content="v1")
    real_replace = os.replace

    def fail_index(source, destination):
        if Path(destination).name == "index.json":
            if failure == "after_index":
                real_replace(source, destination)
            raise OSError(f"injected {failure}")
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_index)
    if failure == "before_index":
        with pytest.raises(OSError):
            store.save_working_copy(
                artifact.id,
                content="autosaved v2",
                base_version=1,
                expected_working_copy_revision=0,
            )
    else:
        saved, _ = store.save_working_copy(
            artifact.id,
            content="autosaved v2",
            base_version=1,
            expected_working_copy_revision=0,
        )
        assert saved.working_copy_revision == 1

    monkeypatch.undo()
    reopened = store_factory()
    assert reopened.get_working_copy(artifact.id) == ("autosaved v2", 1)
    assert store._working_path(artifact.id).read_text(encoding="utf-8") == "autosaved v2"


def test_subsequent_autosave_pre_index_failure_recovers_latest_text(store_factory, monkeypatch):
    store = store_factory()
    artifact, _, _ = store.create(title="Scene", content="v1")
    store.save_working_copy(
        artifact.id, content="first autosave", base_version=1, expected_working_copy_revision=0
    )
    real_replace = os.replace

    def fail_index(source, destination):
        if Path(destination).name == "index.json":
            raise OSError("injected before_index")
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_index)
    with pytest.raises(OSError):
        store.save_working_copy(
            artifact.id,
            content="latest autosave",
            base_version=1,
            expected_working_copy_revision=1,
        )

    monkeypatch.undo()
    reopened = store_factory()
    assert reopened.get_working_copy(artifact.id) == ("latest autosave", 1)
    assert reopened.get(artifact.id)[0].working_copy_revision == 2


def test_conflicting_autosave_intent_is_retained_without_resurrecting_text(
    store_factory, monkeypatch
):
    store = store_factory()
    artifact, _, _ = store.create(title="Scene", content="v1")
    store.save_working_copy(
        artifact.id, content="first autosave", base_version=1, expected_working_copy_revision=0
    )
    real_replace = os.replace

    def fail_index(source, destination):
        if Path(destination).name == "index.json":
            raise OSError("injected before_index")
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_index)
    with pytest.raises(OSError):
        store.save_working_copy(
            artifact.id,
            content="uncertain autosave",
            base_version=1,
            expected_working_copy_revision=1,
        )
    intent_bytes = store._working_intent_path(artifact.id).read_bytes()
    monkeypatch.undo()
    store.update(
        artifact.id,
        content="later committed revision",
        expected_current_version=1,
        expected_working_copy_revision=1,
        discard_working_copy=True,
    )
    store._working_intent_path(artifact.id).write_bytes(intent_bytes)
    store._working_path(artifact.id).write_text("uncertain autosave", encoding="utf-8")

    reopened = store_factory()
    assert reopened.get_working_copy(artifact.id) == (None, None)
    assert reopened.get(artifact.id)[1] == "later committed revision"
    assert reopened._working_intent_path(artifact.id).exists()
    assert reopened._working_path(artifact.id).read_text(encoding="utf-8") == "uncertain autosave"
