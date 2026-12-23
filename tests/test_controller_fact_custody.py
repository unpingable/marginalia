"""External controller facts: real process custody and immutable publication."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from gov_webui.backup_store import WorkspaceBackupManager
from gov_webui.library_store import LibraryStore
from gov_webui.writer_lock import WriterLock, WriterLockRequired
from gov_webui.remediation_controllers import ControllerRefusal, install, install_bytes


def fingerprint(root):
    return {
        str(path.relative_to(root)): (
            path.lstat().st_mode,
            os.readlink(path) if path.is_symlink() else None,
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None,
        )
        for path in (root, *root.rglob("*"))
    }


@pytest.mark.parametrize("entry", ["install_bytes", "install"])
@pytest.mark.parametrize("layout", ["directory_alias", "substitution", "external"])
def test_controller_publication_stays_external_under_exclusive_owner(tmp_path, entry, layout):
    root = tmp_path / "data"
    lock = WriterLock(root, create=True)
    library = LibraryStore(
        root / ".marginalia/shared/library.json", default_context_id="project", writer_lock=lock
    )
    captured_parent = root / ".marginalia/contexts/project/marginalia"
    captured_parent.mkdir(parents=True)
    external_parent = tmp_path / "recovery"
    external_parent.mkdir()
    if layout == "directory_alias":
        external_target = tmp_path / "original-external-fact.json"
        external_target.write_bytes(b"fixture original external value")
        (captured_parent / "fact.json").symlink_to(external_target)
        external_parent.rmdir()
        external_parent.symlink_to(captured_parent, target_is_directory=True)
    program = r"""
import json, os, sys, tempfile
from pathlib import Path
from gov_webui.remediation_controllers import install_bytes, install
root, parent, captured = map(Path, sys.argv[1:4])
layout, entry = sys.argv[4:]
observations = {"captured_staging": False, "substituted": False}
mkdir, mkstemp, opened = Path.mkdir, tempfile.mkstemp, os.open
if layout == "substitution":
    def swap_after_admission(path, *args, **kwargs):
        result = mkdir(path, *args, **kwargs)
        if path == parent and not observations["substituted"]:
            parent.rename(parent.with_name("retained-external-parent"))
            parent.symlink_to(captured, target_is_directory=True)
            observations["substituted"] = True
        return result
    Path.mkdir = swap_after_admission
    def swap_after_parent_open(path, flags, *args, **kwargs):
        descriptor = opened(path, flags, *args, **kwargs)
        if flags & os.O_DIRECTORY and not observations["substituted"]:
            candidate = Path(path)
            if not candidate.is_absolute() and kwargs.get("dir_fd") is not None:
                candidate = Path("/proc/self/fd") / str(kwargs["dir_fd"]) / candidate
            if candidate.resolve() == parent:
                parent.rename(parent.with_name("retained-external-parent"))
                parent.symlink_to(captured, target_is_directory=True)
                observations["substituted"] = True
        return descriptor
    os.open = swap_after_parent_open
# Observe actual staging; do not replace kernel publication or introduce writes.
def observe_staging(*args, **kwargs):
    result = mkstemp(*args, **kwargs)
    observations["captured_staging"] |= Path(result[1]).resolve().is_relative_to(root)
    return result
tempfile.mkstemp = observe_staging
try:
    if entry == "install_bytes":
        install_bytes(parent / "fact.json", b'{"fixture":"disposable controller fact"}\n')
    else:
        install(parent / "fact.json", {"fixture": "disposable controller fact"})
except Exception as error:
    observations["error_type"] = type(error).__name__
    print(json.dumps(observations, sort_keys=True))
    raise SystemExit(1)
