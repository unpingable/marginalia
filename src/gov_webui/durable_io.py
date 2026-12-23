"""Durable file publication primitives; callers own transaction coordination."""

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any


class PublicationUncertainError(OSError):
    """Publication may have occurred; reload rather than blindly rolling back."""

    def __init__(self, path: Path, cause: BaseException):
        self.path = Path(path)
        self.cause = cause
        super().__init__(f"Publication of {path} is uncertain: {cause}")


def fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish(path: Path, text: str, mode: int, *, immutable: bool) -> None:
    path = Path(path)
    if mode & ~0o700:
        raise ValueError("Publication permissions must be owner-only")
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    possible_publication = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        possible_publication = True
        if immutable:
            try:
                os.link(temporary, path)
            except FileExistsError:
                possible_publication = False
                if path.read_bytes() != text.encode("utf-8"):
                    raise FileExistsError(f"Immutable content conflict: {path}") from None
                # A retry must complete the durability barrier even for identical bytes.
                possible_publication = True
        else:
            os.replace(temporary, path)
        fsync_directory(path.parent)
    except BaseException as cause:
        if possible_publication:
            raise PublicationUncertainError(path, cause) from cause
        raise
    finally:
        pending_error = sys.exception()
        # Only our unique staging name is disposable; never remove the destination.
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        except OSError as cleanup_error:
            # A cleanup failure must not hide the publication outcome.
            if pending_error is not None:
                pending_error.add_note(f"Staging cleanup also failed: {cleanup_error}")
            elif possible_publication:
                raise PublicationUncertainError(path, cleanup_error) from cleanup_error
            else:
                raise


def write_text_atomic(path: Path, text: str, *, mode: int = 0o600) -> None:
    _publish(path, text, mode, immutable=False)


def write_json_atomic(path: Path, value: Any) -> None:
    write_text_atomic(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def create_immutable_text(path: Path, text: str) -> None:
    _publish(path, text, 0o600, immutable=True)
