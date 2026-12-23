# SPDX-License-Identifier: Apache-2.0
"""Verified workspace backup and isolated restore regressions."""

from __future__ import annotations

from writer_fixtures import generation_writer_lock

from gov_webui.writer_lock import WriterLock

import hashlib
import json
import sqlite3
import threading
import zipfile
from pathlib import Path

import pytest

from gov_webui.session_store import SessionMessage, SessionStore

from gov_webui.context_summary import (
    ContextSummary,
    ContextSummaryStore,
    SummaryFact,
    SummaryGenerator,
    SummarySections,
    source_for,
    utc_now,
)
from gov_webui.backup_store import BackupError, WorkspaceBackupManager
from gov_webui.evidence_store import EncryptedEvidenceStore, create_keyring
from gov_webui.generation_store import GenerationStore
from gov_webui.library_store import LibraryStore
from gov_webui.artifact_store import ArtifactStore
from gov_webui.prompt_draft_store import PromptDraftStore
from gov_webui.state_layout import contexts_root, shared_root


def _populated_manager(tmp_path: Path) -> tuple[WorkspaceBackupManager, str]:
    data_root = tmp_path / "data"
    backup_root = tmp_path / "backups"
    library = LibraryStore(
        shared_root(data_root) / "library.json",
        default_context_id="novel-writing",
        writer_lock=generation_writer_lock(shared_root(data_root) / "library.json", create=True),
    )
    project = library.default_project()
    sessions = SessionStore(
        contexts_root(data_root) / project.context_id / "sessions",
        writer_lock=generation_writer_lock(
            contexts_root(data_root) / project.context_id / "sessions", create=True
        ),
    )
    session = sessions.create(project.context_id, title="Existing chapter")
    sessions.append_message(
        session.id,
        SessionMessage.create("user", "The lantern remains exactly where Mara left it."),
    )
    library.add_conversation(session.id, project.id)

    artifact_dir = (
        contexts_root(data_root) / project.context_id / ".governor" / ".governor" / "artifacts"
    )
    artifact_dir.mkdir(parents=True)
    (artifact_dir / "test-record.json").write_text(
        json.dumps({"content": "Persistent draft"}) + "\n",
        encoding="utf-8",
    )
    evidence = contexts_root(data_root) / "evidence"
    evidence.mkdir(parents=True)
    (evidence / "trace.json").write_text('{"receipt":"preserved"}\n')

    manager = WorkspaceBackupManager(
        data_root=data_root,
        backup_root=backup_root,
        default_context_id="novel-writing",
        deployment={"build_sha": "abc123"},
    )
    return manager, session.id


def test_backup_verifies_and_survives_real_restore_rehearsal(tmp_path):
    manager, session_id = _populated_manager(tmp_path)

    project = manager._library().default_project()
    session = SessionStore(
        contexts_root(manager.data_root) / project.context_id / "sessions",
        writer_lock=generation_writer_lock(
            contexts_root(manager.data_root) / project.context_id / "sessions", create=True
        ),
    ).get(session_id)
    assert session is not None
    context_store = ContextSummaryStore(
        contexts_root(manager.data_root) / project.context_id,
        writer_lock=generation_writer_lock(contexts_root(manager.data_root) / project.context_id),
    )
    context_store.set_enabled(True)
    context_store.save(
        ContextSummary(
            source=source_for(session, [session.messages[0]]),
            generator=SummaryGenerator(
                configured_model="claude-sonnet-4-20250514",
                provider_id="claude-code-local",
                model_id="sonnet",
            ),
            created_at=utc_now(),
            sections=SummarySections(
                observed_facts=[
                    SummaryFact(
                        text="The lantern position is preserved.",
                        evidence_message_ids=[session.messages[0].id],
                    )
                ]
            ),
        )
    )

    created = manager.create("default")
    path = Path(created["path"])
    verified = manager.verify(path)
    restored = manager.restore_test(path)

    assert created["verified"] is True
    assert verified["verified"] is True
    assert restored["verified"] is True
    assert created["integrity_verified"] is True
    assert path.with_suffix(".zip.sha256").is_file()
    assert verified["outer_checksum_verified"] is True
    assert verified["workspace_id"] == "default"
    assert verified["project_count"] == 1
    assert verified["conversation_count"] == 1
    assert restored["restore_tested"] is True
    assert restored["sessions_loaded"] == 1
    assert restored["messages_loaded"] == 1
    with zipfile.ZipFile(path) as archive:
        library = json.loads(archive.read("payload/library.json"))
        assert session_id in library["conversations"]
        assert archive.read("payload/shared/evidence/trace.json")


