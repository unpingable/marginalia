import asyncio
import multiprocessing
import os
import stat
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from gov_webui.writer_lock import WriterLock, WriterLockRequired, WriterLockTimeout


def hold(root, mode, ready, release):
    with getattr(WriterLock(root, create=True), mode)():
        ready.set()
        release.wait(15)


@pytest.mark.parametrize(
    "held,wanted,admitted",
    [
        ("shared", "exclusive", False),
        ("exclusive", "shared", False),
        ("exclusive", "exclusive", False),
        ("shared", "shared", True),
    ],
)
def test_spawn_contention(tmp_path, held, wanted, admitted):
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    process = ctx.Process(target=hold, args=(tmp_path, held, ready, release))
    process.start()
    try:
        assert ready.wait(10)
        lock = WriterLock(tmp_path, create=False, timeout_seconds=0.1)
        if admitted:
            with getattr(lock, wanted)():
                pass
        else:
            with pytest.raises(WriterLockTimeout):
                with getattr(lock, wanted)():
                    pass
    finally:
        release.set()
        process.join(10)
        if process.is_alive():
            process.kill()
            process.join()
    assert process.exitcode == 0


def test_process_death(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    process = ctx.Process(target=hold, args=(tmp_path, "exclusive", ready, release))
    process.start()
    try:
        assert ready.wait(10)
    finally:
        process.terminate()
        process.join(10)
    with WriterLock(tmp_path, create=False, timeout_seconds=0.5).exclusive():
        pass


def test_nesting_and_thread_isolation(tmp_path):
    lock = WriterLock(tmp_path, create=True, timeout_seconds=0.05)
    with lock.shared():
        with lock.shared():
            pass
        with pytest.raises(WriterLockRequired):
            with lock.exclusive():
                pass
    with lock.exclusive():
        with lock.shared(), lock.exclusive():
            pass
        with ThreadPoolExecutor(1) as pool:

            def contend():
                with pytest.raises(WriterLockTimeout):
                    with lock.shared():
                        pass

            pool.submit(contend).result()
    with lock.exclusive():
        pass


def test_missing_read_only_and_permissions(tmp_path, monkeypatch):
    root = tmp_path / "absent"
    with pytest.raises(WriterLockRequired):
        with WriterLock(root, create=False).shared():
            pass
    assert not root.exists()
    with WriterLock(tmp_path, create=True).exclusive():
        pass
    path = tmp_path / ".marginalia" / "writer.lock"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    real_open = os.open

    def read_only(path, flags, *args, **kwargs):
        assert not flags & (os.O_CREAT | os.O_WRONLY | os.O_RDWR)
        fd = real_open(path, flags, *args, **kwargs)
        assert not os.get_inheritable(fd)
        return fd

    monkeypatch.setattr(os, "open", read_only)
    with WriterLock(tmp_path, create=False).shared():
        pass


def test_body_exception_releases_lock(tmp_path):
    lock = WriterLock(tmp_path, create=True, timeout_seconds=0)
    with pytest.raises(ValueError):
        with lock.exclusive():
            raise ValueError("body")
    with WriterLock(tmp_path, create=False, timeout_seconds=0).exclusive():
        pass


def test_unsupported_kernel_lock_fails_closed(tmp_path, monkeypatch):
    import errno
    import fcntl

    def unsupported(*args):
        raise OSError(errno.ENOSYS, "unsupported")

    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "flock", unsupported)
        with pytest.raises(WriterLockRequired):
            with WriterLock(tmp_path, create=True).shared():
                pass
    with WriterLock(tmp_path, create=False, timeout_seconds=0).exclusive():
        pass


@pytest.mark.parametrize("timeout", [-1, float("inf"), float("nan")])
def test_timeout_must_be_bounded(tmp_path, timeout):
    with pytest.raises(ValueError):
        WriterLock(tmp_path, create=True, timeout_seconds=timeout)


def test_missing_inode_in_existing_directory(tmp_path):
    directory = tmp_path / ".marginalia"
    directory.mkdir()
    with pytest.raises(WriterLockRequired):
        with WriterLock(tmp_path, create=False, timeout_seconds=0).exclusive():
            pass
    assert not list(directory.iterdir())


def test_shared_thread_can_join_shared_owner(tmp_path):
    lock = WriterLock(tmp_path, create=True, timeout_seconds=0)

    def join():
        with lock.shared():
            return True

    with lock.shared(), ThreadPoolExecutor(1) as pool:
        assert pool.submit(join).result()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "held,wanted",
    [
        ("exclusive", "shared"),
        ("exclusive", "exclusive"),
        ("shared", "exclusive"),
    ],
)
@pytest.mark.parametrize("child", [False, True], ids=["unrelated", "child"])
async def test_async_tasks_cannot_inherit_ownership(tmp_path, held, wanted, child):
    lock = WriterLock(tmp_path, create=True, timeout_seconds=0.03)
    ready = asyncio.Event()

    async def contend():
        await asyncio.wait_for(ready.wait(), 1)
        started = time.monotonic()
        with pytest.raises(WriterLockTimeout):
            with getattr(lock, wanted)():
                pass
        assert time.monotonic() - started < 1

    # Unrelated tasks exist before acquisition; children are created while held.
    task = None if child else asyncio.create_task(contend())
    try:
        with getattr(lock, held)():
            if child:
                task = asyncio.create_task(contend())
            ready.set()
            await asyncio.wait_for(task, 2)
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    # A clean acquisition still owns a real kernel lock after the failed contender.
    with lock.exclusive():
        with pytest.raises(WriterLockTimeout):
            with WriterLock(tmp_path, create=False, timeout_seconds=0).shared():
                pass


@pytest.mark.asyncio
async def test_async_shared_owners_exit_independently(tmp_path):
    lock = WriterLock(tmp_path, create=True, timeout_seconds=0.03)
    joined, release = asyncio.Event(), asyncio.Event()

    async def overlapping_owner():
        with lock.shared():
            joined.set()
            await asyncio.wait_for(release.wait(), 2)

    task = None
    try:
        with lock.shared():
            task = asyncio.create_task(overlapping_owner())
            await asyncio.wait_for(joined.wait(), 1)
        # The first owner exits while the second remains protected. Its descriptor
        # must not have been the second owner's only kernel lock.
        with pytest.raises(WriterLockTimeout):
            with WriterLock(tmp_path, create=False, timeout_seconds=0.03).exclusive():
                pass
    finally:
        release.set()
        if task is not None:
            await asyncio.wait_for(task, 2)
    # Exercise the same instance after both exits, proving no poisoned negative
    # nesting depth can bypass an independent exclusive owner.
    with WriterLock(tmp_path, create=False, timeout_seconds=0).exclusive():
        with pytest.raises(WriterLockTimeout):
            with lock.shared():
                pass
    with lock.exclusive():
        with pytest.raises(WriterLockTimeout):
            with WriterLock(tmp_path, create=False, timeout_seconds=0).shared():
                pass


@pytest.mark.asyncio
async def test_async_same_task_nesting_preserves_exclusion(tmp_path):
    lock = WriterLock(tmp_path, create=True, timeout_seconds=0)
    with lock.exclusive():
        with lock.shared(), lock.exclusive():
            with pytest.raises(WriterLockTimeout):
                with WriterLock(tmp_path, create=False, timeout_seconds=0).shared():
                    pass
    with lock.shared(), lock.shared():
        with pytest.raises(WriterLockRequired):
            with lock.exclusive():
                pass
