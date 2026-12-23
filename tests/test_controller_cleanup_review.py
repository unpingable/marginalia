"""Conservative cleanup interleavings and timestamp-preserving fact retries."""

import errno
import hashlib
import os
from pathlib import Path
import stat

import pytest

from gov_webui.provisioning_custody import OutputCustody
from gov_webui.remediation_controllers import install, install_bytes
from gov_webui.writer_lock import WriterLockRequired
from test_provisioning_custody import fingerprint


def retained_reports(error):
    if hasattr(error, "expected_identity"):
        yield error
    retained = getattr(error, "retained_entry", None)
    if retained is not None:
        yield retained
    for child in getattr(error, "failures", getattr(error, "exceptions", ())):
        yield from retained_reports(child)


def cleanup_errors(error):
    yield error
    for child in getattr(error, "failures", getattr(error, "exceptions", ())):
        yield from cleanup_errors(child)


@pytest.mark.parametrize("operation", ["unlink", "rollback"])
def test_replacement_after_identity_check_survives_cleanup(tmp_path, monkeypatch, operation):
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    path = root / "key"
    retained_original = root / "retained-original"
    changed = []
    refused = None
    with monkeypatch.context() as patch:
        try:
            with OutputCustody(root, (path,)) as custody:
                custody.create(path, b"attempt-created fixture")
                expected = path.stat().st_dev, path.stat().st_ino
                verify = custody._verify_entry

                def replace_after_check(parent, name, owned):
                    verify(parent, name, owned)
                    if name == path.name and not changed:
                        # Actual namespace replacement after identity validation,
                        # before the old implementation's separate unlink syscall.
                        path.rename(retained_original)
                        path.write_bytes(b"replacement must survive")
                        changed.append((path.stat().st_dev, path.stat().st_ino))

                patch.setattr(custody, "_verify_entry", replace_after_check)
                if operation == "unlink":
                    custody.unlink(path)
                else:
                    raise WriterLockRequired("fixture rollback")
        except WriterLockRequired as error:
            refused = error
    assert changed, "the post-check interleaving did not run"
    assert path.exists(), "cleanup deleted a post-verification replacement"
    assert path.read_bytes() == b"replacement must survive"
    assert retained_original.read_bytes() == b"attempt-created fixture"
    assert refused is not None
    reports = list(retained_reports(refused))
    assert any(
        r.path == path and r.expected_identity == expected and r.observed_identity == changed[0]
        for r in reports
    )
    assert str(path) in str(refused) and str(expected[1]) in str(refused)


def test_published_fact_is_retained_and_reported_on_rollback(tmp_path, monkeypatch):
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    path = root / "fact"
    fsync = os.fsync
    published = []

    def refuse_after_publication(fd):
        fsync(fd)
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            published.append((path.stat().st_dev, path.stat().st_ino))
            raise WriterLockRequired("fixture post-publication refusal")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", refuse_after_publication)
        with pytest.raises(WriterLockRequired) as error:
            install_bytes(path, b"complete immutable fact")
    assert published
    assert path.exists(), "rollback erased a completely published immutable fact"
    assert path.read_bytes() == b"complete immutable fact"
    assert path.stat().st_nlink == 1
    reports = list(retained_reports(error.value))
    assert any(r.path == path and r.expected_identity == published[0] for r in reports)
    assert str(path) in str(error.value) and str(published[0][1]) in str(error.value)
    assert (
        install_bytes(path, b"complete immutable fact")
        == hashlib.sha256(b"complete immutable fact").hexdigest()
    )
    assert (path.stat().st_dev, path.stat().st_ino) == published[0]


@pytest.mark.parametrize("mode_failure", [False, True])
def test_retention_does_not_short_circuit_errors_or_mode_restoration(
    tmp_path, monkeypatch, mode_failure
):
    captured = tmp_path / "data"
    captured.mkdir()
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(captured))
    root = tmp_path / "recovery"
    root.mkdir(mode=0o755)
    first, second = root / "first", root / "second"
    with pytest.raises(WriterLockRequired) as error:
        with OutputCustody(root, (first, second)) as custody:
            custody.mkdir(root, chmod=True)
            custody.create(first, b"first complete fixture")
            custody.create(second, b"second complete fixture")
            verify = custody._verify_entry

            def unreadable(parent, name, owned):
                if name == first.name:
                    raise OSError(errno.EIO, "fixture metadata failure")
                return verify(parent, name, owned)

            monkeypatch.setattr(custody, "_verify_entry", unreadable)
            if mode_failure:
                relocated = captured / "relocated"
                root.rename(relocated)
                root.symlink_to(relocated, target_is_directory=True)
            before = fingerprint(captured)
            raise WriterLockRequired("fixture rollback")
    assert first.read_bytes() == b"first complete fixture"
    assert second.read_bytes() == b"second complete fixture"
    reports = list(retained_reports(error.value))
    assert {r.path for r in reports} == {first, second}

    def errors(value):
        yield value
        for child in getattr(value, "failures", getattr(value, "exceptions", ())):
            yield from errors(child)

    assert any(isinstance(e, OSError) and e.errno == errno.EIO for e in errors(error.value))
    assert root.stat().st_mode & 0o777 == (0o700 if mode_failure else 0o755)
    assert fingerprint(captured) == before
    if mode_failure:
        assert any(
            type(e) is WriterLockRequired and "placement" in str(e) for e in errors(error.value)
        )