def test_backup_roundtrip_preserves_generated_revision_provenance(tmp_path):
    manager, _ = _populated_manager(tmp_path)
    project = manager._library().default_project()
    context = contexts_root(manager.data_root) / project.context_id
    store = ArtifactStore(
        context / ".governor",
        writer_lock=generation_writer_lock(context / ".governor", create=True),
    )
    artifact, _, _ = store.create(title="Scene", content="v1", kind="markdown", source="manual")
    store.apply_generated_revision(
        artifact.id,
        content="v2",
        base_version=1,
        expected_current_version=1,
        expected_working_copy_revision=0,
        source_conversation_id="session-source",
        source_message_id="assistant-source",
    )
    archive = Path(manager.create("default")["path"])
    assert manager.restore_test(archive)["restore_tested"] is True
    isolated = tmp_path / "isolated-restore"
    manager.restore(archive, target_data_root=isolated)
    restored_store = ArtifactStore(
        contexts_root(isolated) / project.context_id / ".governor",
        writer_lock=generation_writer_lock(
            contexts_root(isolated) / project.context_id / ".governor", create=True
        ),
    )
    assert restored_store.get_version(artifact.id, 1) == "v1"
    restored_meta, restored_content, _ = restored_store.get(artifact.id)
    assert restored_content == "v2"
    assert restored_meta.versions[1].revision_provenance["source_message_id"] == "assistant-source"
    with zipfile.ZipFile(archive) as bundle:
        index = json.loads(
            bundle.read(
                f"payload/contexts/{project.context_id}/.governor/.governor/artifacts/index.json"
            )
        )
    restored = index["artifacts"][artifact.id]
    assert restored["versions"][0]["version"] == 1
    assert restored["versions"][1]["revision_provenance"] == {
        "user_action": "apply_generated_revision",
        "base_artifact_id": artifact.id,
        "base_version": 1,
        "result_artifact_id": artifact.id,
        "result_version": 2,
        "source_conversation_id": "session-source",
        "source_message_id": "assistant-source",
    }


def test_backup_roundtrip_preserves_preconversation_prompt_draft(tmp_path):
    manager, _ = _populated_manager(tmp_path)
    project = manager._library().default_project()
    context = contexts_root(manager.data_root) / project.context_id
    drafts = PromptDraftStore(
        context, project.context_id, writer_lock=generation_writer_lock(context, create=True)
    )
    draft, capability = drafts.create(project.id)
    saved = drafts.put(
        draft.id,
        project.id,
        capability,
        "Sanitized draft saved before a conversation exists",
        0,
    )

    archive = Path(manager.create("default")["path"])
    assert manager.restore_test(archive)["restore_tested"] is True
    restored_root = tmp_path / "restored-prompt-draft"
    manager.restore(archive, target_data_root=restored_root)
    restored_library = LibraryStore(
        shared_root(restored_root) / "library.json",
        default_context_id="novel-writing",
        writer_lock=generation_writer_lock(
            shared_root(restored_root) / "library.json", create=True
        ),
    )
    restored_project = restored_library.default_project()
    restored = PromptDraftStore(
        contexts_root(restored_root) / restored_project.context_id,
        restored_project.context_id,
        writer_lock=generation_writer_lock(
            contexts_root(restored_root) / restored_project.context_id, create=True
        ),
    ).get(draft.id, restored_project.id, capability)
    assert restored.revision == saved.revision
    assert restored.content == saved.content
    assert restored.state == "editing"


