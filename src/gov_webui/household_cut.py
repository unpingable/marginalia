# Campaign-only fixed copied-state helper. Not enrolled or executable by policy.
"""No-follow exact current-cut and derivative checks; stdout is content-free.

Only the admitted helper mounts /live-data and /live-native readonly. It mounts
operator-owned /custody writable. Copy receipts bind full path/type/content,
mode, UID/GID, link count and symlink meaning. Device/inode and atime/ctime are
local allocation identities, not exported durable state. No raw narrative is
written to a log. Copies remain separately protected household custody.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import time
from contextlib import closing
from pathlib import Path

from gov_webui.writer_placement import reject_captured_paths


class CutRefusal(RuntimeError):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return "sha256:" + hashlib.sha256(canonical(value)).hexdigest()


def stable(s):
    return (
        s.st_dev,
        s.st_ino,
        s.st_mode,
        s.st_uid,
        s.st_gid,
        s.st_nlink,
        s.st_size,
        s.st_mtime_ns,
        s.st_ctime_ns,
    )


def root_fd(root):
    root = Path(root)
    if not root.is_absolute() or ".." in root.parts:
        raise CutRefusal("fixed custody path invalid")
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in root.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def inventory(root, *, maximum_bytes, maximum_nodes=200000, deadline=None):
    """Read every ordinary node once, with bounded immutable file captures.

    Symlinks are hashed without following; only the two known legacy /data links
    are admitted. No cross-device nodes or regular-file hard links are accepted.
    A second whole-tree capture after effects verifies the complete result.
    """
    deadline = time.monotonic() + 120 if deadline is None else deadline
    fd = root_fd(root)
    dev = os.fstat(fd).st_dev
    state = {
        "nodes": 0,
        "logical_bytes": 0,
        "allocated_bytes": 0,
        "regular_files": 0,
        "directories": 0,
        "symlinks": 0,
    }
    records = []
    schemas = []
    layout = []

    def bounded():
        if time.monotonic() > deadline or state["nodes"] > maximum_nodes:
            raise CutRefusal("current-cut census exceeds bound")
        if state["logical_bytes"] > maximum_bytes:
            raise CutRefusal("current-cut bytes exceed admitted bound")

    def walk(directory, relative):
        before = os.fstat(directory)
        if before.st_dev != dev:
            raise CutRefusal("current cut crossed filesystem")
        state["nodes"] += 1
        state["directories"] += 1
        state["allocated_bytes"] += before.st_blocks * 512
        row = [
            relative,
            "directory",
            stat.S_IMODE(before.st_mode),
            before.st_uid,
            before.st_gid,
            before.st_nlink,
        ]
        records.append(row)
        bounded()
        for name in sorted(os.listdir(directory)):
            if name in {".", ".."} or "/" in name:
                raise CutRefusal("current-cut pathname invalid")
            rel = relative + "/" + name if relative else name
            s = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if s.st_dev != dev:
                raise CutRefusal("current cut crossed filesystem")
            if stat.S_ISDIR(s.st_mode):
                child = os.open(
                    name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                )
                try:
                    if stable(os.fstat(child)) != stable(s):
                        raise CutRefusal("current-cut directory replaced")
                    walk(child, rel)
                finally:
                    os.close(child)
            elif stat.S_ISREG(s.st_mode):
                if s.st_nlink != 1:
                    raise CutRefusal("current-cut regular-file links unsupported")
                state["nodes"] += 1
                state["regular_files"] += 1
                state["logical_bytes"] += s.st_size
                state["allocated_bytes"] += s.st_blocks * 512
                bounded()
                f = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
                try:
                    if stable(os.fstat(f)) != stable(s):
                        raise CutRefusal("current-cut file replaced")
                    h = hashlib.sha256()
                    count = 0
                    while block := os.read(f, 1048576):
                        bounded()
                        count += len(block)
                        if count > s.st_size:
                            raise CutRefusal("current-cut file grew")
                        h.update(block)
                    if count != s.st_size or stable(os.fstat(f)) != stable(s):
                        raise CutRefusal("current-cut file changed")
                finally:
                    os.close(f)
                records.append(
                    [
                        rel,
                        "file",
                        stat.S_IMODE(s.st_mode),
                        s.st_uid,
                        s.st_gid,
                        s.st_nlink,
                        s.st_size,
                        h.hexdigest(),
                    ]
                )
                if name == "state-layout.json":
                    layout.append([rel, h.hexdigest()])
                # Main-file schema reads are immutable (never SHM writes), bounded and use the already
                # bound /proc/self/fd directory. No missing database is created. Full bytes include WAL/SHM; this main-file schema digest alone makes no WAL schema claim.
                if name.endswith((".sqlite", ".db")):
                    bound = Path(f"/proc/self/fd/{directory}") / name
                    with closing(
                        sqlite3.connect(
                            bound.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=2
                        )
                    ) as c:
                        c.execute("PRAGMA query_only=ON")
                        schema = c.execute(
                            "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name,tbl_name,sql"
                        ).fetchall()
                        schemas.append(
                            [
                                rel,
                                c.execute("PRAGMA application_id").fetchone()[0],
                                c.execute("PRAGMA user_version").fetchone()[0],
                                schema,
                            ]
                        )
                if stable(os.stat(name, dir_fd=directory, follow_symlinks=False)) != stable(s):
                    raise CutRefusal("current-cut pathname changed")
            elif stat.S_ISLNK(s.st_mode):
                target = os.readlink(name, dir_fd=directory)
                allowed = {
                    ".governor": "/data/.marginalia/contexts",
                    "marginalia": "/data/.marginalia/shared",
                }
                if rel not in allowed or target not in {
                    allowed[rel],
                    allowed[rel].removeprefix("/data/"),
                }:
                    raise CutRefusal("current-cut symlink meaning not fixed layout")
                state["nodes"] += 1
                state["symlinks"] += 1
                state["allocated_bytes"] += s.st_blocks * 512
                records.append(
                    [
                        rel,
                        "symlink",
                        stat.S_IMODE(s.st_mode),
                        s.st_uid,
                        s.st_gid,
                        s.st_nlink,
                        target,
                    ]
                )
                layout.append([rel, target])
                if stable(os.stat(name, dir_fd=directory, follow_symlinks=False)) != stable(s):
                    raise CutRefusal("current-cut symlink changed")
            else:
                raise CutRefusal("current-cut special node unsupported")
        after = os.fstat(directory)
        if stable(before) != stable(after):
            raise CutRefusal("current-cut directory changed")

    try:
        walk(fd, "")
    finally:
        os.close(fd)
    return {
        "schema": "marginalia.protected-tree-census/v1",
        **state,
        "tree_sha256": digest(records),
        "sqlite_schema_sha256": digest(schemas),
        "layout_sha256": digest(layout),
    }


def _clone(source, destination, *, maximum_bytes, maximum_nodes=200000):
    reject_captured_paths(destination)
    """Single original copy, preserving modes/owners and fixed symlink meaning.

    Destination must not exist. No recovery path invokes this function again.
    Caller independently proves source writers retired before opening it.
    """
    source = Path(source)
    destination = Path(destination)
    before = inventory(source, maximum_bytes=maximum_bytes, maximum_nodes=maximum_nodes)
    parent = root_fd(destination.parent)
    src = root_fd(source)
    target = None
    try:
        os.mkdir(destination.name, mode=0o700, dir_fd=parent)
        target = os.open(
            destination.name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=parent,
        )
        copied = 0

        def copy(sfd, dfd):
            nonlocal copied
            sroot = os.fstat(sfd)
            for name in sorted(os.listdir(sfd)):
                s = os.stat(name, dir_fd=sfd, follow_symlinks=False)
                if stat.S_ISDIR(s.st_mode):
                    os.mkdir(name, mode=0o700, dir_fd=dfd)
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=sfd)
                    other = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dfd)
                    try:
                        copy(child, other)
                    finally:
                        os.close(child)
                        os.close(other)
                elif stat.S_ISREG(s.st_mode) and s.st_nlink == 1:
                    f = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=sfd)
                    g = os.open(
                        name,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o600,
                        dir_fd=dfd,
                    )
                    try:
                        if stable(os.fstat(f)) != stable(s):
                            raise CutRefusal("copy original replaced")
                        while block := os.read(f, 1048576):
                            copied += len(block)
                            if copied > maximum_bytes:
                                raise CutRefusal("copy exceeded admitted byte bound")
                            view = memoryview(block)
                            while view:
                                view = view[os.write(g, view) :]
                        if stable(os.fstat(f)) != stable(s):
                            raise CutRefusal("copy original changed")
                        os.fchown(g, s.st_uid, s.st_gid)
                        os.fchmod(g, stat.S_IMODE(s.st_mode))
                        os.fsync(g)
                    finally:
                        os.close(f)
                        os.close(g)
                elif stat.S_ISLNK(s.st_mode):
                    os.symlink(os.readlink(name, dir_fd=sfd), name, dir_fd=dfd)
                    os.chown(name, s.st_uid, s.st_gid, dir_fd=dfd, follow_symlinks=False)
                else:
                    raise CutRefusal("copy source node unsupported")
            os.fchown(dfd, sroot.st_uid, sroot.st_gid)
            os.fchmod(dfd, stat.S_IMODE(sroot.st_mode))
            os.fsync(dfd)

        copy(src, target)
        os.fsync(parent)
    finally:
        if target is not None:
            os.close(target)
        os.close(src)
        os.close(parent)
    after_source = inventory(source, maximum_bytes=maximum_bytes, maximum_nodes=maximum_nodes)
    after_copy = inventory(destination, maximum_bytes=maximum_bytes, maximum_nodes=maximum_nodes)
    if before != after_source or before != after_copy:
        # allocated byte counts may legitimately differ between filesystems.
        meaningful = {
            "tree_sha256",
            "sqlite_schema_sha256",
            "layout_sha256",
            "nodes",
            "logical_bytes",
        }
        if any(before[k] != after_source[k] or before[k] != after_copy[k] for k in meaningful):
            raise CutRefusal("copy changed current durable state")
    return after_copy


def capture_current_cut(app, native, custody, *, maximum_bytes):
    """Fixed original cut + two app derivatives. No live operation is CLI default."""
    custody = Path(custody)
    reject_captured_paths(custody)
    s = custody.lstat()
    if not stat.S_ISDIR(s.st_mode) or stat.S_IMODE(s.st_mode) != 0o700 or s.st_uid != os.getuid():
        raise CutRefusal("protected cut root not owner-only custody")
    if any(custody.iterdir()):
        raise CutRefusal("original current-cut custody already used")
    precheck_initialized(app)
    app_before = inventory(app, maximum_bytes=maximum_bytes)
    native_before = inventory(native, maximum_bytes=maximum_bytes)
    # A per-file rounding bound plus directories is safer than aggregate byte
    # sums for the observed 71k small files. Storage admission remains external.
    ceiling = 3 * (
        app_before["logical_bytes"]
        + app_before["regular_files"] * 4096
        + app_before["directories"] * 4096
        + app_before["symlinks"] * 4096
    )
    ceiling += (
        native_before["logical_bytes"]
        + native_before["regular_files"] * 4096
        + native_before["directories"] * 4096
    )
    if ceiling > maximum_bytes:
        raise CutRefusal("three copied states exceed named storage allocation")
    current = _clone(app, custody / "current", maximum_bytes=maximum_bytes)
    native_cut = _clone(native, custody / "native", maximum_bytes=maximum_bytes)
    candidate = _clone(custody / "current", custody / "candidate", maximum_bytes=maximum_bytes)
    predecessor = _clone(custody / "current", custody / "predecessor", maximum_bytes=maximum_bytes)
    app_after = inventory(app, maximum_bytes=maximum_bytes)
    native_after = inventory(native, maximum_bytes=maximum_bytes)
    for copy in (current, candidate, predecessor):
        if any(
            copy[k] != app_before[k] or app_after[k] != app_before[k]
            for k in (
                "tree_sha256",
                "sqlite_schema_sha256",
                "layout_sha256",
                "nodes",
                "logical_bytes",
            )
        ):
            raise CutRefusal("app current-cut correspondence changed")
    if (
        native_before["tree_sha256"] != native_after["tree_sha256"]
        or native_cut["tree_sha256"] != native_before["tree_sha256"]
    ):
        raise CutRefusal("native current-cut correspondence changed")
    return {
        "schema": "marginalia.household-current-cut/v1",
        "app": app_before,
        "native": native_before,
        "candidate": candidate,
        "predecessor": predecessor,
        "allocated_upper_reference_bytes": ceiling,
        "complete_durable_correspondence": True,
    }


def _json_at(root, relative, maximum=16777216):
    """Single-link fixed record read; callers never log its narrative fields."""
    parts = Path(relative).parts
    parent = root_fd(root)
    fd = None
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
        s = os.fstat(fd)
        if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or s.st_size > maximum:
            raise CutRefusal("fixed current metadata record invalid")
        raw = b""
        while block := os.read(fd, min(65536, maximum + 1 - len(raw))):
            raw += block
        if len(raw) > maximum or stable(s) != stable(os.fstat(fd)):
            raise CutRefusal("fixed current metadata record changed")

        def unique(pairs):
            d = {}
            for key, value in pairs:
                if key in d:
                    raise CutRefusal("duplicate fixed metadata field")
                d[key] = value
            return d

        return json.loads(raw, object_pairs_hook=unique)
    finally:
        if fd is not None:
            os.close(fd)
        os.close(parent)


def precheck_initialized(root):
    """Refuse the actual initializer's known write triggers before invoking it."""
    root = Path(root)
    marker = _json_at(root, ".marginalia/state-layout.json", 65536)
    if not isinstance(marker, dict) or marker.get("schema") != "marginalia.state-layout/v1":
        raise CutRefusal("current layout is not initialized")
    expected = {
        "contexts": "/data/.marginalia/contexts",
        "shared": "/data/.marginalia/shared",
        "legacy_context_link": "/data/.governor",
        "legacy_shared_link": "/data/marginalia",
    }
    if any(marker.get(k) != v for k, v in expected.items()):
        raise CutRefusal("current initialized layout paths differ")
    fd = root_fd(root / ".marginalia")
    try:
        if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
            raise CutRefusal("current application root mode would change")
        for name in ("contexts", "shared"):
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(child)
    finally:
        os.close(fd)
    library = _json_at(root, ".marginalia/shared/library.json")
    if (
        not isinstance(library, dict)
        or type(library.get("schema_version")) is not int
        or library["schema_version"] != 2
    ):
        raise CutRefusal("current library needs unsupported material migration")
    shared = root_fd(root / ".marginalia/shared")
    try:
        if any(
            name.endswith(".pending.json") and "migration" in name for name in os.listdir(shared)
        ):
            raise CutRefusal("current library pending migration must be resolved separately")
    finally:
        os.close(shared)
    # Both legacy names must be links to the current layout; the initializer may
    # create a missing link even when its ready result is True.
    for name, target in (
        (".governor", "/data/.marginalia/contexts"),
        ("marginalia", "/data/.marginalia/shared"),
    ):
        fd = root_fd(root)
        try:
            s = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISLNK(s.st_mode) or os.readlink(name, dir_fd=fd) not in {
                target,
                target.removeprefix("/data/"),
            }:
                raise CutRefusal("current legacy layout link is not initialized")
        finally:
            os.close(fd)
    return {
        "schema": "marginalia.initialized-state-precheck/v1",
        "library_schema": 2,
        "layout_schema": "marginalia.state-layout/v1",
        "pending_migration_absent": True,
    }