print(json.dumps(observations, sort_keys=True))
"""
    with lock.exclusive():
        before = fingerprint(root)
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                program,
                str(root),
                str(external_parent),
                str(captured_parent),
                layout,
                entry,
            ],
            env={**os.environ, "MARGINALIA_DATA_ROOT": str(root)},
            text=True,
            capture_output=True,
            timeout=10,
        )
        after = fingerprint(root)
        observations = json.loads(result.stdout)
        if layout == "substitution" and result.returncode == 0:
            fact = captured_parent / "fact.json"
            assert fact.is_file() and not fact.is_symlink()
            manager = WorkspaceBackupManager(
                data_root=root, backup_root=tmp_path / "backups", default_context_id="project"
            )
            entries = manager._collect(library.snapshot().default_workspace_id)
            assert "payload/contexts/project/marginalia/fact.json" in entries
            observations["published_in_actual_capture"] = True
        if layout == "substitution":
            assert observations["substituted"] is True
        if layout == "external":
            assert result.returncode == 0
            assert (
                external_parent / "fact.json"
            ).read_bytes() == b'{"fixture":"disposable controller fact"}\n'
            assert (external_parent / "fact.json").stat().st_mode & 0o777 == 0o600
            assert observations["captured_staging"] is False
            assert after == before
        else:
            assert result.returncode != 0, (
                f"{entry} published a captured controller fact under exclusive ownership: {observations}"
            )
            assert observations["captured_staging"] is False, (
                "external-only helper staged bytes inside captured publication directory"
            )
            assert after == before, "controller publication changed the captured tree"


@pytest.mark.parametrize("mode", [0o600, 0o700, 0o644])
def test_external_fact_modes_hash_and_identical_retry_do_not_create_staging(
    tmp_path, monkeypatch, mode
):
    import stat
    import tempfile

    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    fact = root / "fact"
    content = b"disposable fact\0\xff\n"
    assert install_bytes(fact, content, mode=mode) == hashlib.sha256(content).hexdigest()
    assert fact.read_bytes() == content
    assert stat.S_IMODE(fact.stat().st_mode) == mode
    assert fact.stat().st_nlink == 1
    assert list(root.iterdir()) == [fact]
    os.utime(fact, ns=(946684800000000000, fact.stat().st_mtime_ns))
    original = fact.stat()
    opened = os.open
    synced = []
    fsync = os.fsync

    def no_creation(path, flags, *args, **kwargs):
        assert not flags & (os.O_CREAT | os.O_TRUNC)
        assert flags & os.O_TMPFILE != os.O_TMPFILE
        return opened(path, flags, *args, **kwargs)

    def sync_existing(fd):
        synced.append((os.fstat(fd).st_ino, stat.S_ISDIR(os.fstat(fd).st_mode)))
        fsync(fd)

    def no_temp(*args, **kwargs):
        pytest.fail("identical fact retry must not stage another file")

    monkeypatch.setattr(os, "open", no_creation)
    monkeypatch.setattr(tempfile, "mkstemp", no_temp)
    monkeypatch.setattr(os, "fsync", sync_existing)
    assert install_bytes(fact, content, mode=mode) == hashlib.sha256(content).hexdigest()
    current = fact.stat()
    assert (
        current.st_ino,
        current.st_mode,
        current.st_atime_ns,
        current.st_mtime_ns,
        current.st_ctime_ns,
    ) == (
        original.st_ino,
        original.st_mode,
        original.st_atime_ns,
        original.st_mtime_ns,
        original.st_ctime_ns,
    )
    assert (original.st_ino, False) in synced
    assert (root.stat().st_ino, True) in synced


def test_wrapper_retains_canonical_json_and_exact_sha(tmp_path, monkeypatch):
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    fact = tmp_path / "recovery/fact.json"
    wanted = '{"a":"é","z":[1,true]}\n'.encode()
    assert install(fact, {"z": [1, True], "a": "é"}) == hashlib.sha256(wanted).hexdigest()
    assert fact.read_bytes() == wanted


@pytest.mark.parametrize(
    "shape",
    [
        "conflict",
        "hardlink",
        "symlink",
        "dangling",
        "unsafe_mode",
        pytest.param(
            "wrong_owner",
            marks=pytest.mark.skipif(
                os.geteuid() != 0,
                reason="real wrong-owner fixture requires a root-capable isolated runner",
            ),
        ),
        "directory",
        "fifo",
    ],
)
def test_existing_invalid_fact_refuses_without_staging_or_replacement(tmp_path, monkeypatch, shape):
    import tempfile

    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    fact = root / "fact"
    if shape in {"conflict", "hardlink", "unsafe_mode", "wrong_owner"}:
        fact.write_bytes(b"other" if shape == "conflict" else b"fixture")
        fact.chmod(0o644 if shape == "unsafe_mode" else 0o600)
        if shape == "hardlink":
            os.link(fact, root / "another-name")
        if shape == "wrong_owner":
            os.chown(fact, os.getuid() + 1, os.getgid())
    elif shape in {"symlink", "dangling"}:
        target = root / "target"
        if shape == "symlink":
            target.write_bytes(b"fixture")
            target.chmod(0o600)
        fact.symlink_to(target)
    elif shape == "directory":
        fact.mkdir()
    else:
        os.mkfifo(fact, 0o600)
    before = fingerprint(root)

    def refuse_stage(*args, **kwargs):
        pytest.fail("invalid existing fact must refuse before staging")

    opened = os.open

    def no_anonymous_stage(path, flags, *args, **kwargs):
        assert flags & os.O_TMPFILE != os.O_TMPFILE
        return opened(path, flags, *args, **kwargs)

    monkeypatch.setattr(tempfile, "mkstemp", refuse_stage)
    monkeypatch.setattr(os, "open", no_anonymous_stage)
    with pytest.raises((ControllerRefusal, WriterLockRequired)):
        install_bytes(fact, b"fixture")
    assert fingerprint(root) == before


@pytest.mark.parametrize(
    "placement", ["parent", "destination", "ancestor", "descendant", "parent_components"]
)
def test_captured_placements_refuse_before_any_effect(tmp_path, monkeypatch, placement):
    captured = tmp_path / "data"
    (captured / "child").mkdir(parents=True)
    external = tmp_path / "recovery"
    external.mkdir()
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(captured))
    if placement == "parent":
        (external / "alias").symlink_to(captured, target_is_directory=True)
        fact = external / "alias/fact"
    elif placement == "destination":
        fact = external / "fact"
        fact.symlink_to(captured / "new-fact")
    elif placement == "ancestor":
        fact = tmp_path / "fact"
    elif placement == "parent_components":
        (external / "alias").symlink_to(captured / "child", target_is_directory=True)
        fact = external / "alias/../fact"
    else:
        fact = captured / "fresh/child/fact"
    before = fingerprint(tmp_path)
    with pytest.raises(WriterLockRequired):
        install_bytes(fact, b"fixture")
    assert fingerprint(tmp_path) == before


@pytest.mark.parametrize("change", ["content", "mode"])
def test_staging_descriptor_tampering_refuses_publication(tmp_path, monkeypatch, change):
    import stat

    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    fact = root / "fact"
    fsync = os.fsync
    changed = []

    def tamper(fd):
        fsync(fd)
        if stat.S_ISREG(os.fstat(fd).st_mode) and not changed:
            changed.append(True)
            if change == "content":
                os.pwrite(fd, b"foreign", 0)
            else:
                os.fchmod(fd, 0o644)

    monkeypatch.setattr(os, "fsync", tamper)
    with pytest.raises(WriterLockRequired):
        install_bytes(fact, b"fixture")
    assert changed == [True]
    assert not fact.exists()
    assert list(root.iterdir()) == []


def test_staging_name_replacement_cannot_publish_or_delete_foreign_bytes(tmp_path, monkeypatch):
    import stat

    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    fact = root / "fact"
    fsync = os.fsync
    replaced = []

    def substitute(fd):
        fsync(fd)
        if stat.S_ISREG(os.fstat(fd).st_mode) and not replaced:
            stages = list(root.glob(".remediation-fact-*"))
            if stages:
                stage = stages[0]
                stage.rename(root / "original-stage")
            else:
                # Anonymous staging cannot be replaced through a namespace name.
                stage = root / ".remediation-fact-unowned"
            stage.write_bytes(b"foreign replacement")
            replaced.append(stage)

    monkeypatch.setattr(os, "fsync", substitute)
    try:
        install_bytes(fact, b"fixture")
    except WriterLockRequired:
        assert not fact.exists()
    else:
        assert fact.read_bytes() == b"fixture"
    assert replaced[0].read_bytes() == b"foreign replacement"


def test_post_publication_substitution_survives_refusal(tmp_path, monkeypatch):
    from gov_webui import remediation_controllers as controllers

    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    fact = root / "fact"
    changed = []
    link = os.link

    def replace():
        fact.unlink()
        fact.write_bytes(b"replacement must survive")
        changed.append(fact.stat().st_ino)

    def after_link(*args, **kwargs):
        link(*args, **kwargs)
        replace()

    monkeypatch.setattr(os, "link", after_link)
    old_publish = getattr(controllers, "_publish_no_replace", None)
    if old_publish is not None:

        def after_rename(*args, **kwargs):
            old_publish(*args, **kwargs)
            replace()

        monkeypatch.setattr(controllers, "_publish_no_replace", after_rename)
    with pytest.raises(WriterLockRequired):
        install_bytes(fact, b"fixture")
    assert changed
    assert fact.stat().st_ino == changed[0]
    assert fact.read_bytes() == b"replacement must survive"


@pytest.mark.parametrize("failure", ["dup", "fstat", "registration"])
def test_file_retention_errors_close_all_descriptors_before_return(tmp_path, monkeypatch, failure):
    import errno
    from gov_webui.provisioning_custody import OutputCustody
    from test_provisioning_retention import open_descriptors

    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    fact = root / "fact"
    opened, duplicated, fstat = os.open, os.dup, os.fstat
    originals, duplicates = [], []

    def capture_open(path, flags, *args, **kwargs):
        fd = opened(path, flags, *args, **kwargs)
        if flags & os.O_CREAT or flags & os.O_TMPFILE == os.O_TMPFILE:
            originals.append(fd)
        return fd

    def fail_dup(fd):
        if fd in originals and failure == "dup":
            raise OSError(errno.EMFILE, "fixture dup failure")
        duplicate = duplicated(fd)
        if fd in originals:
            duplicates.append(duplicate)
        return duplicate

    def fail_fstat(fd):
        if fd in duplicates and failure == "fstat":
            raise OSError(errno.EIO, "fixture fstat failure")
        return fstat(fd)

    class UnavailableLeases(list):
        def append(self, value):
            raise OSError(errno.ENOMEM, "fixture registration failure")

    retain = OutputCustody._retain

    def registration(custody, fd):
        if fd in originals:
            custody._leases = UnavailableLeases()
        return retain(custody, fd)

    before = open_descriptors()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "open", capture_open)
            patch.setattr(os, "dup", fail_dup)
            patch.setattr(os, "fstat", fail_fstat)
            if failure == "registration":
                patch.setattr(OutputCustody, "_retain", registration)
            with pytest.raises(OSError, match="fixture"):
                install_bytes(fact, b"fixture")
        assert originals
        assert open_descriptors() == before
        for fd in (*originals, *duplicates):
            with pytest.raises(OSError) as closed:
                fstat(fd)
            assert closed.value.errno == errno.EBADF
        assert list(root.iterdir()) == []
    finally:
        # Prevent a RED implementation from contaminating sibling tests.
        for fd in set((*originals, *duplicates)) - before:
            try:
                fstat(fd)
            except OSError:
                pass
            else:
                os.close(fd)


@pytest.mark.parametrize("after_publication", [False, True])
def test_ordinary_io_failure_preserves_original_error_and_partial_publication(
    tmp_path, monkeypatch, after_publication
):
    import errno
    import stat
    from test_provisioning_retention import open_descriptors

    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    fact = root / "fact"
    fsync = os.fsync

    def unavailable(fd):
        metadata = os.fstat(fd)
        if stat.S_ISDIR(metadata.st_mode) == after_publication:
            raise OSError(errno.EIO, "fixture sync failure")
        fsync(fd)

    before = open_descriptors()
    monkeypatch.setattr(os, "fsync", unavailable)
    with pytest.raises(OSError) as error:
        install_bytes(fact, b"fixture")
    assert error.value.errno == errno.EIO
    assert fact.exists() == after_publication
    if after_publication:
        assert fact.read_bytes() == b"fixture" and fact.stat().st_nlink == 1
    assert open_descriptors() == before
    assert list(root.iterdir()) == ([fact] if after_publication else [])


@pytest.mark.parametrize("replacement", ["captured", "external"])
def test_directory_change_after_staging_refuses_without_publication(
    tmp_path, monkeypatch, replacement
):
    import stat

    captured = tmp_path / "data"
    captured.mkdir()
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(captured))
    root, retired = tmp_path / "recovery", tmp_path / "retired"
    root.mkdir(mode=0o755)
    other = tmp_path / "replacement"
    other.mkdir()
    (other / "sentinel").write_bytes(b"preexisting replacement")
    original_other = fingerprint(other)
    before = fingerprint(captured)
    fsync = os.fsync
    changed = []

    def substitute(fd):
        fsync(fd)
        if stat.S_ISREG(os.fstat(fd).st_mode) and not changed:
            root.rename(retired)
            if replacement == "captured":
                root.symlink_to(captured, target_is_directory=True)
            else:
                other.rename(root)
            changed.append(True)

    monkeypatch.setattr(os, "fsync", substitute)
    with pytest.raises(WriterLockRequired):
        install_bytes(root / "fact", b"fixture")
    assert changed == [True]
    assert fingerprint(captured) == before
    assert list(retired.iterdir()) == []
    assert retired.stat().st_mode & 0o777 == 0o755
    if replacement == "captured":
        assert root.is_symlink()
        assert fingerprint(other) == original_other
    else:
        assert fingerprint(root) == original_other


def test_destination_substitution_during_directory_sync_is_not_accepted(tmp_path, monkeypatch):
    import stat

    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    fact = root / "fact"
    fsync = os.fsync
    changed = []

    def substitute(fd):
        fsync(fd)
        if stat.S_ISDIR(os.fstat(fd).st_mode) and not changed:
            fact.unlink()
            fact.write_bytes(b"replacement at directory sync")
            changed.append(fact.stat().st_ino)

    monkeypatch.setattr(os, "fsync", substitute)
    with pytest.raises(WriterLockRequired):
        install_bytes(fact, b"fixture")
    assert fact.stat().st_ino == changed[0]
    assert fact.read_bytes() == b"replacement at directory sync"


def test_existing_file_swapped_during_open_preserves_replacement(tmp_path, monkeypatch):
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    fact = root / "fact"
    fact.write_bytes(b"fixture")
    fact.chmod(0o600)
    opened = os.open
    changed = []

    def swap(path, *args, **kwargs):
        fd = opened(path, *args, **kwargs)
        if Path(path).name == fact.name and not changed:
            fact.rename(root / "retained-original")
            fact.write_bytes(b"fixture")
            fact.chmod(0o600)
            changed.append(fact.stat().st_ino)
        return fd

    monkeypatch.setattr(os, "open", swap)
    with pytest.raises(WriterLockRequired):
        install_bytes(fact, b"fixture")
    assert fact.stat().st_ino == changed[0]
    assert fact.read_bytes() == (root / "retained-original").read_bytes() == b"fixture"


@pytest.mark.parametrize("concurrent", ["identical", "conflicting", "captured_alias"])
def test_concurrent_destination_never_replaced(tmp_path, monkeypatch, concurrent):
    captured = tmp_path / "data"
    captured.mkdir()
    target = captured / "target"
    target.write_bytes(b"preexisting captured bytes")
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(captured))
    root = tmp_path / "recovery"
    root.mkdir()
    fact = root / "fact"
    before = fingerprint(captured)
    link = os.link
    identities = []

    def race(*args, **kwargs):
        if concurrent == "captured_alias":
            fact.symlink_to(target)
        else:
            fact.write_bytes(b"fixture" if concurrent == "identical" else b"conflicting fact")
            fact.chmod(0o600)
        identities.append(fact.lstat().st_ino)
        link(*args, **kwargs)

    monkeypatch.setattr(os, "link", race)
    if concurrent == "identical":
        assert install_bytes(fact, b"fixture") == hashlib.sha256(b"fixture").hexdigest()
    else:
        with pytest.raises((ControllerRefusal, WriterLockRequired)):
            install_bytes(fact, b"fixture")
    assert fact.lstat().st_ino == identities[0]
    if concurrent == "captured_alias":
        assert fact.is_symlink()
    else:
        assert fact.read_bytes() == (
            b"fixture" if concurrent == "identical" else b"conflicting fact"
        )
        assert fact.stat().st_nlink == 1
    assert fingerprint(captured) == before
    assert list(root.iterdir()) == [fact]


def test_uncertain_mkdir_replacement_is_reported_and_preserved(tmp_path, monkeypatch):
    import stat

    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    replacement = tmp_path / "preexisting"
    replacement.mkdir(mode=0o751)
    identity = replacement.stat().st_ino
    mkdir, fsync = os.mkdir, os.fsync

    def substitute(path, *args, **kwargs):
        mkdir(path, *args, **kwargs)
        if Path(path).name == root.name:
            root.rmdir()
            replacement.rename(root)

    def refuse_after_staging(fd):
        fsync(fd)
        if stat.S_ISREG(os.fstat(fd).st_mode):
            raise WriterLockRequired("fixture custody refusal")

    monkeypatch.setattr(os, "mkdir", substitute)
    monkeypatch.setattr(os, "fsync", refuse_after_staging)
    with pytest.raises(WriterLockRequired) as error:
        install_bytes(root / "fact", b"fixture")
    assert root.stat().st_ino == identity
    assert root.stat().st_mode & 0o777 == 0o751
    assert list(root.iterdir()) == []
    assert any(getattr(f, "path", None) == root for f in error.value.failures)


def test_unsupported_anonymous_staging_refuses_without_fallback_or_leak(tmp_path, monkeypatch):
    import errno
    from test_provisioning_retention import open_descriptors

    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    opened = os.open

    def unavailable(path, flags, *args, **kwargs):
        if flags & os.O_TMPFILE == os.O_TMPFILE:
            raise OSError(errno.EOPNOTSUPP, "fixture unsupported anonymous staging")
        return opened(path, flags, *args, **kwargs)

    before = fingerprint(root)
    descriptors = open_descriptors()
    monkeypatch.setattr(os, "open", unavailable)
    with pytest.raises(OSError) as error:
        install_bytes(root / "fact", b"fixture")
    assert error.value.errno == errno.EOPNOTSUPP
    assert fingerprint(root) == before
    assert open_descriptors() == descriptors


@pytest.mark.parametrize(
    "owner,guard",
    [
        ("install_bytes", "precheck"),
        ("install_bytes", "scope"),
        ("install_bytes", "revalidation"),
        ("install_bytes", "closing"),
        ("install_bytes", "destination_identity"),
        ("_publish_fact", "revalidation"),
        ("_publish_fact", "staging_identity"),
        ("_publish_fact", "destination_identity"),
        ("_publish_fact", "fd_source"),
        ("_publish_fact", "cleanup_ownership"),
        ("_existing_fact", "nofollow"),
        ("_existing_fact", "open_nofollow"),
        ("_existing_fact", "metadata"),
        ("_existing_fact", "destination_identity"),
        ("_existing_fact", "closing"),
        ("_existing_fact", "opened_identity"),
        ("_existing_fact", "content"),
        ("_existing_fact", "stable_identity"),
        ("_fact_metadata_matches", "owner"),
        ("_fact_metadata_matches", "type"),
        ("_fact_metadata_matches", "links"),
        ("_fact_metadata_matches", "mode"),
        ("_check_fact_stage", "staging_condition"),
        ("_fact_signature", "signature"),
        ("install", "handoff"),
    ],
)
def test_inventory_requires_controller_fact_guards(tmp_path, owner, guard):
    import ast

    root = Path(__file__).parents[1]
    source = tmp_path / "src/gov_webui/remediation_controllers.py"
    source.parent.mkdir(parents=True)
    tree = ast.parse((root / "src/gov_webui/remediation_controllers.py").read_text())
    method = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == owner)
    nodes = list(ast.walk(method))
    if guard in {"metadata", "opened_identity", "content", "stable_identity", "staging_condition"}:
        tests = {
            "metadata": "_fact_metadata_matches",
            "opened_identity": "_fact_signature(observed)",
            "content": "opened.st_size",
            "stable_identity": "_fact_signature(opened)",
            "staging_condition": "custody._identity",
        }
        matches = [
            n for n in nodes if isinstance(n, ast.If) and tests[guard] in ast.unparse(n.test)
        ]
        chosen = max(matches, key=lambda n: n.lineno) if guard == "stable_identity" else matches[0]
        chosen.test = ast.Constant(False)
    elif guard == "signature":
        returned = next(n for n in nodes if isinstance(n, ast.Return))
        returned.value = ast.Tuple(elts=[], ctx=ast.Load())
    elif owner == "_fact_metadata_matches":
        returned = next(n for n in nodes if isinstance(n, ast.Return))
        index = {"type": 0, "links": 1, "owner": 2, "mode": 3}[guard]
        returned.value.values[index] = ast.Constant(True)
    elif guard == "nofollow":
        call = next(
            n for n in nodes if isinstance(n, ast.Call) and ast.unparse(n.func) == "os.stat"
        )
        next(k for k in call.keywords if k.arg == "follow_symlinks").value = ast.Constant(True)
    elif guard == "open_nofollow":
        call = next(
            n for n in nodes if isinstance(n, ast.Call) and ast.unparse(n.func) == "os.open"
        )
        call.args[1] = ast.parse("os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC", mode="eval").body
    elif guard == "fd_source":
        call = next(
            n for n in nodes if isinstance(n, ast.Call) and ast.unparse(n.func) == "os.link"
        )
        call.args[0] = ast.parse("path.name", mode="eval").body
    elif guard == "cleanup_ownership":
        chosen = next(
            n
            for n in nodes
            if isinstance(n, ast.Assign) and "custody._created_files" in ast.unparse(n.targets[0])
        )
        chosen.value = ast.Constant(None)
    else:
        target = {
            "precheck": "reject_captured_paths",
            "scope": "OutputCustody",
            "revalidation": "custody.check",
            "closing": "os.close",
            "destination_identity": "custody._verify_entry",
            "staging_identity": "_check_fact_stage",
            "handoff": "install_bytes",
        }[guard]
        calls = [n for n in nodes if isinstance(n, ast.Call) and ast.unparse(n.func) == target]
        chosen = (
            max(calls, key=lambda n: n.lineno)
            if guard == "revalidation"
            else min(calls, key=lambda n: n.lineno)
        )
        chosen.func = ast.Name(id="missing_guard", ctx=ast.Load())
    ast.fix_missing_locations(tree)
    source.write_text(ast.unparse(tree))
    matrix = tmp_path / "matrix.md"
    matrix.write_text(
        "| operation | entry point | state | validation/publication | lock | recovery | compatibility | evidence | census owners |\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "tools/audit_writers.py",
            "--root",
            str(tmp_path),
            "--matrix",
            str(matrix),
        ],
        cwd=root,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 1
    assert (
        f"UNLOCKED src/gov_webui/remediation_controllers.py:{owner} (controller fact custody)"
        in result.stdout
    )


def test_identical_retry_refuses_in_place_change_during_sync(tmp_path, monkeypatch):
    import stat

    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    fact = root / "fact"
    fact.write_bytes(b"fixture")
    fact.chmod(0o600)
    inode = fact.stat().st_ino
    fsync = os.fsync
    changed = []

    def mutate(fd):
        fsync(fd)
        if stat.S_ISREG(os.fstat(fd).st_mode) and not changed:
            fact.write_bytes(b"foreign")
            changed.append(True)

    monkeypatch.setattr(os, "fsync", mutate)
    with pytest.raises(WriterLockRequired):
        install_bytes(fact, b"fixture")
    assert changed == [True]
    assert fact.stat().st_ino == inode
    assert fact.read_bytes() == b"foreign"