def test_backup_keeps_ciphertext_and_restores_only_with_separate_key(tmp_path):
    manager, _session_id = _populated_manager(tmp_path)
    project = manager._library().default_project()
    context = contexts_root(manager.data_root) / project.context_id
    generation_path = context / "marginalia" / "generation.sqlite"
    GenerationStore(
        generation_path, writer_lock=generation_writer_lock(generation_path)
    ).set_dispatch_enabled(project.id, True)
    keyring = tmp_path / "key-custody" / "evidence-keys.json"
    create_keyring(keyring, key_id="key-backup", key=b"b" * 32)
    evidence = EncryptedEvidenceStore(
        context / "marginalia" / "generation-evidence",
        keyring,
        writer_lock=generation_writer_lock(context / "marginalia" / "generation-evidence"),
    )
    reference = evidence.write(
        {"content": "private restored response"},
        logical_request_id="gen-1",
        dispatch_id="dispatch-1",
        docket_attempt="attempt-1",
    )
    evidence_id = reference.reference.rsplit(":", 1)[1]

    archive_path = Path(manager.create("default")["path"])
    with zipfile.ZipFile(archive_path) as archive:
        names = set(archive.namelist())
        blob_name = (
            f"payload/contexts/{project.context_id}/marginalia/"
            f"generation-evidence/blobs/{evidence_id}.json"
        )
        assert blob_name in names
        assert b"private restored response" not in archive.read(blob_name)
        assert all("evidence-keys" not in name for name in names)
        assert all(not name.endswith(("-wal", "-shm")) for name in names)

    restored_root = tmp_path / "restored-with-key"
    manager.restore(archive_path, target_data_root=restored_root)
    restored_evidence = EncryptedEvidenceStore(
        contexts_root(restored_root) / project.context_id / "marginalia" / "generation-evidence",
        keyring,
        writer_lock=generation_writer_lock(
            contexts_root(restored_root) / project.context_id / "marginalia" / "generation-evidence"
        ),
    )
    assert restored_evidence.read(evidence_id, actor="restore-test")["content"] == (
        "private restored response"
    )
    assert GenerationStore(
        contexts_root(restored_root) / project.context_id / "marginalia" / "generation.sqlite",
        writer_lock=generation_writer_lock(
            contexts_root(restored_root) / project.context_id / "marginalia" / "generation.sqlite"
        ),
    ).dispatch_enabled(project.id)


def test_backup_tampering_and_nonempty_restore_are_rejected(tmp_path):
    manager, _ = _populated_manager(tmp_path)
    source = Path(manager.create("default")["path"])
    tampered = tmp_path / "tampered.zip"
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(tampered, "w") as changed:
        for member in original.infolist():
            content = original.read(member)
            if member.filename == "payload/library.json":
                content = b"{}"
            changed.writestr(member, content)

    with pytest.raises(BackupError, match="checksum mismatch"):
        manager.verify(tampered)

    nonempty = tmp_path / "restore-target"
    nonempty.mkdir()
    (nonempty / "keep.txt").write_text("do not overwrite")
    with pytest.raises(BackupError, match="must be empty"):
        manager.restore(source, target_data_root=nonempty)
    assert (nonempty / "keep.txt").read_text() == "do not overwrite"


def test_retention_removes_only_old_workspace_archives(tmp_path):
    manager, _ = _populated_manager(tmp_path)
    LibraryStore(
        manager.library_path,
        default_context_id=manager.default_context_id,
        writer_lock=generation_writer_lock(manager.library_path, create=True),
    ).update_workspace("default", backup_retention_count=2)

    for _ in range(3):
        manager.create("default")

    records = manager.list("default")
    assert len(records) == 2
    assert all(Path(item["path"]).with_suffix(".zip.sha256").is_file() for item in records)


