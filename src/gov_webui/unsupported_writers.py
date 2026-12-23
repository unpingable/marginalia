"""Durable, identity-only refusal evidence for arbitrary filesystem effects."""

from __future__ import annotations

import fcntl
import json
import os
import stat
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from gov_webui.durable_io import write_json_atomic
from gov_webui.writer_lock import WriterLock, WriterLockRequired
from gov_webui.writer_placement import require_root_lock

SCHEMA = "marginalia.unsupported-writers/v1"
OPERATION_IDS = frozenset({"CODE-02", "EXT-05", "EXT-06"})
RECORD = "unsupported-writers.json"
MAX_RECORD_BYTES = 65536


@contextmanager
def _directory(path: Path, *, missing_ok: bool = False):
    """Walk every ancestor through no-follow directory descriptors, without writes."""
    path = Path(path).absolute()
    descriptor = None
    absent = False
    try:
        if ".." in path.parts:
            raise WriterLockRequired("ambiguous unsupported-writer directory")
        try:
            descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            for part in path.parts[1:]:
                try:
                    child = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                        dir_fd=descriptor,
                    )
                except FileNotFoundError:
                    if not missing_ok:
                        raise
                    absent = True
                    break
                os.close(descriptor)
                descriptor = child
        except OSError as exc:
            raise WriterLockRequired("unsupported-writer ancestry cannot be trusted") from exc
        yield None if absent else descriptor
    finally:
        if descriptor is not None:
            os.close(descriptor)


@contextmanager
def _trusted_file(directory: int, name: str, *, create: bool = False):
    descriptor = None
    try:
        flags = os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        flags |= os.O_RDWR | os.O_CREAT if create else os.O_RDONLY
        try:
            descriptor = os.open(name, flags, 0o600, dir_fd=directory)
        except FileNotFoundError:
            if create:
                raise WriterLockRequired("unsupported-writer parent disappeared") from None
        except OSError as exc:
            raise WriterLockRequired("unsupported-writer file cannot be trusted") from exc
        if descriptor is not None:
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink != 1
            ):
                raise WriterLockRequired("unsupported-writer file ownership/type/mode is invalid")
        yield descriptor
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _document(descriptor: int | None) -> dict:
    if descriptor is None:
        return {"schema": SCHEMA, "operations": {}}
    try:
        raw = os.read(descriptor, MAX_RECORD_BYTES + 1)
        if len(raw) > MAX_RECORD_BYTES:
            raise ValueError("registry bound")
        value = json.loads(raw)
        if set(value) != {"schema", "operations"} or value["schema"] != SCHEMA:
            raise ValueError("registry schema")
        operations = value["operations"]
        if not isinstance(operations, dict) or not set(operations) <= OPERATION_IDS:
            raise ValueError("registry identities")
        for timestamp in operations.values():
            if not isinstance(timestamp, str) or datetime.fromisoformat(timestamp).tzinfo is None:
                raise ValueError("registry timestamp")
        return value
    except (OSError, ValueError, TypeError) as exc:
        raise WriterLockRequired("unsupported-writer registry cannot be validated") from exc


def _preflight(data_root: Path) -> dict:
    with _directory(Path(data_root) / ".marginalia", missing_ok=True) as directory:
        if directory is None:
            return {"schema": SCHEMA, "operations": {}}
        # Existing operational inodes must not be followed, repaired or aliased.
        for name in ("writer.lock", "unsupported-writers.lock"):
            with _trusted_file(directory, name):
                pass
        with _trusted_file(directory, RECORD) as descriptor:
            return _document(descriptor)


def unsupported_writer_ids(data_root: Path) -> dict[str, str]:
    return dict(_preflight(data_root)["operations"])


def _same_directory(data_root: Path, descriptor: int) -> None:
    with _directory(Path(data_root) / ".marginalia") as current:
        before, after = os.fstat(descriptor), os.fstat(current)
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise WriterLockRequired("unsupported-writer directory identity changed")


def mark_unsupported_writer(
    data_root: Path, writer_lock: WriterLock | None, operation_id: str
) -> None:
    lock = require_root_lock(data_root, writer_lock)
    if operation_id not in OPERATION_IDS:
        raise ValueError("unknown unsupported-writer operation ID")
    _preflight(data_root)
    with lock.shared(), _directory(Path(data_root)) as root:
        os.fsync(root)
        with _directory(Path(data_root) / ".marginalia") as directory:
            with _trusted_file(directory, "writer.lock") as writer:
                if writer is None:
                    raise WriterLockRequired("required writer inode disappeared")
            with _trusted_file(directory, "unsupported-writers.lock", create=True) as owner:
                fcntl.flock(owner, fcntl.LOCK_EX)
                with _trusted_file(directory, RECORD) as descriptor:
                    value = _document(descriptor)
                    if operation_id in value["operations"]:
                        # A prior replace may have succeeded without its barrier.
                        # Preserve exact bytes/timestamps/inode, but complete durability.
                        os.fsync(descriptor)
                        os.fsync(directory)
                        _same_directory(data_root, directory)
                        return
                value["operations"][operation_id] = datetime.now(timezone.utc).isoformat()
                # Anchor helper publication to the validated open parent, not a
                # pathname that could follow a replaced/symlinked ancestor.
                destination = Path("/proc/self/fd") / str(directory) / RECORD
                write_json_atomic(destination, value)
                _same_directory(data_root, directory)


def mark_configured_command(operation_id: str, *, environ=None) -> None:
    """Console/provider boundary: resolve authority once, checkpoint, then return."""
    env = os.environ if environ is None else environ
    root = Path(env.get("MARGINALIA_DATA_ROOT", "/data"))
    mark_unsupported_writer(root, WriterLock(root, create=True), operation_id)
