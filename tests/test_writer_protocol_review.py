"""Regressions for the Task 5D Important review findings."""

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from gov_webui.writer_lock import WriterLock, WriterLockRequired
from gov_webui.unsupported_writers import mark_unsupported_writer, unsupported_writer_ids

ADMIN = ("context", "summary", "incident", "code")
CREATIVE = (
    "artifact",
    "session",
    "canon",
    "manuscript",
    "creative",
    "prompt",
    "library",
    "snapshot",
)
GENERATION = ("generation", "attempt", "evidence")


def make_store(kind, path, lock):
    if kind == "context":
        from gov_webui.context_store import GovernorContextManager

        return GovernorContextManager(path, writer_lock=lock)
    if kind == "summary":
        from gov_webui.context_summary import ContextSummaryStore

        return ContextSummaryStore(path, writer_lock=lock)
    if kind == "incident":
        from gov_webui.incident_store import IncidentStore

        return IncidentStore(path, "p", writer_lock=lock)
    if kind == "code":
        from gov_webui.project_store import CodeProjectStore

        return CodeProjectStore(path, writer_lock=lock)
    if kind in CREATIVE:
        from test_creative_writer_lock import store_for

        return store_for(kind, path, writer_lock=lock)
    from test_generation_writer_lock import make_store as generation_store

    return generation_store(kind, path, writer_lock=lock)


def mutate(kind, store):
    if kind == "context":
        return store.create("child")
    if kind == "summary":
        return store.set_enabled(True)
    if kind == "incident":
        return store.record_occurrence("one", {})
    if kind == "code":
        return store.add_phase("one")
    if kind in CREATIVE:
        from test_creative_writer_lock import mutate as creative_mutate

        return creative_mutate(kind, store)
    from test_generation_writer_lock import publish

    return publish(kind, store)


def tree(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("kind", ADMIN + CREATIVE + GENERATION)
@pytest.mark.parametrize("existing", [False, True])
def test_all_store_families_reject_wrong_root_at_mutation(tmp_path, monkeypatch, kind, existing):
    root = tmp_path / "captured"
    path = root / ".marginalia/contexts/p"
    path.mkdir(parents=True)
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(root))
    wrong = WriterLock(tmp_path / "unrelated", create=True)
    store = make_store(kind, path, WriterLock(root, create=True)) if existing else None
    before = tree(root)
    if store is not None:
        store.writer_lock = wrong
    with pytest.raises(WriterLockRequired):
        if store is None:
            store = make_store(kind, path, wrong)
        mutate(kind, store)
    assert tree(root) == before
    assert not (tmp_path / "unrelated").exists()


def test_external_candidate_ancestor_cannot_reach_captured_witness(tmp_path, monkeypatch):
    from gov_webui.writer_placement import reject_captured_paths

    candidate = tmp_path / "candidate"
    captured = candidate / "data"
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(captured))
    with pytest.raises(WriterLockRequired):
        reject_captured_paths(candidate)
    assert not candidate.exists()


def test_registry_retry_completes_file_and_directory_barriers(tmp_path, monkeypatch):
    from gov_webui.durable_io import PublicationUncertainError

    lock = WriterLock(tmp_path, create=True)
    with lock.shared():
        pass
    app = tmp_path / ".marginalia"
    parent_identity = (app.stat().st_dev, app.stat().st_ino)
    original = os.fsync
    failed = False

    def fail_parent(fd):
        nonlocal failed
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) == parent_identity and not failed:
            failed = True
            raise OSError("synthetic post-replace directory barrier failure")
        return original(fd)

    monkeypatch.setattr(os, "fsync", fail_parent)
    with pytest.raises(PublicationUncertainError):
        mark_unsupported_writer(tmp_path, lock, "EXT-06")
    path = app / "unsupported-writers.json"
    before = (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns)
    seen = set()

    def track(fd):
        info = os.fstat(fd)
        seen.add((info.st_dev, info.st_ino))
        return original(fd)

    monkeypatch.setattr(os, "fsync", track)
    mark_unsupported_writer(tmp_path, lock, "EXT-06")
    assert (path.stat().st_dev, path.stat().st_ino) in seen
    assert parent_identity in seen
    assert (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) == before