def test_remote_required_never_falls_back_to_local_disk(tmp_path):
    manager, _ = _populated_manager(tmp_path)
    manager.require_remote = True

    status = manager.backup_root_status()
    assert status["remote"] is False
    assert status["require_remote"] is True
    assert status["usable"] is False
    with pytest.raises(BackupError, match="must be a remote filesystem"):
        manager.create("default")


def _live_wal_database(directory: Path) -> tuple[Path, sqlite3.Connection]:
    """One populated WAL database whose connection stays open.

    Closing the last connection would checkpoint and remove the WAL, which is
    exactly the on-disk shape a busy workspace presents to the backup worker.
    """
    path = directory / "state.sqlite"
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE records (id INTEGER PRIMARY KEY, body TEXT)")
    connection.execute("INSERT INTO records (body) VALUES ('lantern')")
    connection.commit()
    return path, connection


def _assert_snapshot_round_trip(snapshot: bytes, destination: Path) -> None:
    destination.write_bytes(snapshot)
    check = sqlite3.connect(destination)
    try:
        assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert check.execute("SELECT body FROM records").fetchall() == [("lantern",)]
    finally:
        check.close()


def test_sqlite_snapshot_round_trips_a_live_wal_database(tmp_path):
    path, connection = _live_wal_database(tmp_path)
    try:
        assert (tmp_path / "state.sqlite-wal").is_file()
        _assert_snapshot_round_trip(
            WorkspaceBackupManager._sqlite_snapshot(path), tmp_path / "restored.sqlite"
        )
    finally:
        connection.close()


def test_sqlite_snapshot_tolerates_a_read_only_source_directory(tmp_path):
    """The backup container mounts the data root read-only; WAL recovery must
    not require creating the ``-shm`` file beside the source.

    A cleanly closed WAL database keeps the WAL journal mode in its header
    with no sidecar files on disk — the production shape — and opening it
    read-only still demands a writable source directory for ``-shm``.
    """
    directory = tmp_path / "docket-state"
    directory.mkdir()
    path, connection = _live_wal_database(directory)
    connection.close()
    assert sorted(item.name for item in directory.iterdir()) == ["state.sqlite"]
    directory.chmod(0o555)
    try:
        _assert_snapshot_round_trip(
            WorkspaceBackupManager._sqlite_snapshot(path), tmp_path / "restored.sqlite"
        )
    finally:
        directory.chmod(0o755)


def test_clean_root_is_verified_only_after_restore_rehearsal(tmp_path):
    manager, _ = _populated_manager(tmp_path)
    created = manager.create("default")
    checked = manager.verify(Path(created["path"]))
    rehearsed = manager.restore_test(Path(created["path"]))
    for result in (created, checked, rehearsed):
        assert result["verified"] is True
        assert result["integrity_verified"] is True
        assert result["unsupported_writers"] == []
        assert result["capture_protocol_ready"] is True


def test_archive_claim_does_not_replace_semantic_verification(tmp_path):
    manager, _ = _populated_manager(tmp_path)
    created = manager.create("default")
    original = Path(created["path"])
    forged = tmp_path / "claimed-verified.zip"
    with zipfile.ZipFile(original) as source, zipfile.ZipFile(forged, "w") as target:
        for name in source.namelist():
            content = source.read(name)
            if name == "manifest.json":
                manifest = json.loads(content)
                manifest["verified"] = True
                manifest["unsupported_writers"] = []
                content = json.dumps(manifest).encode()
            target.writestr(name, content)
    checked = manager.verify(forged)
    assert checked["verified"] is True
    assert checked["integrity_verified"] is True
    assert checked["unsupported_writers"] == []


