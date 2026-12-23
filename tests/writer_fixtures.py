"""Explicit temporary-root coordination for generation test writers."""

from pathlib import Path
import os
from gov_webui.writer_lock import WriterLock


def generation_writer_lock(path, *, create=True, timeout_seconds=10.0):
    path = Path(path).resolve()
    # Native executor fixtures receive the coordinator's configured root.
    configured = os.environ.get("MARGINALIA_DATA_ROOT")
    if configured and path.is_relative_to(Path(configured)):
        return WriterLock(Path(configured), create=create, timeout_seconds=timeout_seconds)
    for parent in (path, *path.parents):
        if parent.name == ".marginalia":
            return WriterLock(parent.parent, create=create, timeout_seconds=timeout_seconds)
    for parent in path.parents:
        if parent.name == "contexts":
            return WriterLock(parent.parent, create=create, timeout_seconds=timeout_seconds)
    for parent in path.parents:
        if parent.name.startswith("test_"):
            return WriterLock(parent, create=create, timeout_seconds=timeout_seconds)
    return WriterLock(path.parent, create=create, timeout_seconds=timeout_seconds)
