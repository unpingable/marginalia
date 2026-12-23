"""Bounded kernel coordination for writers and coherent data-root capture."""

import asyncio
import errno
import fcntl
import math
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Iterator

from gov_webui.state_layout import application_root


class WriterLockRequired(RuntimeError):
    """The required lock is unavailable or an unsafe upgrade was requested."""


class WriterLockTimeout(WriterLockRequired):
    """Compatible kernel ownership could not be obtained before the deadline."""


@dataclass
class _Ownership:
    mode: int
    depth: int = 1


class WriterLock:
    def __init__(self, data_root: Path, *, create: bool, timeout_seconds: float = 10.0):
        if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
            raise ValueError("timeout_seconds must be finite and nonnegative")
        self.path = application_root(Path(data_root)) / "writer.lock"
        self.create = create
        self.timeout_seconds = timeout_seconds
        self._state = threading.local()

    def shared(self):
        return self._acquire(fcntl.LOCK_SH)

    def exclusive(self, *, create: bool | None = None):
        return self._acquire(fcntl.LOCK_EX, create=create)

    @contextmanager
    def _acquire(self, operation: int, create: bool | None = None) -> Iterator[None]:
        create = self.create if create is None else create
        try:
            task = asyncio.current_task()
        except RuntimeError:  # Synchronous callers have no running event loop.
            task = None
        if not hasattr(self._state, "owners"):
            self._state.owners = {}
        owners = self._state.owners
        ownership = owners.get(task)
        if ownership is not None:
            if ownership.mode == fcntl.LOCK_SH and operation == fcntl.LOCK_EX:
                raise WriterLockRequired("Cannot upgrade shared writer lock to exclusive")
            ownership.depth += 1
            try:
                yield
            finally:
                ownership.depth -= 1
            return
        try:
            if create:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            flags = os.O_CLOEXEC | (os.O_RDWR | os.O_CREAT if create else os.O_RDONLY)
            fd = os.open(self.path, flags, 0o600)
        except OSError as cause:
            raise WriterLockRequired(f"Cannot open required lock {self.path}") from cause
        with os.fdopen(fd, "rb", closefd=True) as handle:
            if create:
                os.fchmod(handle.fileno(), 0o600)
            deadline = time.monotonic() + self.timeout_seconds
            while True:
                try:
                    fcntl.flock(handle.fileno(), operation | fcntl.LOCK_NB)
                    break
                except OSError as cause:
                    if cause.errno not in (errno.EAGAIN, errno.EACCES, errno.EINTR):
                        raise WriterLockRequired("Kernel writer locking unavailable") from cause
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise WriterLockTimeout(f"Timed out acquiring {self.path}") from cause
                    time.sleep(min(0.01, remaining))
            # Task objects are identities, not inherited context values. A child
            # task on this thread must obtain its own descriptor and kernel lock.
            owners[task] = _Ownership(operation)
            try:
                yield
            finally:
                del owners[task]
                # Closing this outer acquisition's descriptor releases kernel ownership.


def store_writer_lock(store) -> WriterLock:
    """Validate all declared captured destinations before opening any lock inode."""
    from gov_webui.writer_placement import validate_captured_lock

    lock = store.writer_lock
    if lock is None:
        raise WriterLockRequired(f"{type(store).__name__} requires writer_lock")
    attributes = getattr(store, "writer_path_attributes", ())
    if not attributes:
        raise WriterLockRequired("writer destination binding required")
    for attribute in attributes:
        validate_captured_lock(Path(getattr(store, attribute)), lock)
    return lock


@contextmanager
def writer_scope(store):
    """Same-root validation precedes ownership, then repeats before mutation."""
    with store_writer_lock(store).shared():
        store_writer_lock(store)
        yield


def writer_transaction(method):
    """Require exact captured-root ownership outside every store/local lock."""

    @wraps(method)
    def locked(self, *args, **kwargs):
        with writer_scope(self):
            return method(self, *args, **kwargs)

    return locked