def initialize_derivative(root, *, maximum_bytes, context_id, run=None):
    """Actual fixed constructors only on an admitted derivative mounted /data.

    run is a trusted unit substitution; installed helper always subprocess.run.
    The post-capture, not the ready flag, decides no-op correspondence.
    """
    import subprocess

    if str(root) != "/data" and run is None:
        raise CutRefusal("initializer requires derivative mounted at fixed /data")
    if (
        not isinstance(context_id, str)
        or not context_id
        or len(context_id) > 128
        or any(
            c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
            for c in context_id
        )
    ):
        raise CutRefusal("fixed operator context invalid")
    before = inventory(root, maximum_bytes=maximum_bytes)
    precheck = precheck_initialized(root)
    run = subprocess.run if run is None else run
    schemas = {
        "library": 2,
        "creative_project": 1,
        "artifact_index": 1,
        "manuscript": 1,
        "canon_review": 1,
        "snapshot_index": 1,
        "workspace_backup": 1,
        "context_policy": 1,
        "context_summary": 1,
    }
    selected = []
    for argv, bound in [
        (
            [
                "/usr/local/bin/python",
                "-m",
                "gov_webui.state_layout",
                "migrate",
                "--data-root",
                "/data",
            ],
            30,
        ),
        (
            [
                "/usr/local/bin/python",
                "-m",
                "gov_webui.ops",
                "--data-root",
                "/data",
                "--context-id",
                context_id,
                "preflight",
            ],
            60,
        ),
    ]:
        result = run(
            argv,
            capture_output=True,
            timeout=bound,
            check=False,
            env={
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "PYTHONDONTWRITEBYTECODE": "1",
                "MARGINALIA_DATA_ROOT": "/data",
            },
        )
        if result.returncode or len(result.stdout) > 1048576 or result.stderr:
            raise CutRefusal("fixed derivative initialization refused")
        try:
            body = json.loads(result.stdout)
        except (ValueError, TypeError):
            raise CutRefusal("fixed derivative initialization response invalid") from None
        if not isinstance(body, dict) or body.get("ready") is not True:
            raise CutRefusal("fixed derivative initialization not ready")
        if argv[2] == "gov_webui.ops":
            if (
                body.get("migration_required") is not False
                or body.get("migration_applied") is not False
                or body.get("schemas") != schemas
            ):
                raise CutRefusal("fixed derivative schema/migration differs")
        selected.append(
            {
                "argv_sha256": digest(argv),
                "output_sha256": "sha256:" + hashlib.sha256(result.stdout).hexdigest(),
                "ready": True,
            }
        )
    after = inventory(root, maximum_bytes=maximum_bytes)
    for key in (
        "tree_sha256",
        "sqlite_schema_sha256",
        "layout_sha256",
        "nodes",
        "logical_bytes",
    ):
        if before[key] != after[key]:
            raise CutRefusal("initializer changed durable derivative state")
    return {
        "schema": "marginalia.derivative-initialization/v1",
        "precheck": precheck,
        "before": before,
        "after": after,
        "constructors": selected,
        "no_durable_change": True,
    }