@pytest.mark.parametrize("operation", ["reader", "writer"])
@pytest.mark.parametrize(
    "defect",
    ["app-symlink", "ancestor-symlink", "mode", "owner", "hardlink", "directory", "leaf-symlink"],
)
def test_registry_refuses_untrusted_records(tmp_path, monkeypatch, operation, defect):
    if defect == "owner" and os.geteuid() != 0:
        pytest.skip("real wrong-owner fixture requires a root-capable isolated runner")
    root = tmp_path / "data"
    lock = WriterLock(root, create=True)
    mark_unsupported_writer(root, lock, "CODE-02")
    path = root / ".marginalia/unsupported-writers.json"
    before = path.read_bytes()
    if defect == "app-symlink":
        app = path.parent
        app.rename(root / "held-app")
        app.symlink_to(root / "held-app", target_is_directory=True)
    elif defect == "ancestor-symlink":
        alias = tmp_path / "alias"
        alias.symlink_to(root, target_is_directory=True)
        root = alias
        lock = WriterLock(root, create=True)
    elif defect == "mode":
        path.chmod(0o644)
    elif defect == "owner":
        # The descriptor really belongs to a different principal than this view.
        os.chown(path, os.getuid() + 1, -1)
    elif defect == "hardlink":
        (tmp_path / "alias.json").hardlink_to(path)
    elif defect == "directory":
        path.unlink()
        path.mkdir()
    else:
        held = tmp_path / "held.json"
        path.rename(held)
        path.symlink_to(held)
    with pytest.raises(WriterLockRequired):
        if operation == "reader":
            unsupported_writer_ids(root)
        else:
            mark_unsupported_writer(root, lock, "CODE-02")
    if defect != "directory":
        assert (root / ".marginalia/unsupported-writers.json").read_bytes() == before


@pytest.mark.parametrize("operation", ["reader", "writer"])
def test_registry_fifo_refuses_without_blocking(tmp_path, operation):
    app = tmp_path / ".marginalia"
    app.mkdir()
    os.mkfifo(app / "unsupported-writers.json", 0o600)
    script = """import sys
from pathlib import Path
from gov_webui.unsupported_writers import mark_unsupported_writer,unsupported_writer_ids
from gov_webui.writer_lock import WriterLock,WriterLockRequired
root=Path(sys.argv[1])
try:
 if sys.argv[2]=='reader': unsupported_writer_ids(root)
 else: mark_unsupported_writer(root,WriterLock(root,create=True),'CODE-02')
except WriterLockRequired: sys.exit(23)
"""
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path), operation], timeout=2)
    assert result.returncode == 23


def test_registry_parses_trusted_descriptor_without_path_read(tmp_path, monkeypatch):
    mark_unsupported_writer(tmp_path, WriterLock(tmp_path, create=True), "EXT-05")

    def refuse(*args, **kwargs):
        raise AssertionError("path-based registry read follows an untrusted pathname")

    monkeypatch.setattr(Path, "read_text", refuse)
    assert set(unsupported_writer_ids(tmp_path)) == {"EXT-05"}
    mark_unsupported_writer(tmp_path, WriterLock(tmp_path, create=True), "EXT-05")


@pytest.mark.parametrize(
    "stored, requested, success",
    [
        (b"owner\r\n", "owner\n", False),
        (b"owner\n", "owner\r\n", False),
        (b"owner\r\n", "owner\r\n", True),
        (b"x" * 65537, "x" * 65536, False),
        (b"x" * 65536, "x" * 65536, True),
    ],
)
def test_target_removal_requires_bounded_exact_bytes(tmp_path, stored, requested, success):
    from gov_webui.target_maintenance import mutate_marker

    lock = WriterLock(tmp_path, create=True)
    mutate_marker(tmp_path, lock, "create", "initial")
    path = tmp_path / ".marginalia/shared/maintenance.txt"
    path.write_bytes(stored)
    if success:
        mutate_marker(tmp_path, lock, "remove", requested)
        assert not path.exists()
    else:
        with pytest.raises(ValueError):
            mutate_marker(tmp_path, lock, "remove", requested)
        assert path.read_bytes() == stored


def test_session_move_validates_target_before_creating_its_lock(tmp_path, monkeypatch):
    from gov_webui.session_store import SessionStore

    root = tmp_path / "data"
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(root))
    source = SessionStore(
        root / ".marginalia/source/sessions", writer_lock=WriterLock(root, create=True)
    )
    session = source.create("p")
    target = SessionStore(
        root / ".marginalia/target/sessions",
        writer_lock=WriterLock(tmp_path / "wrong", create=True),
    )
    before = tree(root)
    with pytest.raises(WriterLockRequired):
        source.move_to(session.id, target, "q", lambda: None)
    assert tree(root) == before
    assert not (tmp_path / "wrong").exists()


