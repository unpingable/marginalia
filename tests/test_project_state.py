# SPDX-License-Identifier: Apache-2.0
"""Cross-process project mutation lock tests."""

from __future__ import annotations

import fcntl
import multiprocessing
import queue
from pathlib import Path

import os
import pytest

from gov_webui.project_state import project_state_lock
from gov_webui.writer_lock import WriterLockRequired


def _acquire(context_root: str, events) -> None:
    with project_state_lock(Path(context_root)):
        events.put("acquired")


def test_project_lock_excludes_another_process(tmp_path: Path) -> None:
    context = multiprocessing.get_context("spawn")
    events = context.Queue()
    with project_state_lock(tmp_path):
        child = context.Process(target=_acquire, args=(str(tmp_path), events))
        child.start()
        try:
            events.get(timeout=0.25)
        except queue.Empty:
            pass
        else:
            raise AssertionError("second process entered the project mutation lock")
    assert events.get(timeout=5) == "acquired"
    child.join(timeout=5)
    assert child.exitcode == 0


@pytest.mark.parametrize("existing", [False, True])
def test_ordinary_project_lock_creation_and_reopen(tmp_path, existing):
    path = tmp_path / "marginalia/.project-state.lock"
    if existing:
        path.parent.mkdir()
        path.write_bytes(b"retained lock bytes")
        path.chmod(0o644)
    with project_state_lock(tmp_path):
        assert path.is_file()
        assert path.stat().st_mode & 0o777 == 0o600
        inode = path.stat().st_ino
    with project_state_lock(tmp_path):
        assert path.stat().st_ino == inode
        assert path.read_bytes() == (b"retained lock bytes" if existing else b"")


def test_project_lock_no_follow_open_refuses_alias_swapped_after_validation(tmp_path, monkeypatch):
    from gov_webui import project_state

    context = tmp_path / "project"
    directory = context / "marginalia"
    directory.mkdir(parents=True)
    path = directory / ".project-state.lock"
    target = tmp_path / "external"
    target.write_bytes(b"retained")
    target.chmod(0o644)
    original_open = os.open
    attempted = []

    def swap_then_open(candidate, flags, *args, **kwargs):
        if Path(candidate) == path:
            path.symlink_to(target)
            attempted.append(True)
        return original_open(candidate, flags, *args, **kwargs)

    monkeypatch.setattr(project_state.os, "open", swap_then_open)
    with pytest.raises(WriterLockRequired):
        with project_state_lock(context):
            pytest.fail("aliased project lock admitted")
    assert attempted == [True]
    assert target.read_bytes() == b"retained"
    assert target.stat().st_mode & 0o777 == 0o644


def test_project_lock_is_reentrant_for_nested_mutation(tmp_path):
    with project_state_lock(tmp_path):
        with project_state_lock(tmp_path):
            assert (tmp_path / "marginalia" / ".project-state.lock").is_file()


def _probe_conflicting_lock(context_root: str, exclusive: bool, events) -> None:
    descriptor = os.open(Path(context_root) / "marginalia" / ".project-state.lock", os.O_RDWR)
    with os.fdopen(descriptor, "rb") as handle:
        operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(handle.fileno(), operation | fcntl.LOCK_NB)
        except BlockingIOError:
            events.put("blocked")
        else:
            events.put("acquired")


@pytest.mark.parametrize("held_create,probe_exclusive", [(False, True), (True, False)])
def test_project_lock_excludes_conflicting_process(tmp_path: Path, held_create, probe_exclusive):
    context = multiprocessing.get_context("spawn")
    events = context.Queue()
    with project_state_lock(tmp_path):
        pass
    with project_state_lock(tmp_path, create=held_create):
        child = context.Process(
            target=_probe_conflicting_lock,
            args=(str(tmp_path), probe_exclusive, events),
        )
        child.start()
        try:
            assert events.get(timeout=5) == "blocked"
        finally:
            child.join(timeout=5)
            if child.is_alive():
                child.terminate()
                child.join(timeout=5)
        assert child.exitcode == 0


def test_read_only_project_lock_rejects_nested_writer_upgrade(tmp_path: Path) -> None:
    with project_state_lock(tmp_path):
        pass
    with project_state_lock(tmp_path, create=False):
        with pytest.raises(WriterLockRequired):
            with project_state_lock(tmp_path):
                pytest.fail("read-only project ownership admitted a writer upgrade")


def test_writer_project_lock_admits_nested_read_only_inspection(tmp_path: Path) -> None:
    with project_state_lock(tmp_path):
        with project_state_lock(tmp_path, create=False):
            assert (tmp_path / "marginalia" / ".project-state.lock").is_file()
