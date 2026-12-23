"""Explicit generation custody writer boundaries."""

from pathlib import Path

import pytest

from gov_webui.generation_store import GenerationStore
from gov_webui.generation_executor import ExecutorAttemptStore
from gov_webui.evidence_store import EncryptedEvidenceStore
from gov_webui.writer_lock import WriterLock, WriterLockRequired


def tree(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("kind", ["generation", "attempt", "evidence"])
def test_bootstrap_requires_explicit_lock_before_mutation(kind, tmp_path):
    before = tree(tmp_path)
    with pytest.raises(WriterLockRequired):
        make_store(kind, tmp_path)
    assert tree(tmp_path) == before
    assert list(tmp_path.iterdir()) == []


def make_store(kind, root, **kwargs):
    if kind == "generation":
        return GenerationStore(root / "state" / "generation.sqlite", **kwargs)
    if kind == "attempt":
        return ExecutorAttemptStore(root / "state" / "attempt.sqlite", **kwargs)
    return EncryptedEvidenceStore(root / "evidence", root / "key.json", **kwargs)


@pytest.mark.parametrize("kind", ["generation", "attempt"])
def test_existing_reads_do_not_create_coordination_state(kind, tmp_path):
    lock = WriterLock(tmp_path, create=True)
    make_store(kind, tmp_path, writer_lock=lock)
    lock.path.unlink()
    lock.path.parent.rmdir()
    before_open = tree(tmp_path)
    store = make_store(kind, tmp_path)
    assert tree(tmp_path) == before_open
    if kind == "generation":
        assert store.list_requests() == []
        operation = lambda: store.set_dispatch_enabled("p", True)
    else:
        assert store.state("missing") is None
        operation = lambda: store.begin(None)
    assert not lock.path.parent.exists()
    before = tree(tmp_path)
    with pytest.raises(WriterLockRequired):
        operation()
    assert tree(tmp_path) == before


def publish(kind, store):
    if kind == "generation":
        return store.create_request(
            client_request_id="client",
            project_id="p",
            session_id="s",
            expected_revision=0,
            canon_fingerprint="sha256:canon",
            guidance_fingerprint="sha256:guidance",
            original_model="writer",
            original_route="provider",
            request={"messages": []},
        )
    if kind == "attempt":
        from gov_webui.generation_executor import DocketDispatch

        return store.reserve(
            DocketDispatch(
                attempt="sha256:" + "a" * 64,
                marker="sha256:" + "d" * 64,
                work_schema="marginalia.generation-dispatch/v1",
                work="sha256:" + "e" * 64,
                subject="sha256:" + "b" * 64,
                scope="sha256:" + "c" * 64,
            )
        )
    return store.write(
        {"content": "private"}, logical_request_id="g", dispatch_id="d", docket_attempt="a"
    )


def spawned_publish(kind, root, ready, done):
    store = make_store(kind, root, writer_lock=WriterLock(root, create=True))
    ready.set()
    publish(kind, store)
    done.set()


@pytest.mark.parametrize("kind", ["generation", "attempt", "evidence"])
def test_spawned_mutation_waits_for_exclusive_but_composes_with_shared(kind, tmp_path):
    import multiprocessing as mp
    from gov_webui.evidence_store import create_keyring

    lock = WriterLock(tmp_path, create=True)
    make_store(kind, tmp_path, writer_lock=lock)
    if kind == "evidence":
        create_keyring(tmp_path / "key.json", key_id="test", key=b"k" * 32)
    ctx = mp.get_context("spawn")
    ready, done = ctx.Event(), ctx.Event()
    process = ctx.Process(target=spawned_publish, args=(kind, tmp_path, ready, done))
    before = tree(tmp_path)
    try:
        with lock.exclusive():
            process.start()
            assert ready.wait(10)
            assert not done.wait(0.2)
            if kind == "generation":
                assert make_store(kind, tmp_path).list_requests() == []
            elif kind == "attempt":
                assert make_store(kind, tmp_path).state("sha256:" + "a" * 64) is None
            else:
                assert tree(tmp_path) == before
        # Models parent native coordinator ownership plus child store ownership.
        with lock.shared():
            assert done.wait(10)
        process.join(10)
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.kill()
            process.join()


@pytest.mark.parametrize(
    "filename,cls,method",
    [
        ("generation_store.py", "GenerationStore", "record_candidate"),
        ("generation_executor.py", "ExecutorAttemptStore", "stage_evidence"),
        ("evidence_store.py", "EncryptedEvidenceStore", "purge_expired"),
    ],
)
def test_inventory_rejects_removed_generation_writer_wrapper(tmp_path, filename, cls, method):
    import subprocess
    import sys

    source = tmp_path / "src/gov_webui" / filename
    source.parent.mkdir(parents=True)
    source.write_text(f"class {cls}:\n    def {method}(self):\n        return None\n")
    matrix = tmp_path / "matrix.md"
    matrix.write_text(
        "| operation | entry point | state | validation/publication | lock | recovery | "
        "compatibility | evidence | census owners |\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "tools/audit_writers.py",
            "--root",
            str(tmp_path),
            "--matrix",
            str(matrix),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, result.stdout
    assert f"UNLOCKED src/gov_webui/{filename}:{cls}.{method}" in result.stdout


def refresh_readiness(config, discovered, return_discovery, done):
    from gov_webui import generation_worker as worker

    class LocalGateway:
        def __init__(self, *args, **kwargs):
            pass

        def endpoint_readiness(self):
            discovered.set()
            assert return_discovery.wait(10)
            return {"fixture": {"status": "ready"}}

    worker.AgProviderGateway = LocalGateway
    worker.refresh_provider_readiness(config)
    done.set()


def test_readiness_discovery_is_unlocked_and_publication_waits(tmp_path):
    import multiprocessing as mp
    from dataclasses import replace
    from test_generation_worker import _worker_config

    config = replace(
        _worker_config(tmp_path, tmp_path / "contexts"),
        data_root=tmp_path,
        readiness_path=tmp_path / "shared/readiness.json",
    )
    ctx = mp.get_context("spawn")
    discovered, return_discovery, done = ctx.Event(), ctx.Event(), ctx.Event()
    process = ctx.Process(
        target=refresh_readiness, args=(config, discovered, return_discovery, done)
    )
    try:
        with WriterLock(tmp_path, create=True).exclusive():
            process.start()
            assert discovered.wait(10), "discovery was blocked by root ownership"
            return_discovery.set()
            assert not done.wait(0.2)
            assert not config.readiness_path.parent.exists()
        assert done.wait(10)
        process.join(10)
        assert process.exitcode == 0
        assert config.readiness_path.is_file()
        assert not list(config.readiness_path.parent.glob("*.tmp"))
    finally:
        return_discovery.set()
        if process.is_alive():
            process.kill()
            process.join()


@pytest.mark.parametrize("kind", ["generation", "attempt", "evidence"])
def test_existing_uninjected_mutation_refuses_before_validation_or_bytes(kind, tmp_path):
    locked = make_store(kind, tmp_path, writer_lock=WriterLock(tmp_path, create=True))
    unlocked = make_store(kind, tmp_path)
    before = tree(tmp_path)
    with pytest.raises(WriterLockRequired):
        publish(kind, unlocked)
    assert tree(tmp_path) == before


def test_inventory_rejects_removed_acceptance_wrapper(tmp_path):
    import subprocess
    import sys

    source = tmp_path / "src/gov_webui/generation_acceptance.py"
    source.parent.mkdir(parents=True)
    source.write_text("def accept_candidate(**kwargs):\n    return None\n")
    matrix = tmp_path / "matrix.md"
    matrix.write_text(
        "| operation | entry point | state | validation/publication | lock | recovery | "
        "compatibility | evidence | census owners |\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "tools/audit_writers.py",
            "--root",
            str(tmp_path),
            "--matrix",
            str(matrix),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, result.stdout
    assert "UNLOCKED src/gov_webui/generation_acceptance.py:accept_candidate" in result.stdout


@pytest.mark.parametrize("kind", ["generation", "attempt"])
def test_migration_without_injection_preserves_existing_bytes(kind, tmp_path):
    import sqlite3

    store = make_store(kind, tmp_path, writer_lock=WriterLock(tmp_path, create=True))
    with sqlite3.connect(store.path) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        if kind == "generation":
            connection.execute("PRAGMA user_version=5")
        else:
            connection.execute("ALTER TABLE executor_attempt DROP COLUMN exact_event_stream")
    before = tree(tmp_path)
    with pytest.raises(WriterLockRequired):
        make_store(kind, tmp_path)
    assert tree(tmp_path) == before
    reopened = make_store(kind, tmp_path, writer_lock=WriterLock(tmp_path, create=True))
    assert reopened._schema_current()


def test_existing_constructor_schema_probe_creates_no_wal_files(tmp_path):
    lock = WriterLock(tmp_path, create=True)
    for kind in ("generation", "attempt"):
        store = make_store(kind, tmp_path, writer_lock=lock)
        assert not store.path.with_name(store.path.name + "-wal").exists()
        before = tree(tmp_path)
        make_store(kind, tmp_path)
        assert tree(tmp_path) == before
