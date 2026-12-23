# SPDX-License-Identifier: Apache-2.0
"""Cross-process lock and frozen fingerprints for one fiction project."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import stat
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from gov_webui.writer_lock import WriterLockRequired
from gov_webui.writer_placement import captured_data_root


def validate_project_lock(context_root: Path) -> None:
    """Inspect the lock entry without following existing or dangling aliases."""
    directory = context_root / "marginalia"
    root = captured_data_root(context_root)
    if root is not None and not directory.resolve().is_relative_to(root):
        raise WriterLockRequired("project lock directory is outside the captured root")
    path = directory / ".project-state.lock"
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise WriterLockRequired("project lock cannot be inspected") from exc
    if not stat.S_ISREG(metadata.st_mode):
        raise WriterLockRequired("project lock must be a regular non-symlink file")


@dataclass
class _ProjectLockOwnership:
    create: bool
    depth: int = 1


_ownership = threading.local()


@contextmanager
def project_state_lock(context_root: Path, *, create: bool = True) -> Iterator[None]:
    """Serialize canon/guidance mutation and generation acceptance.

    Creative writers acquire data-root shared ownership before project, session,
    or store-local locks. Existing store-local mutex nesting is retained; project
    state always precedes session locks. Canon and guidance writers never acquire
    a session lock. Read-only inspection uses ``create=False`` to share an
    existing lock without creating directories or changing lock metadata. A
    nested writer cannot upgrade read-only ownership.
    """
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    if not hasattr(_ownership, "owners"):
        _ownership.owners = {}
    owners = _ownership.owners
    key = (task, str(context_root.resolve()))
    ownership = owners.get(key)
    if ownership is not None:
        if create and not ownership.create:
            raise WriterLockRequired("Cannot upgrade read-only project lock to writer")
        ownership.depth += 1
        try:
            yield
        finally:
            ownership.depth -= 1
        return

    validate_project_lock(context_root)
    directory = context_root / "marginalia"
    if create:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = directory / ".project-state.lock"
    validate_project_lock(context_root)
    try:
        descriptor = os.open(
            lock_path,
            (os.O_RDWR | os.O_APPEND | os.O_CREAT if create else os.O_RDONLY)
            | os.O_CLOEXEC
            | os.O_NOFOLLOW
            | os.O_NONBLOCK,
            0o600,
        )
    except OSError as exc:
        raise WriterLockRequired("project lock cannot be opened without following aliases") from exc
    with os.fdopen(descriptor, "a+b" if create else "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise WriterLockRequired("project lock must be a regular file")
        if create:
            os.fchmod(handle.fileno(), 0o600)
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX if create else fcntl.LOCK_SH)
        owners[key] = _ProjectLockOwnership(create=create)
        try:
            yield
        finally:
            del owners[key]
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def canon_fingerprint(context_root: Path) -> str:
    path = context_root / ".governor" / "continuity" / "anchors.json"
    content = path.read_bytes() if path.exists() else b""
    from gov_webui.canon_context import read_context

    context = read_context(context_root)
    if context.enabled:
        # Preserve legacy bytes exactly for projects without optional metadata.
        return _digest(
            "marginalia.canon-fingerprint/v2",
            json.dumps(
                {
                    "anchors_sha256": hashlib.sha256(content).hexdigest(),
                    "context": context.model_dump(),
                },
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode(),
        )
    return _digest("marginalia.canon-fingerprint/v1", content)


def guidance_fingerprint(context_root: Path) -> str:
    path = context_root / "marginalia" / "project.json"
    if not path.exists():
        guidance = {
            "project_brief": "",
            "collaborator_stance": "",
            "voice_style_guidance": "",
        }
    else:
        value = json.loads(path.read_text(encoding="utf-8"))
        guidance = {
            "project_brief": value.get("project_brief", ""),
            "collaborator_stance": value.get("collaborator_stance", ""),
            "voice_style_guidance": value.get("voice_style_guidance", ""),
        }
    return _digest(
        "marginalia.guidance-fingerprint/v1",
        json.dumps(guidance, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(),
    )


def _digest(domain: str, content: bytes) -> str:
    return "sha256:" + hashlib.sha256(domain.encode("ascii") + b"\0" + content).hexdigest()
