"""Committed WAL schema must never be mistaken for checkpointed schema."""

import sqlite3
from contextlib import closing

import pytest

from gov_webui.generation_executor import DocketDispatch, ExecutorAttemptStore
from gov_webui.generation_store import GenerationStore, GenerationTransitionError
from gov_webui.writer_lock import WriterLock, WriterLockRequired


def files(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def open_wal(path):
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA wal_autocheckpoint=0")
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return connection


def test_committed_attempt_column_drop_requires_ownership_and_migrates_effective_schema(tmp_path):
    lock = WriterLock(tmp_path, create=True)
    path = tmp_path / "attempt.sqlite"
    attempts = ExecutorAttemptStore(path, writer_lock=lock)
    dispatch = DocketDispatch(
        attempt="sha256:" + "a" * 64,
        marker="sha256:" + "b" * 64,
        work_schema="marginalia.generation-dispatch/v1",
        work="sha256:" + "c" * 64,
        subject="sha256:" + "d" * 64,
        scope="sha256:" + "e" * 64,
    )
    attempts.reserve(dispatch)
    with closing(open_wal(path)) as keeper:
        keeper.execute("ALTER TABLE executor_attempt DROP COLUMN exact_event_stream")
        before = files(tmp_path)
        assert before["attempt.sqlite-wal"]
        with pytest.raises(WriterLockRequired):
            ExecutorAttemptStore(path)
        assert files(tmp_path) == before
        reopened = ExecutorAttemptStore(path, writer_lock=lock)
        assert reopened._schema_current()
        assert "exact_event_stream" in {
            row[1] for row in keeper.execute("PRAGMA table_info(executor_attempt)")
        }
        assert reopened.provider_custody(dispatch) == (None, None, None, None)


@pytest.mark.parametrize("injected", [False, True])
def test_future_generation_version_in_committed_wal_refuses_without_changing_bytes(
    tmp_path, injected
):
    lock = WriterLock(tmp_path, create=True)
    path = tmp_path / "generation.sqlite"
    GenerationStore(path, writer_lock=lock)
    with closing(open_wal(path)) as keeper:
        keeper.execute("PRAGMA user_version=99")
        before = files(tmp_path)
        with pytest.raises((WriterLockRequired, GenerationTransitionError)):
            GenerationStore(path, writer_lock=lock if injected else None)
        assert files(tmp_path) == before
        assert keeper.execute("PRAGMA user_version").fetchone()[0] == 99


@pytest.mark.parametrize("version", [5, 6])
def test_supported_generation_wal_versions_are_read_or_migrated_with_injection(tmp_path, version):
    lock = WriterLock(tmp_path, create=True)
    path = tmp_path / "generation.sqlite"
    GenerationStore(path, writer_lock=lock)
    with closing(open_wal(path)) as keeper:
        keeper.execute(f"PRAGMA user_version={version}")
        before = files(tmp_path)
        if version == 5:
            with pytest.raises(WriterLockRequired):
                GenerationStore(path)
        else:
            GenerationStore(path)
        assert files(tmp_path) == before
        reopened = GenerationStore(path, writer_lock=lock)
        assert reopened._schema_current()
        if version == 6:
            assert files(tmp_path) == before
        assert keeper.execute("PRAGMA user_version").fetchone()[0] == 6
        assert reopened.list_requests() == []


@pytest.mark.parametrize("store_type", [GenerationStore, ExecutorAttemptStore])
def test_checkpointed_schema_construction_needs_no_root_state_or_file_changes(tmp_path, store_type):
    lock = WriterLock(tmp_path, create=True)
    path = tmp_path / "store.sqlite"
    store_type(path, writer_lock=lock)
    lock.path.unlink()
    lock.path.parent.rmdir()
    before = files(tmp_path)
    store_type(path)
    assert files(tmp_path) == before
    assert not lock.path.parent.exists()


@pytest.mark.parametrize("injected", [False, True])
def test_unreadable_wal_snapshot_refuses_without_original_mutation(tmp_path, monkeypatch, injected):
    from gov_webui import generation_schema

    lock = WriterLock(tmp_path, create=True)
    path = tmp_path / "generation.sqlite"
    GenerationStore(path, writer_lock=lock)
    with closing(open_wal(path)) as keeper:
        keeper.execute("PRAGMA user_version=99")
        before = files(tmp_path)
        staging = []

        def cannot_copy(source, target):
            staging.append(target.parent)
            raise OSError("fixture snapshot read failure")

        monkeypatch.setattr(generation_schema.shutil, "copyfile", cannot_copy)
        with pytest.raises(WriterLockRequired, match="cannot establish effective"):
            GenerationStore(path, writer_lock=lock if injected else None)
        assert files(tmp_path) == before
        assert staging and all(not directory.exists() for directory in staging)


def test_wal_change_during_snapshot_refuses_even_when_copied_schema_is_current(
    tmp_path, monkeypatch
):
    from gov_webui import generation_schema

    lock = WriterLock(tmp_path, create=True)
    path = tmp_path / "generation.sqlite"
    GenerationStore(path, writer_lock=lock)
    with closing(open_wal(path)) as keeper:
        keeper.execute("PRAGMA user_version=6")
        copyfile = generation_schema.shutil.copyfile
        after_external_commit = []
        staging = []

        def changing_copy(source, target):
            result = copyfile(source, target)
            staging.append(target.parent)
            if source.name.endswith("-wal"):
                # The copied WAL says current; original custody now says future.
                keeper.execute("PRAGMA user_version=99")
                after_external_commit.append(files(tmp_path))
            return result

        monkeypatch.setattr(generation_schema.shutil, "copyfile", changing_copy)
        with pytest.raises(WriterLockRequired, match="changed during snapshot"):
            GenerationStore(path)
        assert files(tmp_path) == after_external_commit[-1]
        assert all(not directory.exists() for directory in staging)


def migrate_in_child(kind, path, root, ready, done):
    ready.set()
    store_type = GenerationStore if kind == "generation" else ExecutorAttemptStore
    store_type(path, writer_lock=WriterLock(root, create=False))
    done.set()


@pytest.mark.parametrize("kind", ["generation", "attempt"])
def test_committed_wal_migration_waits_for_root_ownership(kind, tmp_path):
    import multiprocessing as mp

    lock = WriterLock(tmp_path, create=True)
    path = tmp_path / "store.sqlite"
    store_type = GenerationStore if kind == "generation" else ExecutorAttemptStore
    store_type(path, writer_lock=lock)
    ctx = mp.get_context("spawn")
    ready, done = ctx.Event(), ctx.Event()
    process = ctx.Process(target=migrate_in_child, args=(kind, path, tmp_path, ready, done))
    with closing(open_wal(path)) as keeper:
        if kind == "generation":
            keeper.execute("PRAGMA user_version=5")
        else:
            keeper.execute("ALTER TABLE executor_attempt DROP COLUMN exact_event_stream")
        before = files(tmp_path)
        try:
            with lock.exclusive():
                process.start()
                assert ready.wait(10)
                assert not done.wait(0.2)
                assert files(tmp_path) == before
            with lock.shared():
                assert done.wait(10)
            process.join(10)
            assert process.exitcode == 0
            assert store_type(path, writer_lock=lock)._schema_current()
        finally:
            if process.is_alive():
                process.kill()
                process.join()


def test_equal_size_wal_reuse_with_equal_metadata_still_refuses(tmp_path, monkeypatch):
    from gov_webui import generation_schema

    lock = WriterLock(tmp_path, create=True)
    path = tmp_path / "generation.sqlite"
    GenerationStore(path, writer_lock=lock)
    with closing(open_wal(path)) as keeper:
        keeper.execute("PRAGMA user_version=6")
        wal = path.with_name(path.name + "-wal")
        wal_size = wal.stat().st_size
        copyfile = generation_schema.shutil.copyfile
        expected = []
        # Model equal inode/size/timestamps across a rapid WAL reset/reuse.
        monkeypatch.setattr(generation_schema, "_metadata", lambda stat: (1, 1, stat.st_size, 1, 1))

        def reuse_wal(source, target):
            result = copyfile(source, target)
            if source.name.endswith("-wal"):
                keeper.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                keeper.execute("PRAGMA user_version=99")
                assert wal.stat().st_size == wal_size
                expected.append(files(tmp_path))
            return result

        monkeypatch.setattr(generation_schema.shutil, "copyfile", reuse_wal)
        with pytest.raises(WriterLockRequired, match="changed during snapshot"):
            GenerationStore(path)
        assert files(tmp_path) == expected[-1]


def test_private_copy_must_match_source_content_before_schema_query(tmp_path, monkeypatch):
    from gov_webui import generation_schema

    lock = WriterLock(tmp_path, create=True)
    path = tmp_path / "generation.sqlite"
    GenerationStore(path, writer_lock=lock)
    with closing(open_wal(path)) as keeper:
        keeper.execute("PRAGMA user_version=99")
        before = files(tmp_path)
        copyfile = generation_schema.shutil.copyfile
        staging = []

        def substitute_private_copy(source, target):
            result = copyfile(source, target)
            staging.append(target.parent)
            if source.name.endswith("-wal"):
                # A valid but different private schema must not be trusted just
                # because the source metadata and bytes stayed stable.
                with closing(
                    sqlite3.connect(target.parent / "state.sqlite", isolation_level=None)
                ) as copy:
                    copy.execute("PRAGMA user_version=6")
            return result

        monkeypatch.setattr(generation_schema.shutil, "copyfile", substitute_private_copy)
        with pytest.raises(WriterLockRequired, match="snapshot content differs"):
            GenerationStore(path)
        assert files(tmp_path) == before
        assert all(not directory.exists() for directory in staging)
