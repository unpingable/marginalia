"""Target-side maintenance marker command; Docker caller owns no root lock."""

from __future__ import annotations

import argparse
import fcntl
import os
from pathlib import Path

from gov_webui.durable_io import fsync_directory
from gov_webui.writer_lock import WriterLock
from gov_webui.writer_placement import require_root_lock


def mutate_marker(
    data_root: Path, writer_lock: WriterLock | None, action: str, marker: str
) -> None:
    lock = require_root_lock(data_root, writer_lock)
    if action not in {"create", "remove"} or not marker or len(marker.encode()) > 65536:
        raise ValueError("invalid marker operation")
    with lock.shared():
        descriptor = os.open(
            Path(data_root) / ".marginalia/target-maintenance.lock",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(descriptor, "rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            path = Path(data_root) / ".marginalia/shared/maintenance.txt"
            if path.is_symlink():
                raise ValueError("marker must be an ordinary file")
            if action == "create":
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                fsync_directory(path.parent.parent)
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as target:
                    target.write(marker)
                    target.flush()
                    os.fsync(target.fileno())
                fsync_directory(path.parent)
            else:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
                with os.fdopen(fd, "rb") as target:
                    raw = os.read(target.fileno(), 65537)
                if len(raw) > 65536 or raw != marker.encode("utf-8"):
                    raise ValueError("maintenance marker ownership differs")
                path.unlink()
                fsync_directory(path.parent)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["create", "remove"])
    parser.add_argument("--data-root", type=Path, default=Path("/data"))
    parser.add_argument("--marker", required=True)
    args = parser.parse_args()
    mutate_marker(args.data_root, WriterLock(args.data_root, create=True), args.action, args.marker)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