@pytest.mark.parametrize("entry", ["direct", "wrapper"])
def test_aged_access_timestamp_is_preserved_by_identical_retry(tmp_path, monkeypatch, entry):
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    path = root / "fact"
    content = b"fixture\n" if entry == "direct" else b'{"fixture":"value"}\n'
    path.write_bytes(content)
    path.chmod(0o600)
    aged = 946684800000000000
    os.utime(path, ns=(aged, path.stat().st_mtime_ns))
    # Prove this mount would update an aged atime for the old plain read.
    control = root / "ordinary-read-control"
    control.write_bytes(content)
    os.utime(control, ns=(aged, control.stat().st_mtime_ns))
    assert control.read_bytes() == content
    assert control.stat().st_atime_ns > aged
    original = path.stat()
    if entry == "direct":
        result = install_bytes(path, content)
    else:
        result = install(path, {"fixture": "value"})
    current = path.stat()
    fields = lambda s: (s.st_dev, s.st_ino, s.st_mode, s.st_atime_ns, s.st_mtime_ns, s.st_ctime_ns)
    assert fields(current) == fields(original), (
        "identical retry changed file identity/mode/timestamps"
    )
    assert result == hashlib.sha256(content).hexdigest()
    descriptor = os.open(path, os.O_RDONLY | os.O_NOATIME)
    try:
        assert os.read(descriptor, len(content) + 1) == content
    finally:
        os.close(descriptor)


@pytest.mark.parametrize(
    "source_name,owner,guard",
    [
        ("provisioning_custody.py", "_retain_for_review", "retention_raise"),
        ("provisioning_custody.py", "_retain_for_review", "unsafe_unlink"),
        ("remediation_controllers.py", "_existing_fact", "noatime"),
        ("remediation_controllers.py", "_fact_signature", "atime_signature"),
    ],
)
def test_inventory_requires_retention_and_access_time_guards(tmp_path, source_name, owner, guard):
    import ast
    import subprocess
    import sys

    root = Path(__file__).parents[1]
    target = tmp_path / "src/gov_webui" / source_name
    target.parent.mkdir(parents=True)
    tree = ast.parse((root / "src/gov_webui" / source_name).read_text())
    if source_name == "provisioning_custody.py":
        cls = next(
            n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "OutputCustody"
        )
        function = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == owner)
        if guard == "unsafe_unlink":
            function.body.insert(0, ast.parse("os.unlink(path.name, dir_fd=parent)").body[0])
        else:
            function.body[-1] = ast.Return(value=ast.Constant(None))
        qualified = "OutputCustody." + owner
        category = "external provisioning"
    else:
        function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == owner)
        if guard == "noatime":
            call = next(
                n
                for n in ast.walk(function)
                if isinstance(n, ast.Call) and ast.unparse(n.func) == "os.open"
            )
            call.args[1] = ast.parse(
                "os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC", mode="eval"
            ).body
        else:
            returned = next(n for n in ast.walk(function) if isinstance(n, ast.Return))
            returned.value.elts = [
                n for n in returned.value.elts if ast.unparse(n) != "metadata.st_atime_ns"
            ]
        qualified, category = owner, "controller fact custody"
    ast.fix_missing_locations(tree)
    target.write_text(ast.unparse(tree))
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
    assert f"UNLOCKED src/gov_webui/{source_name}:{qualified} ({category})" in result.stdout


@pytest.mark.parametrize("supported", [False, True])
def test_shared_atomic_stage_is_reclaimed_without_named_deletion(tmp_path, monkeypatch, supported):
    from test_provisioning_retention import open_descriptors

    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    path = root / "keyring"
    opened = os.open

    def unsupported(path, flags, *args, **kwargs):
        if flags & os.O_TMPFILE == os.O_TMPFILE:
            raise OSError(errno.EOPNOTSUPP, "fixture anonymous staging unavailable")
        return opened(path, flags, *args, **kwargs)

    before = open_descriptors()
    if not supported:
        monkeypatch.setattr(os, "open", unsupported)
        with pytest.raises(OSError) as error:
            with OutputCustody(root, (path,)) as custody:
                custody.atomic(path, b"disposable fixture")
        assert error.value.errno == errno.EOPNOTSUPP
        assert list(root.iterdir()) == []
    else:
        with OutputCustody(root, (path,)) as custody:
            custody.atomic(path, b"disposable fixture")
            original = path.stat()
            with pytest.raises(FileExistsError):
                custody.atomic(path, b"conflicting fixture")
            assert path.stat().st_ino == original.st_ino
            assert path.stat().st_nlink == 1
            assert path.read_bytes() == b"disposable fixture"
            assert path.stat().st_mode & 0o777 == 0o600
            assert list(root.iterdir()) == [path]
    assert open_descriptors() == before


def test_retry_rechecks_bytes_when_metadata_observations_are_unchanged(tmp_path, monkeypatch):
    from gov_webui import remediation_controllers as controllers

    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    path = root / "fact"
    path.write_bytes(b"fixture")
    path.chmod(0o600)
    observed = controllers._fact_signature(path.stat())
    # Model a filesystem clock tick where a same-size write has the same
    # observed metadata; actual content reads and kernel I/O remain real.
    monkeypatch.setattr(controllers, "_fact_signature", lambda metadata: observed)
    fsync = os.fsync
    changed = []

    def change_bytes(fd):
        fsync(fd)
        if stat.S_ISREG(os.fstat(fd).st_mode) and not changed:
            path.write_bytes(b"foreign")
            changed.append(True)

    monkeypatch.setattr(os, "fsync", change_bytes)
    with pytest.raises(WriterLockRequired):
        install_bytes(path, b"fixture")
    assert changed == [True]
    assert path.read_bytes() == b"foreign"
