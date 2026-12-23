"""Non-mutating effective-schema inspection for generation SQLite stores."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile

from gov_webui.sqlite_connection import ScopedConnection
from gov_webui.writer_lock import WriterLockRequired


def _metadata(stat):
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _identity(path: Path, *, wal: bool = False):
    try:
        with path.open("rb") as source:
            before = _metadata(os.fstat(source.fileno()))
            # Read-only clients can create/remove empty or header-only WALs.
            # With no frames these do not change the effective schema.
            if wal and before[2] <= 32:
                return None
            digest = hashlib.file_digest(source, "sha256").digest()
            if _metadata(os.fstat(source.fileno())) != before:
                raise WriterLockRequired("generation schema changed during source read")
            return before + (digest,)
    except FileNotFoundError:
        return None


def _wal_identity(path: Path):
    return _identity(path, wal=True)


@contextmanager
def schema_connection(path: Path):
    """Inspect committed WAL schema without touching source DB/WAL/SHM bytes.

    SQLite mode=ro can write shared-memory read marks or create sidecars. When
    WAL exists, let SQLite validate/replay a private DB+WAL copy instead. Never
    copy SHM: the private connection must rebuild its own WAL index. Refuse a
    source whose identity or content changes during copying/inspection rather than guessing its
    schema. No-WAL inspection uses immutable only while that state stays stable.
    A later migration still rechecks schema in its locked SQL transaction.
    """
    path = path.resolve()
    wal = path.with_name(path.name + "-wal")
    try:
        before = (_identity(path), _wal_identity(wal))
        if before[0] is None:
            raise WriterLockRequired("generation schema source disappeared")
        if before[1] is not None and before[1][2]:
            with tempfile.TemporaryDirectory(prefix="marginalia-schema-") as directory:
                target = Path(directory) / "state.sqlite"
                shutil.copyfile(path, target)
                copied_wal = target.with_name(target.name + "-wal")
                shutil.copyfile(wal, copied_wal)
                copies = (_identity(target), _identity(copied_wal))
                if any(copy is None for copy in copies) or tuple(copy[-1] for copy in copies) != (
                    before[0][-1],
                    before[1][-1],
                ):
                    raise WriterLockRequired(
                        "generation schema snapshot content differs from source"
                    )
                if (_identity(path), _wal_identity(wal)) != before:
                    raise WriterLockRequired("generation schema changed during snapshot")
                with sqlite3.connect(
                    target.as_uri() + "?mode=ro", uri=True, factory=ScopedConnection
                ) as connection:
                    yield connection
        else:
            with sqlite3.connect(
                path.as_uri() + "?mode=ro&immutable=1", uri=True, factory=ScopedConnection
            ) as connection:
                yield connection
        if (_identity(path), _wal_identity(wal)) != before:
            raise WriterLockRequired("generation schema changed during inspection")
    except (OSError, sqlite3.DatabaseError) as cause:
        raise WriterLockRequired("cannot establish effective generation schema") from cause
