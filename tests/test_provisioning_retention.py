"""Creation uncertainty and descriptor-retention failure regressions."""

import errno
import os
from pathlib import Path

import pytest

from gov_webui.provisioning_custody import OutputCustody
from gov_webui.writer_lock import WriterLockRequired
from test_provisioning_custody import fingerprint


@pytest.mark.parametrize("exclusive", [False, True])
def test_immediate_mkdir_substitution_preserves_preexisting_directory(
    tmp_path, monkeypatch, exclusive
):
    captured = tmp_path / "data"
    captured.mkdir()
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(captured))
    root = tmp_path / "recovery"
    root.mkdir(mode=0o755)
    replacement = tmp_path / "preexisting"
    replacement.mkdir(mode=0o751)
    identity = replacement.stat().st_dev, replacement.stat().st_ino
    expected_mode = replacement.stat().st_mode
    child = root / "providerctl"
    sibling = root / "safe.key"
    mkdir = os.mkdir
    substituted = []

    def substitute_immediately(path, *args, **kwargs):
        mkdir(path, *args, **kwargs)
        if Path(path).name == child.name:
            # This runs before the caller can stat or open the created entry.
            child.rmdir()
            replacement.rename(child)
            substituted.append(True)

    before = fingerprint(captured)
    with pytest.raises(WriterLockRequired) as refused:
        with OutputCustody(root, (sibling, child / "rpc.pk8")) as custody:
            custody.mkdir(root, chmod=True)
            custody.create(sibling, b"disposable fixture")
            with monkeypatch.context() as patch:
                patch.setattr(os, "mkdir", substitute_immediately)
                custody.mkdir(child, exclusive=exclusive)
            raise WriterLockRequired("fixture late refusal")
    assert substituted == [True]
    assert child.is_dir(), "rollback deleted the preexisting mkdir replacement"
    assert (child.stat().st_dev, child.stat().st_ino) == identity
    assert child.stat().st_mode == expected_mode
    assert list(child.iterdir()) == []
    assert sibling.read_bytes() == b"disposable fixture"
    assert any(getattr(f, "path", None) == sibling for f in refused.value.failures)
    assert root.stat().st_mode & 0o777 == 0o755
    assert fingerprint(captured) == before
    failures = getattr(refused.value, "failures", ())
    assert any(getattr(f, "path", None) == child for f in failures)


def test_new_directory_is_preserved_and_reported_without_creation_authority(tmp_path, monkeypatch):
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    key = root / "fixture.key"
    with pytest.raises(WriterLockRequired) as refused:
        with OutputCustody(root, (key,)) as custody:
            custody.create(key, b"disposable fixture")
            raise WriterLockRequired("fixture rollback")
    assert root.is_dir(), "post-mkdir observation cannot grant removal ownership"
    assert list(root.iterdir()) == [key]
    assert key.read_bytes() == b"disposable fixture"
    failures = getattr(refused.value, "failures", ())
    assert any(getattr(f, "path", None) == root for f in failures)


def open_descriptors():
    result = set()
    for path in Path("/proc/self/fd").iterdir():
        try:
            os.fstat(int(path.name))
        except OSError as error:
            assert error.errno == errno.EBADF
        else:
            result.add(int(path.name))
    return result


@pytest.mark.parametrize("method", ["create", "atomic"])
@pytest.mark.parametrize("failure", ["dup", "fstat", "registration"])
def test_retention_failure_closes_original_and_unregistered_duplicate(
    tmp_path, monkeypatch, method, failure
):
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    key = root / "fixture.key"
    original = []
    duplicates = []
    opened, duplicated, fstat = os.open, os.dup, os.fstat

    def record_open(path, flags, *args, **kwargs):
        fd = opened(path, flags, *args, **kwargs)
        if flags & os.O_CREAT or flags & os.O_TMPFILE == os.O_TMPFILE:
            original.append(fd)
        return fd

    def fail_dup(fd):
        if fd in original and failure == "dup":
            raise OSError(errno.EMFILE, "fixture dup failure")
        duplicate = duplicated(fd)
        if fd in original:
            duplicates.append(duplicate)
        return duplicate

    def fail_fstat(fd):
        if fd in duplicates and failure == "fstat":
            raise OSError(errno.EIO, "fixture fstat failure")
        return fstat(fd)

    class UnavailableLeaseList(list):
        def append(self, fd):
            raise OSError(errno.ENOMEM, "fixture retention registration failure")

    # Pin existing parent descriptors before injecting file-retention failures.
    with OutputCustody(root, (key,)) as custody:
        custody.mkdir(root)
        before = open_descriptors()
        try:
            with monkeypatch.context() as patch:
                patch.setattr(os, "open", record_open)
                patch.setattr(os, "dup", fail_dup)
                patch.setattr(os, "fstat", fail_fstat)
                if failure == "registration":
                    patch.setattr(custody, "_leases", UnavailableLeaseList())
                with pytest.raises(OSError, match="fixture"):
                    getattr(custody, method)(key, b"disposable fixture")
            assert len(original) == 1
            assert len(duplicates) == (failure != "dup")
            # Inspect the live descriptor table before outer custody teardown.
            # Otherwise __exit__ can hide a duplicate that escaped _retain().
            assert open_descriptors() == before, "file-retention failure leaked descriptors"
            for descriptor in (*original, *duplicates):
                with pytest.raises(OSError) as closed:
                    fstat(descriptor)
                assert closed.value.errno == errno.EBADF
            entries = list(root.iterdir())
            if method == "atomic":
                assert entries == []  # anonymous stage is reclaimed by descriptor close
            else:
                assert len(entries) == 1
                assert entries[0].stat().st_mode & 0o777 == 0o600
                assert entries[0].stat().st_size == 0
        finally:
            # Keep RED failure runs from leaking descriptors into other tests.
            for descriptor in (*original, *duplicates):
                try:
                    fstat(descriptor)
                except OSError as error:
                    assert error.errno == errno.EBADF
                else:
                    # Older implementations register before validating fstat;
                    # leave those leases to their existing outer closing scope.
                    if descriptor not in custody._leases:
                        os.close(descriptor)


