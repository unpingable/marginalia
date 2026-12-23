"""Validate explicit local authority and refuse captured external placements."""

from __future__ import annotations

import os
from pathlib import Path

from gov_webui.writer_lock import WriterLock, WriterLockRequired


def require_root_lock(data_root: Path, writer_lock: WriterLock | None) -> WriterLock:
    if (Path(data_root) / ".marginalia").is_symlink():
        raise WriterLockRequired("application root cannot be a symlink")
    if (
        writer_lock is None
        or writer_lock.path.is_symlink()
        or writer_lock.path.resolve() != (Path(data_root) / ".marginalia/writer.lock").resolve()
    ):
        raise WriterLockRequired("explicit lock for the same data root required")
    return writer_lock


def reject_captured_paths(*paths: Path) -> None:
    """External execution is allowed only outside the configured captured root.

    Resolve aliases before comparison; also refuse explicit application namespaces
    even when a standalone operator command has a different configured root.
    """
    root = Path(os.environ.get("MARGINALIA_DATA_ROOT", "/data")).resolve()
    for path in paths:
        resolved = Path(path).resolve()
        if (
            resolved.is_relative_to(root)
            or root.is_relative_to(resolved)
            or ".marginalia" in resolved.parts
        ):
            raise WriterLockRequired("external writer placement overlaps captured state")


def captured_data_root(path: Path) -> Path | None:
    resolved = Path(path).resolve()
    configured = Path(os.environ.get("MARGINALIA_DATA_ROOT", "/data")).resolve()
    if resolved.is_relative_to(configured):
        return configured
    for parent in (resolved, *resolved.parents):
        if parent.name == ".marginalia":
            return parent.parent
    return None


def conditional_writer(path: Path, writer_lock: WriterLock | None):
    """A known local checkpoint may coordinate a captured placement explicitly."""
    from contextlib import nullcontext

    root = captured_data_root(path)
    return nullcontext() if root is None else require_root_lock(root, writer_lock).shared()


def validate_captured_lock(path: Path, writer_lock: WriterLock | None) -> None:
    root = captured_data_root(path)
    if root is not None:
        require_root_lock(root, writer_lock)


def require_path_lock(path: Path, writer_lock: WriterLock | None) -> WriterLock:
    """Require explicit authority covering the actual publication destination."""
    if writer_lock is None:
        raise WriterLockRequired("explicit destination writer lock required")
    root = writer_lock.path.parent.parent
    # Replace/create operate in the parent, even when a leaf symlink resolves
    # back into the authorized root. Validate these destinations independently.
    for destination in (Path(path).parent, Path(path)):
        if not destination.resolve().is_relative_to(root.resolve()):
            raise WriterLockRequired("writer destination is outside the authorized root")
        validate_captured_lock(destination, writer_lock)
    return require_root_lock(root, writer_lock)