def test_concurrent_capture_detaches_before_writers_and_verifies(tmp_path, monkeypatch):
    from gov_webui.canon_review_store import CanonReviewStore
    from gov_webui.manuscript_store import ManuscriptStore

    manager, session_id = _populated_manager(tmp_path)
    project = manager._library().default_project()
    context = contexts_root(manager.data_root) / project.context_id
    lock = WriterLock(manager.data_root, create=True)
    artifacts = ArtifactStore(context / ".governor", writer_lock=lock)
    artifact, _, _ = artifacts.create(title="Scene", content="v1")
    sessions = SessionStore(context / "sessions", writer_lock=lock)
    reviews = CanonReviewStore(
        context / "marginalia" / "canon-review.json",
        project_id=project.id,
        writer_lock=lock,
    )
    manuscripts = ManuscriptStore(context / "marginalia" / "manuscript.json", writer_lock=lock)
    part = manuscripts.create(kind="part", title="Part")
    drafts = PromptDraftStore(context, project.context_id, writer_lock=lock)
    draft, capability = drafts.create(project.id)
    generation_path = context / "marginalia" / "generation.sqlite"
    generations = GenerationStore(generation_path, writer_lock=lock)
    live_wal = sqlite3.connect(generation_path)
    live_wal.execute("PRAGMA journal_mode=WAL")

    operations = {
        "artifact": lambda: artifacts.update(
            artifact.id,
            content="v2",
            expected_current_version=1,
            expected_working_copy_revision=0,
        ),
        "session": lambda: sessions.append_message(
            session_id, SessionMessage.create("user", "After capture")
        ),
        "canon": lambda: reviews.add(kind="note", statement="After capture"),
        "manuscript": lambda: manuscripts.create(
            kind="chapter", title="After capture", parent_id=part.id
        ),
        "draft": lambda: drafts.put(draft.id, project.id, capability, "After capture", 0),
        "sqlite": lambda: generations.set_dispatch_enabled(project.id, True),
    }
    barrier = threading.Barrier(len(operations) + 1)
    completed = []
    errors = []

    def write(name, operation):
        try:
            barrier.wait(timeout=5)
            operation()
            completed.append(name)
        except Exception as error:
            errors.append((name, error))

    threads = [threading.Thread(target=write, args=item) for item in operations.items()]
    for thread in threads:
        thread.start()
    detached = {}
    original_collect = manager._collect

    def paused_collect(workspace_id):
        nonlocal detached
        barrier.wait(timeout=5)
        detached = original_collect(workspace_id)
        assert completed == []
        return detached

    monkeypatch.setattr(manager, "_collect", paused_collect)
    try:
        created = manager.create("default")
        for thread in threads:
            thread.join(timeout=5)
        assert not errors, errors
        assert set(completed) == set(operations)
    finally:
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=5)
        live_wal.close()

    assert created["verified"] is True
    assert created["capture_protocol_ready"] is True
    with zipfile.ZipFile(created["path"]) as archive:
        for name, content in detached.items():
            assert archive.read(name) == content


def test_semantic_restore_rejects_missing_promoted_anchor(tmp_path):
    from gov_webui.canon_review_store import CanonReviewStore

    manager, _ = _populated_manager(tmp_path)
    project = manager._library().default_project()
    context = contexts_root(manager.data_root) / project.context_id
    reviews = CanonReviewStore(
        context / "marginalia" / "canon-review.json",
        project_id=project.id,
        writer_lock=WriterLock(manager.data_root, create=True),
    )
    reviews.add(kind="world_rule", statement="Missing canon")
    archive = Path(manager.create("default")["path"])
    member = f"payload/contexts/{project.context_id}/marginalia/canon-review.json"
    with zipfile.ZipFile(archive) as source:
        review = json.loads(source.read(member))
    capture_id = next(iter(review["items"]))
    review["items"][capture_id]["status"] = "accepted"
    review["items"][capture_id]["promoted_to"] = "rule-1"
    damaged = tmp_path / "missing-promoted-anchor.zip"
    _rewrite_archive_member(archive, damaged, member, json.dumps(review).encode())

    with pytest.raises(BackupError, match="promoted"):
        manager.restore_test(damaged)


