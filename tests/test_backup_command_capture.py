"""A backup captures complete retained command records before cooperative pruning."""

from __future__ import annotations

import fcntl
import os
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from gov_webui.backup_store import (
    BackupError,
    CommandLogLockTimeout,
    command_log_capture_lock,
)
from gov_webui.generation_worker import GovernedGeneration
from test_backup_store import _populated_manager


def command_fixture(tmp_path):
    manager, _ = _populated_manager(tmp_path)
    commands = (
        manager.data_root
        / ".marginalia"
        / "contexts"
        / "novel-writing"
        / "marginalia"
        / "governed-generations"
        / "gen_fixture"
        / "dispatches"
        / "dsp_fixture"
        / "commands"
    )
    commands.mkdir(parents=True)
    content = {}
    for sequence in (1, 2):
        for suffix, data in (
            ("command.json", b'{"argv":["fixture"],"returncode":0}\n'),
            ("stdout", b'{"outcome":"fixture"}\n'),
            ("stderr", b""),
        ):
            path = commands / f"{sequence:04d}-recover.{suffix}"
            path.write_bytes(data)
            content[path.name] = data
    return manager, commands, content


def test_backup_captures_exact_command_records_before_pruning(tmp_path, monkeypatch):
    manager, commands, content = command_fixture(tmp_path)
    worker = object.__new__(GovernedGeneration)
    worker.logs_dir = commands
    worker.config = SimpleNamespace(command_log_retention=1)
    trying = threading.Event()
    acquired = threading.Event()
    complete = threading.Event()
    errors = []

    def prune():
        try:
            trying.set()
            with command_log_capture_lock(commands, exclusive=True):
                acquired.set()
                worker._prune_command_logs()
        except Exception as error:
            errors.append(error)
        finally:
            complete.set()

    thread = threading.Thread(target=prune)
    original_read = manager._read_context_file

    def capture(path):
        if path.parent == commands and path.name == "0001-recover.command.json":
            probe = os.open(commands, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(probe)
            thread.start()
            assert trying.wait(1)
            assert not acquired.wait(0.03)
            assert path.exists()
        return original_read(path)

    monkeypatch.setattr(manager, "_read_context_file", capture)
    try:
        backup = Path(manager.create("default")["path"])
    finally:
        if thread.ident is not None:
            thread.join(timeout=3)
    assert complete.is_set() and acquired.is_set() and not errors
    assert len(list(commands.iterdir())) == 3
    assert manager.verify(backup)["outer_checksum_verified"]
    assert manager.restore_test(backup)["restore_tested"]
    with zipfile.ZipFile(backup) as archive:
        captured = {
            Path(name).name: archive.read(name)
            for name in archive.namelist()
            if "/commands/" in name
        }
    assert captured == content


def test_backup_command_capture_needs_no_writable_source_or_new_lock_file(tmp_path):
    manager, commands, content = command_fixture(tmp_path)
    commands.chmod(0o555)
    try:
        backup = Path(manager.create("default")["path"])
        assert manager.verify(backup)["outer_checksum_verified"]
        assert sorted(path.name for path in commands.iterdir()) == sorted(content)
    finally:
        commands.chmod(0o700)


def test_busy_command_namespace_refuses_backup_with_bounded_typed_error(tmp_path):
    manager, commands, _ = command_fixture(tmp_path)
    with command_log_capture_lock(commands, exclusive=True):
        started = time.monotonic()
        with pytest.raises(CommandLogLockTimeout):
            with command_log_capture_lock(commands, timeout_seconds=0.03):
                pytest.fail("conflicting capture was admitted")
        assert time.monotonic() - started < 0.5
    assert not list(manager.backup_root.rglob("*.zip"))
    with command_log_capture_lock(commands, timeout_seconds=0):
        pass


def test_directory_lock_is_local_to_one_dispatch(tmp_path):
    _, commands, _ = command_fixture(tmp_path)
    independent = commands.parent.parent / "dsp_other" / "commands"
    independent.mkdir(parents=True)
    with command_log_capture_lock(commands):
        with command_log_capture_lock(independent, exclusive=True, timeout_seconds=0):
            pass


def test_capture_detects_directory_pathname_replacement(tmp_path):
    _, commands, _ = command_fixture(tmp_path)
    with pytest.raises(BackupError, match="directory changed"):
        with command_log_capture_lock(commands):
            commands.rename(commands.with_name("previous-commands"))
            commands.mkdir()
    descriptor = os.open(commands, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(descriptor)


def test_backup_still_refuses_an_uncoordinated_missing_file(tmp_path, monkeypatch):
    manager, commands, _ = command_fixture(tmp_path)
    ordinary = commands.parents[5] / "ordinary.json"
    ordinary.write_text('{"kept":"required"}\n')
    original_read = manager._read_context_file

    def delete_before_read(path):
        if path == ordinary:
            path.unlink()
        return original_read(path)

    monkeypatch.setattr(manager, "_read_context_file", delete_before_read)
    with pytest.raises(FileNotFoundError):
        manager.create("default")
    assert not list(manager.backup_root.rglob("*.zip"))


def test_command_capture_does_not_hide_uncoordinated_content_mutation(tmp_path, monkeypatch):
    manager, commands, _ = command_fixture(tmp_path)
    target = commands / "0001-recover.command.json"
    original = Path.read_bytes

    def mutate(path):
        result = original(path)
        if path == target:
            before = path.stat()
            path.write_bytes(b'{"different":"source"}\n')
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 10_000))
        return result

    monkeypatch.setattr(Path, "read_bytes", mutate)
    with pytest.raises(BackupError, match="changed repeatedly"):
        manager.create("default")
    assert not list(manager.backup_root.rglob("*.zip"))