@pytest.mark.parametrize(
    "owner,mutation",
    [
        ("create", "closing_scope"),
        ("atomic", "closing_scope"),
        ("create", "retention_outside_scope"),
        ("atomic", "retention_outside_scope"),
        ("create", "buffered_closefd"),
        ("atomic", "buffered_closefd"),
        ("_retain", "duplicate_cleanup"),
        ("_retain", "validation_order"),
        ("_rollback", "directory_removal"),
        ("_rollback", "uncertainty_report"),
        ("_directory", "uncertainty_record"),
        ("mkdir", "uncertainty_record"),
        ("_pin_created_directory", "false_ownership"),
        ("_pin_created_directory", "post_mkdir_recheck"),
    ],
)
def test_census_rejects_removed_creation_and_retention_protection(tmp_path, owner, mutation):
    import ast
    import subprocess
    import sys

    root = Path(__file__).parents[1]
    source = tmp_path / "src/gov_webui/provisioning_custody.py"
    source.parent.mkdir(parents=True)
    original_source = (root / "src/gov_webui/provisioning_custody.py").read_text()
    source.write_text(original_source)
    matrix = tmp_path / "matrix.md"
    matrix.write_text(
        "| operation | entry point | state | validation/publication | lock | recovery | compatibility | evidence | census owners |\n"
    )

    def audit():
        return subprocess.run(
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

    # A baseline diagnostic must not let an unrelated missing guard satisfy RED.
    baseline = audit()
    assert "UNLOCKED src/gov_webui/provisioning_custody.py:" not in baseline.stdout
    tree = ast.parse(original_source)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "OutputCustody")
    method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == owner)
    nodes = list(ast.walk(method))
    if mutation in {"closing_scope", "duplicate_cleanup"}:
        call = next(
            n for n in nodes if isinstance(n, ast.Call) and ast.unparse(n.func) == "os.close"
        )
        call.func = ast.Name(id="missing_close", ctx=ast.Load())
    elif mutation == "retention_outside_scope":
        closing = next(n for n in method.body if isinstance(n, ast.Try))
        assignment = next(
            n
            for n in closing.body
            if isinstance(n, ast.Assign)
            and isinstance(n.value, ast.Call)
            and ast.unparse(n.value.func) == "self._retain"
        )
        closing.body.remove(assignment)
        method.body.insert(method.body.index(closing), assignment)
    elif mutation == "buffered_closefd":
        call = next(
            n for n in nodes if isinstance(n, ast.Call) and ast.unparse(n.func) == "os.fdopen"
        )
        next(k for k in call.keywords if k.arg == "closefd").value = ast.Constant(True)
    elif mutation == "validation_order":
        protected = next(n for n in method.body if isinstance(n, ast.Try))
        protected.body[0], protected.body[1] = protected.body[1], protected.body[0]
    elif mutation == "directory_removal":
        method.body.insert(0, ast.parse("os.rmdir(self.directory)").body[0])
    elif mutation == "false_ownership":
        method.body.insert(
            -1, ast.parse("self._created_dirs[path] = self._retain(descriptor)").body[0]
        )
    else:
        target = {
            "uncertainty_report": "failures.extend",
            "uncertainty_record": "self._uncertain_dirs.append",
            "post_mkdir_recheck": "self.check",
        }[mutation]
        call = next(n for n in nodes if isinstance(n, ast.Call) and ast.unparse(n.func) == target)
        call.func = ast.Name(id="missing_guard", ctx=ast.Load())
    ast.fix_missing_locations(tree)
    source.write_text(ast.unparse(tree))
    result = audit()
    assert result.returncode == 1
    assert (
        f"UNLOCKED src/gov_webui/provisioning_custody.py:OutputCustody.{owner} (external provisioning)"
        in result.stdout
    )