def _rewrite_archive_member(source: Path, destination: Path, member: str, content: bytes) -> None:
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(destination, "w") as changed:
        manifest = json.loads(original.read("manifest.json"))
        manifest["files"][member] = {
            "sha256": hashlib.sha256(content).hexdigest(),
            "size": len(content),
        }
        for name in original.namelist():
            if name != "manifest.json":
                changed.writestr(name, content if name == member else original.read(name))
        changed.writestr("manifest.json", json.dumps(manifest).encode())


def test_semantic_restore_rejects_artifact_hash_mismatch(tmp_path):
    manager, _ = _populated_manager(tmp_path)
    project = manager._library().default_project()
    context = contexts_root(manager.data_root) / project.context_id
    store = ArtifactStore(
        context / ".governor", writer_lock=WriterLock(manager.data_root, create=True)
    )
    artifact, _, _ = store.create(title="Scene", content="original")
    archive = Path(manager.create("default")["path"])
    damaged = tmp_path / "damaged-artifact.zip"
    member = (
        f"payload/contexts/{project.context_id}/.governor/.governor/artifacts/"
        f"content/{artifact.id}/v1.txt"
    )
    _rewrite_archive_member(archive, damaged, member, b"tampered")

    with pytest.raises(BackupError, match="hash"):
        manager.restore_test(damaged)


def test_semantic_restore_rejects_working_copy_base_mismatch(tmp_path):
    manager, _ = _populated_manager(tmp_path)
    project = manager._library().default_project()
    context = contexts_root(manager.data_root) / project.context_id
    store = ArtifactStore(
        context / ".governor", writer_lock=WriterLock(manager.data_root, create=True)
    )
    artifact, _, _ = store.create(title="Scene", content="original")
    store.save_working_copy(
        artifact.id,
        content="working",
        base_version=1,
        expected_working_copy_revision=0,
    )
    archive = Path(manager.create("default")["path"])
    member = f"payload/contexts/{project.context_id}/.governor/.governor/artifacts/index.json"
    with zipfile.ZipFile(archive) as source:
        index = json.loads(source.read(member))
    index["artifacts"][artifact.id]["working_copy_base_version"] = 99
    damaged = tmp_path / "damaged-working-copy.zip"
    _rewrite_archive_member(archive, damaged, member, json.dumps(index).encode())

    with pytest.raises(BackupError, match="working copy"):
        manager.restore_test(damaged)


def test_semantic_restore_rejects_malformed_prompt_draft(tmp_path):
    manager, _ = _populated_manager(tmp_path)
    project = manager._library().default_project()
    context = contexts_root(manager.data_root) / project.context_id
    archive = Path(manager.create("default")["path"])
    member = f"payload/contexts/{project.context_id}/marginalia/prompt-drafts.json"
    damaged = tmp_path / "damaged-draft.zip"
    _rewrite_archive_member(archive, damaged, member, b'{"schema_version":99,"drafts":{}}')

    with pytest.raises(BackupError):
        manager.restore_test(damaged)


def test_semantic_restore_rejects_unreadable_tombstone(tmp_path):
    manager, session_id = _populated_manager(tmp_path)
    project = manager._library().default_project()
    context = contexts_root(manager.data_root) / project.context_id
    live = context / "sessions" / f"{session_id}.json"
    tombstone = context / "sessions" / ".deleted" / f"{session_id}.json"
    tombstone.parent.mkdir()
    live.replace(tombstone)
    archive = Path(manager.create("default")["path"])
    member = f"payload/contexts/{project.context_id}/sessions/.deleted/{session_id}.json"
    damaged = tmp_path / "damaged-tombstone.zip"
    _rewrite_archive_member(archive, damaged, member, b'{"id":"wrong-identity"}')

    with pytest.raises(BackupError, match="tombstone"):
        manager.restore_test(damaged)


