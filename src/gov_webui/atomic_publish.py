# SPDX-License-Identifier: Apache-2.0
"""One exclusive Linux pathname transition, without a temporary inode alias."""

from __future__ import annotations

import ctypes
import errno
import os
from pathlib import Path


def rename_no_replace(
    temporary: str,
    path: Path | str,
    *,
    src_dir_fd: int | None = None,
    dst_dir_fd: int | None = None,
):
    """Publish a flushed same-filesystem file; never replace existing evidence.

    renameat2(RENAME_NOREPLACE) either moves the temporary pathname atomically or
    refuses. The caller must fsync the destination directory before acknowledging
    durability. Unsupported hosts/filesystems refuse; no overwriting fallback.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise OSError(errno.ENOSYS, "exclusive atomic publication unavailable")
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if (
        rename(
            -100 if src_dir_fd is None else src_dir_fd,
            os.fsencode(temporary),
            -100 if dst_dir_fd is None else dst_dir_fd,
            os.fsencode(path),
            1,
        )
        != 0
    ):
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            raise FileExistsError(code, "immutable destination exists", str(path))
        raise OSError(code, "exclusive atomic publication refused", str(path))