@pytest.mark.asyncio
async def test_summary_ownership_inode_needs_same_root(tmp_path, monkeypatch):
    from gov_webui.context_jobs import maintenance_lock
    from gov_webui.context_summary import ContextSummaryStore

    root = tmp_path / "data"
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(root))
    store = ContextSummaryStore(
        root / "context", writer_lock=WriterLock(tmp_path / "wrong", create=True)
    )
    with pytest.raises(WriterLockRequired):
        async with maintenance_lock(store, "session"):
            pytest.fail("wrong root admitted")
    assert not root.exists() and not (tmp_path / "wrong").exists()


def test_queue_ownership_inode_needs_same_root(tmp_path, monkeypatch):
    from gov_webui.context_jobs import MaintenanceQueue
    from gov_webui.context_summary import ContextSummaryStore, SummarySource

    root = tmp_path / "data"
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(root))
    store = ContextSummaryStore(
        root / "context", writer_lock=WriterLock(tmp_path / "wrong", create=True)
    )
    source = SummarySource(
        session_id="s",
        context_id="p",
        observed_revision=0,
        covered_message_ids=["m"],
        prefix_sha256="a" * 64,
    )
    with pytest.raises(WriterLockRequired):
        MaintenanceQueue(store, "s").enqueue(source, None, None)
    assert not root.exists() and not (tmp_path / "wrong").exists()


@pytest.mark.parametrize("family", ["generation", "session", "evidence"])
def test_acceptance_rejects_wrong_store_before_project_lock(tmp_path, monkeypatch, family):
    from gov_webui.generation_acceptance import accept_candidate
    from gov_webui.generation_store import GenerationStore
    from gov_webui.session_store import SessionStore
    from gov_webui.evidence_store import EncryptedEvidenceStore

    root = tmp_path / "data"
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(root))
    context = root / ".marginalia/contexts/p"
    lock = WriterLock(root, create=True)
    stores = {
        "generation": GenerationStore(context / "marginalia/generation.sqlite", writer_lock=lock),
        "session": SessionStore(context / "sessions", writer_lock=lock),
        "evidence": EncryptedEvidenceStore(
            context / "marginalia/evidence", tmp_path / "key", writer_lock=lock
        ),
    }
    stores[family].writer_lock = WriterLock(tmp_path / "wrong", create=True)
    before = tree(root)
    with pytest.raises(WriterLockRequired):
        accept_candidate(
            generation_store=stores["generation"],
            session_store=stores["session"],
            evidence_store=stores["evidence"],
            context_root=context,
            project_id="p",
            candidate_id="absent",
        )
    assert tree(root) == before
    assert not (tmp_path / "wrong").exists()


@pytest.mark.parametrize("name", ["writer.lock", "unsupported-writers.lock"])
@pytest.mark.parametrize("defect", ["mode", "hardlink"])
@pytest.mark.parametrize("operation", ["reader", "writer"])
def test_registry_operational_inodes_also_require_trust(tmp_path, name, defect, operation):
    lock = WriterLock(tmp_path, create=True)
    mark_unsupported_writer(tmp_path, lock, "CODE-02")
    path = tmp_path / ".marginalia" / name
    if defect == "mode":
        path.chmod(0o640)
    else:
        (tmp_path / "alias").hardlink_to(path)
    with pytest.raises(WriterLockRequired):
        if operation == "reader":
            unsupported_writer_ids(tmp_path)
        else:
            mark_unsupported_writer(tmp_path, lock, "CODE-02")
    if defect == "mode":
        assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_target_refuses_oversize_after_bounded_read(tmp_path, monkeypatch):
    from gov_webui.target_maintenance import mutate_marker

    lock = WriterLock(tmp_path, create=True)
    mutate_marker(tmp_path, lock, "create", "owner")
    path = tmp_path / ".marginalia/shared/maintenance.txt"
    path.write_bytes(b"x" * (1024 * 1024))
    identity = (path.stat().st_dev, path.stat().st_ino)
    original = os.read
    consumed = 0

    def bounded(descriptor, maximum):
        nonlocal consumed
        data = original(descriptor, maximum)
        info = os.fstat(descriptor)
        if (info.st_dev, info.st_ino) == identity:
            consumed += len(data)
        return data

    monkeypatch.setattr(os, "read", bounded)
    with pytest.raises(ValueError):
        mutate_marker(tmp_path, lock, "remove", "owner")
    assert 0 < consumed <= 65537
    assert path.stat().st_size == 1024 * 1024