def _write_promotion_intent(context: Path, project, capture, *, fingerprint: str | None = None):
    from gov_webui.canon_promotion import CanonPromotionIntent, CanonPromotionJournal
    from gov_webui.writer_continuity import Anchor, AnchorType, Severity

    anchor = Anchor(
        id="rule-1",
        anchor_type=AnchorType.DEFINITION,
        description="Recovered canon",
        severity=Severity.WARN,
    )
    intent = CanonPromotionIntent(
        project_id=project.id,
        capture_id=capture.id,
        capture_fingerprint=fingerprint or capture.fingerprint(),
        anchor=anchor.to_dict(),
        created_at="2026-11-04T00:00:00+00:00",
    )
    journal = CanonPromotionJournal(intents={capture.id: intent})
    path = context / "marginalia" / "canon-promotions.json"
    path.write_text(json.dumps(journal.model_dump(mode="json", by_alias=True)), encoding="utf-8")


def test_semantic_restore_rejects_unrecoverable_promotion_intent(tmp_path):
    from gov_webui.canon_review_store import CanonReviewStore

    manager, _ = _populated_manager(tmp_path)
    project = manager._library().default_project()
    context = contexts_root(manager.data_root) / project.context_id
    reviews = CanonReviewStore(
        context / "marginalia" / "canon-review.json",
        project_id=project.id,
        writer_lock=WriterLock(manager.data_root, create=True),
    )
    capture = reviews.add(kind="world_rule", statement="Original capture")
    _write_promotion_intent(context, project, capture)
    archive = Path(manager.create("default")["path"])
    member = f"payload/contexts/{project.context_id}/marginalia/canon-promotions.json"
    with zipfile.ZipFile(archive) as source:
        journal = json.loads(source.read(member))
    journal["intents"][capture.id]["capture_fingerprint"] = "wrong-fingerprint"
    damaged = tmp_path / "damaged-promotion-intent.zip"
    _rewrite_archive_member(archive, damaged, member, json.dumps(journal).encode())

    with pytest.raises(BackupError):
        manager.restore_test(damaged)


def test_restore_rehearsal_reconciles_pending_intent_and_tombstone(tmp_path):
    from gov_webui.canon_review_store import CanonReviewStore

    manager, session_id = _populated_manager(tmp_path)
    project = manager._library().default_project()
    context = contexts_root(manager.data_root) / project.context_id
    reviews = CanonReviewStore(
        context / "marginalia" / "canon-review.json",
        project_id=project.id,
        writer_lock=WriterLock(manager.data_root, create=True),
    )
    capture = reviews.add(kind="world_rule", statement="Original capture")
    _write_promotion_intent(context, project, capture)
    live = context / "sessions" / f"{session_id}.json"
    tombstone = context / "sessions" / ".deleted" / f"{session_id}.json"
    tombstone.parent.mkdir()
    live.replace(tombstone)
    archive = Path(manager.create("default")["path"])

    restored = manager.restore_test(archive)

    assert restored["restore_tested"] is True
    assert restored["canon_promotions_reconciled"] == 1
    assert restored["session_deletions_reconciled"] == 1


def test_failed_rehearsal_preserves_prior_archive_and_skips_retention(tmp_path):
    from gov_webui.canon_review_store import CanonReviewStore

    manager, _ = _populated_manager(tmp_path)
    LibraryStore(
        manager.library_path,
        default_context_id=manager.default_context_id,
        writer_lock=WriterLock(manager.data_root, create=True),
    ).update_workspace("default", backup_retention_count=1)
    first = Path(manager.create("default")["path"])
    project = manager._library().default_project()
    context = contexts_root(manager.data_root) / project.context_id
    reviews = CanonReviewStore(
        context / "marginalia" / "canon-review.json",
        project_id=project.id,
        writer_lock=WriterLock(manager.data_root, create=True),
    )
    capture = reviews.add(kind="world_rule", statement="Missing canon")
    reviews.resolve(capture.id, status="accepted", promoted_to="rule-1")

    with pytest.raises(BackupError):
        manager.create("default")

    assert [Path(record["path"]) for record in manager.list("default")] == [first]
    assert first.is_file()
    assert first.with_suffix(".zip.sha256").is_file()