def input_inventory(root, *, maximum_bytes):
    """Exact frozen input identities, no GenerationStore constructor or writes.

    SQL mode=ro reads existing WAL while helper's source mount is readonly.
    A complete transaction per DB retains all logical request inputs regardless
    of status, so completion during fencing does not erase submitted custody.
    No raw request or household identity is exposed outside this private hash.
    """
    contexts = Path(root) / ".marginalia/contexts"
    d = root_fd(contexts)
    total = 0
    count = 0
    h = hashlib.sha256()
    databases = 0
    snapshots = []
    try:
        for name in sorted(os.listdir(d)):
            s = os.stat(name, dir_fd=d, follow_symlinks=False)
            if not stat.S_ISDIR(s.st_mode):
                raise CutRefusal("context root contains unexpected node")
            cfd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=d)
            try:
                try:
                    mfd = os.open(
                        "marginalia",
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=cfd,
                    )
                except FileNotFoundError:
                    continue
                try:
                    try:
                        info = os.stat("generation.sqlite", dir_fd=mfd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise CutRefusal("generation input store identity invalid")
                    import tempfile

                    # SQLite may need writable auxiliary files even for mode=ro.
                    # Never query the readonly source mount or ignore its WAL.
                    # Each exact whole fileset is copied into bounded helper-only
                    # tmpfs, then its original identities/bytes are rechecked.
                    with tempfile.TemporaryDirectory(
                        prefix="marginalia-sqlite-", dir="/tmp"
                    ) as temporary:
                        path, snapshot = sqlite_snapshot(
                            mfd,
                            "generation.sqlite",
                            Path(temporary),
                            maximum_bytes=12582912,
                        )
                        with closing(
                            sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
                        ) as c:
                            c.execute("PRAGMA query_only=ON")
                            c.execute("BEGIN")
                            for row in c.execute(
                                "SELECT id,project_id,session_id,client_request_id,request_json FROM logical_request ORDER BY id"
                            ):
                                raw = canonical([name, *row])
                                total += len(raw)
                                count += 1
                                if total > maximum_bytes or count > 200000:
                                    raise CutRefusal("generation input inventory bound exceeded")
                                h.update(str(len(raw)).encode() + b":" + raw)
                            databases += 1
                        snapshots.append(snapshot)
                finally:
                    os.close(mfd)
            finally:
                os.close(cfd)
    finally:
        os.close(d)
    return {
        "schema": "marginalia.frozen-input-custody/v1",
        "input_custody_sha256": "sha256:" + h.hexdigest(),
        "requests": count,
        "databases": databases,
        "source_snapshot_sha256": digest(snapshots),
    }


def sqlite_snapshot(directory, database, destination, *, maximum_bytes):
    """Coherent DB+WAL+SHM copied once; source mount remains untouched.

    File set, FD/path identities, sizes, timestamps and exact bytes must be
    unchanged across the copy. Source may be active; any changing whole set
    refuses rather than declaring a guessed SQLite snapshot. Writable helper
    tmpfs contains the copied auxiliaries; mode=ro query includes the WAL.
    """
    if database not in {"generation.sqlite", "providerd.db"}:
        raise CutRefusal("fixed SQLite database name invalid")
    reject_captured_paths(destination)
    names = [database]
    for suffix in ("-wal", "-shm"):
        try:
            os.stat(database + suffix, dir_fd=directory, follow_symlinks=False)
            names.append(database + suffix)
        except FileNotFoundError:
            pass
    before = {name: os.stat(name, dir_fd=directory, follow_symlinks=False) for name in names}
    if (
        any(not stat.S_ISREG(v.st_mode) or v.st_nlink != 1 for v in before.values())
        or sum(v.st_size for v in before.values()) > maximum_bytes
    ):
        raise CutRefusal("input whole SQLite fileset exceeds bound or ordinary-file law")
    hashes = {}
    for name in names:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
        out = os.open(
            Path(destination) / name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        try:
            if stable(os.fstat(fd)) != stable(before[name]):
                raise CutRefusal("input SQLite source replaced")
            h = hashlib.sha256()
            count = 0
            while block := os.read(fd, 1048576):
                count += len(block)
                if count > before[name].st_size:
                    raise CutRefusal("input SQLite source grew")
                h.update(block)
                view = memoryview(block)
                while view:
                    view = view[os.write(out, view) :]
            if count != before[name].st_size or stable(os.fstat(fd)) != stable(before[name]):
                raise CutRefusal("input SQLite source changed")
            hashes[name] = h.hexdigest()
            os.fsync(out)
        finally:
            os.close(fd)
            os.close(out)
    after_names = [database] + [
        database + s for s in ("-wal", "-shm") if _exists_at(directory, database + s)
    ]
    if names != after_names:
        raise CutRefusal("input SQLite auxiliary fileset changed")
    for name in names:
        if stable(os.stat(name, dir_fd=directory, follow_symlinks=False)) != stable(before[name]):
            raise CutRefusal("input SQLite source metadata changed")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
        try:
            h = hashlib.sha256()
            count = 0
            while block := os.read(fd, 1048576):
                count += len(block)
                if count > before[name].st_size:
                    raise CutRefusal("input SQLite source grew during check")
                h.update(block)
            if (
                count != before[name].st_size
                or h.hexdigest() != hashes[name]
                or stable(os.fstat(fd)) != stable(before[name])
            ):
                raise CutRefusal("input SQLite source bytes changed")
        finally:
            os.close(fd)
        if stable(os.stat(name, dir_fd=directory, follow_symlinks=False)) != stable(before[name]):
            raise CutRefusal("SQLite pathname changed during final check")
    if names != [database] + [
        database + s for s in ("-wal", "-shm") if _exists_at(directory, database + s)
    ]:
        raise CutRefusal("SQLite fileset changed during final check")
    return Path(destination) / database, {
        "schema": "marginalia.sqlite-whole-fileset/v1",
        "file_hashes": hashes,
        "source_file_count": len(names),
        "copied_bytes": sum(v.st_size for v in before.values()),
        "source_database_dev": before[database].st_dev,
        "source_database_inode": before[database].st_ino,
        "original_identity_sha256": digest({k: list(stable(v)) for k, v in before.items()}),
        "source_bytes_unchanged": True,
    }


def _exists_at(directory, name):
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False