def test_capture_without_existing_writer_lock_fails_closed(tmp_path):
    from gov_webui.writer_lock import WriterLockRequired

    manager, _ = _populated_manager(tmp_path)
    from gov_webui.state_layout import application_root

    (application_root(manager.data_root) / "writer.lock").unlink()

    with pytest.raises(WriterLockRequired):
        manager.create("default")
    assert not list(manager.backup_root.rglob("*.zip"))


def test_semantic_restore_rejects_snapshot_hash_mismatch(tmp_path):
    from gov_webui.snapshot_store import ProjectSnapshotStore

    manager, _ = _populated_manager(tmp_path)
    project = manager._library().default_project()
    snapshots = ProjectSnapshotStore(
        shared_root(manager.data_root) / "snapshots",
        project_id=project.id,
        writer_lock=WriterLock(manager.data_root, create=True),
    )
    snapshot = snapshots.create(
        name="Recovery point",
        payload={"conversations": [], "artifacts": [], "manuscript": {"nodes": []}},
    )
    archive = Path(manager.create("default")["path"])
    member = f"payload/snapshots/{project.id}/content/{snapshot.id}.json"
    damaged = tmp_path / "damaged-snapshot.zip"
    _rewrite_archive_member(archive, damaged, member, b'{"changed":true}')

    with pytest.raises(BackupError, match="snapshot"):
        manager.restore_test(damaged)


@pytest.mark.parametrize("kind", ["misnamed", "wrong_context", "duplicate"])
def test_semantic_restore_rejects_unopenable_session_records(tmp_path, kind):
    manager, session_id = _populated_manager(tmp_path)
    project = manager._library().default_project()
    archive = Path(manager.create("default")["path"])
    member = f"payload/contexts/{project.context_id}/sessions/{session_id}.json"
    damaged = tmp_path / f"damaged-{kind}.zip"
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(damaged, "w") as changed:
        for info in source.infolist():
            content = source.read(info.filename)
            if info.filename == member:
                if kind == "misnamed":
                    changed.writestr(
                        f"payload/contexts/{project.context_id}/sessions/misnamed.json",
                        content,
                    )
                    continue
                if kind == "wrong_context":
                    session = json.loads(content)
                    session["context_id"] = "another-project"
                    content = json.dumps(session).encode()
                if kind == "duplicate":
                    changed.writestr(
                        f"payload/contexts/{project.context_id}/sessions/duplicate.json",
                        content,
                    )
            changed.writestr(info, content)

    with pytest.raises(BackupError):
        manager.restore_test(damaged)


def test_semantic_restore_requires_project_context_directory(tmp_path):
    manager, _ = _populated_manager(tmp_path)
    archive = Path(manager.create("default")["path"])
    damaged = tmp_path / "damaged-missing-context.zip"
    with zipfile.ZipFile(archive) as source:
        manifest = json.loads(source.read("manifest.json"))
        manifest["files"] = {
            name: digest
            for name, digest in manifest["files"].items()
            if not name.startswith("payload/contexts/")
        }
        with zipfile.ZipFile(damaged, "w") as changed:
            for name in source.namelist():
                if name != "manifest.json" and not name.startswith("payload/contexts/"):
                    changed.writestr(name, source.read(name))
            changed.writestr("manifest.json", json.dumps(manifest).encode())

    with pytest.raises(BackupError, match="context"):
        manager.restore_test(damaged)


def test_restore_migrates_supported_attempt_schema_before_preflight(tmp_path):
    from gov_webui.generation_executor import ExecutorAttemptStore

    manager, _ = _populated_manager(tmp_path)
    project = manager._library().default_project()
    context = contexts_root(manager.data_root) / project.context_id
    attempt_path = context / "marginalia" / "executor-attempts.sqlite"
    lock = WriterLock(manager.data_root, create=True)
    ExecutorAttemptStore(attempt_path, writer_lock=lock)
    with sqlite3.connect(attempt_path) as connection:
        connection.execute("PRAGMA user_version=0")
    archive = Path(manager.create("default")["path"])

    restored = manager.restore_test(archive)

    assert restored["restore_tested"] is True
