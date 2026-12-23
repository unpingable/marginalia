"""Ownership, staging, full-scope and error-classification review regressions."""

import errno
import ast
import os
from pathlib import Path
import stat
import sys
import subprocess

import pytest

from gov_webui.provisioning_custody import OutputCustody
from gov_webui.writer_lock import WriterLock, WriterLockRequired
from gov_webui.library_store import LibraryStore
from test_provisioning_custody import fingerprint


@pytest.mark.parametrize("entry", ["file", "directory"])
def test_cleanup_preserves_substituted_attempt_entry(tmp_path, monkeypatch, entry):
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    path = root / "entry"
    replacement_inode = None
    with pytest.raises(WriterLockRequired):
        with OutputCustody(root, (path / "key" if entry == "directory" else path,)) as custody:
            custody.mkdir(root)
            if entry == "file":
                custody.create(path, b"fixture")
                path.unlink()
                path.write_bytes(b"replacement must survive")
            else:
                custody.mkdir(path, exclusive=True)
                path.rmdir()
                path.mkdir()
            replacement_inode = path.stat().st_ino
            raise WriterLockRequired("fixture custody refusal")
    assert path.exists(), "rollback deleted an unowned replacement"
    assert path.stat().st_ino == replacement_inode
    if entry == "file":
        assert path.read_bytes() == b"replacement must survive"


def test_staging_substitution_is_not_published_or_deleted(tmp_path, monkeypatch):
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    destination = root / "key.json"
    fsync = os.fsync
    replacement = []

    def swap_stage(fd):
        fsync(fd)
        if stat.S_ISREG(os.fstat(fd).st_mode) and not replacement:
            stages = list(root.glob(".key.json.*"))
            stage = stages[0] if stages else root / ".key.json.unowned"
            if stages:
                stage.rename(root / "held-original")
            stage.write_bytes(b"unrelated replacement")
            stage.chmod(0o644)
            replacement.append(stage)

    monkeypatch.setattr(os, "fsync", swap_stage)
    try:
        with OutputCustody(root, (destination,)) as custody:
            custody.atomic(destination, b"fixture key bytes")
    except WriterLockRequired:
        pass
    if destination.exists():
        assert destination.read_bytes() == b"fixture key bytes"
    assert replacement[0].read_bytes() == b"unrelated replacement"
    assert replacement[0].stat().st_mode & 0o777 == 0o644


def test_destination_substitution_after_link_preserves_replacement(tmp_path, monkeypatch):
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    destination = root / "key.json"
    link = os.link

    def swap_destination(*args, **kwargs):
        link(*args, **kwargs)
        destination.unlink()
        destination.write_bytes(b"destination replacement")

    monkeypatch.setattr(os, "link", swap_destination)
    with pytest.raises(WriterLockRequired):
        with OutputCustody(root, (destination,)) as custody:
            custody.atomic(destination, b"fixture key bytes")
    assert destination.read_bytes() == b"destination replacement"


def test_stage_swapped_at_link_cannot_publish_replacement_bytes(tmp_path, monkeypatch):
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    root.mkdir()
    destination = root / "key.json"
    link = os.link
    observations = []
    replacement = []

    def swap_then_link(*args, **kwargs):
        stages = list(root.glob(".key.json.*"))
        stage = stages[0] if stages else root / ".key.json.unowned"
        if stages:
            stage.rename(root / "held-stage")
        stage.write_bytes(b"unrelated staged replacement")
        replacement.append(stage)
        link(*args, **kwargs)
        observations.append(destination.read_bytes() == b"unrelated staged replacement")

    monkeypatch.setattr(os, "link", swap_then_link)
    try:
        with OutputCustody(root, (destination,)) as custody:
            custody.atomic(destination, b"fixture key bytes")
    except WriterLockRequired:
        pass
    assert observations == [False]
    if destination.exists():
        assert destination.read_bytes() == b"fixture key bytes"
    assert replacement[0].read_bytes() == b"unrelated staged replacement"


def test_cleanup_preserves_entry_when_identity_cannot_be_read(tmp_path, monkeypatch):
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    root = tmp_path / "recovery"
    path = root / "key"
    with OutputCustody(root, (path,)) as custody:
        custody.create(path, b"fixture")
        original_stat = os.stat

        def denied_entry(candidate, *args, **kwargs):
            if candidate == path.name and kwargs.get("dir_fd") is not None:
                raise PermissionError(errno.EACCES, "fixture entry inspection denied")
            return original_stat(candidate, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(os, "stat", denied_entry)
            with pytest.raises(PermissionError):
                custody.unlink(path)
        assert path.exists()


def test_symlink_dotdot_path_refuses_before_mutation(tmp_path, monkeypatch):
    from gov_webui.evidence_store import create_keyring

    captured = tmp_path / "data"
    (captured / "child").mkdir(parents=True)
    recovery = tmp_path / "recovery"
    recovery.mkdir()
    (recovery / "link").symlink_to(captured / "child", target_is_directory=True)
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(captured))
    before = fingerprint(tmp_path)
    with pytest.raises(WriterLockRequired):
        create_keyring(recovery / "link/../keys/keyring.json", key_id="fixture", key=b"k" * 32)
    assert fingerprint(tmp_path) == before


def test_cleanup_continues_safe_siblings_and_mode_restoration(tmp_path, monkeypatch):
    captured = tmp_path / "data"
    captured.mkdir()
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(captured))
    root = tmp_path / "recovery"
    root.mkdir(mode=0o755)
    safe, replaced = root / "providerd", root / "providerctl"
    before = fingerprint(captured)
    with pytest.raises(WriterLockRequired) as refused:
        with OutputCustody(root, (safe / "key", replaced / "key")) as custody:
            custody.mkdir(root, chmod=True)
            custody.mkdir(safe, exclusive=True)
            custody.create(safe / "key", b"disposable sibling fixture")
            custody.mkdir(replaced, exclusive=True)
            replaced.rmdir()
            replaced.symlink_to(captured, target_is_directory=True)
            raise WriterLockRequired("fixture late substitution")
    assert replaced.is_symlink()
    assert safe.is_dir()
    assert list(safe.iterdir()) == [safe / "key"]
    assert (safe / "key").read_bytes() == b"disposable sibling fixture"
    assert {getattr(f, "path", None) for f in refused.value.failures} >= {safe, replaced}
    assert root.stat().st_mode & 0o777 == 0o755
    assert fingerprint(captured) == before
    assert getattr(refused.value, "failures", ()), "cleanup failure must be reported in aggregate"


@pytest.mark.parametrize("failure", ["permission", "io"])
@pytest.mark.parametrize("boundary", ["stat", "fstat"])
def test_external_stat_failure_keeps_earlier_config(tmp_path, monkeypatch, failure, boundary):
    from gov_webui import ag_provider_config

    root = tmp_path / "recovery"
    root.mkdir()
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(sys, "argv", ["config", "catalog", "public", str(root)])
    monkeypatch.setattr(
        ag_provider_config,
        "render_provider_configs",
        lambda *a, **k: ("first config", "second config"),
    )
    real_stat = Path.stat
    real_fstat = os.fstat
    identity = root.stat().st_ino

    def fail_stat(path, *args, **kwargs):
        if path == root and (root / "providerd.toml").exists():
            if failure == "permission":
                raise PermissionError(errno.EACCES, "fixture denied")
            raise OSError(errno.EIO, "fixture I/O failure")
        return real_stat(path, *args, **kwargs)

    def fail_fstat(fd):
        metadata = real_fstat(fd)
        if metadata.st_ino == identity and (root / "providerd.toml").exists():
            if failure == "permission":
                raise PermissionError(errno.EACCES, "fixture denied")
            raise OSError(errno.EIO, "fixture I/O failure")
        return metadata

    with monkeypatch.context() as patch:
        if boundary == "stat":
            patch.setattr(Path, "stat", fail_stat)
        else:
            patch.setattr(os, "fstat", fail_fstat)
        assert ag_provider_config.main() == 1
    assert (root / "providerd.toml").read_text() == "first config"
    assert not (root / "providerctl.toml").exists()


def test_full_cli_scope_blocks_late_rpc_alias_before_issuer_publication(tmp_path, monkeypatch):
    from gov_webui import generation_secrets

    captured = tmp_path / "data"
    LibraryStore(
        captured / ".marginalia/shared/library.json",
        default_context_id="p",
        writer_lock=WriterLock(captured, create=True),
    )
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(captured))
    recovery = tmp_path / "recovery"
    recovery.mkdir(mode=0o755)
    monkeypatch.setattr(sys, "argv", ["secrets", str(recovery)])
    generate = generation_secrets.Ed25519PrivateKey.generate
    opened = os.open
    publications = []
    changed = []

    def introduce_late_alias():
        key = generate()
        if not changed:
            changed.append(True)
            (recovery / "providerctl").symlink_to(captured, target_is_directory=True)
        return key

    def record_creation(path, flags, *args, **kwargs):
        if flags & os.O_CREAT and Path(path).name in {
            "marginalia-ag-issuer.pk8",
            "marginalia-evidence-keys.json",
        }:
            publications.append(Path(path).name)
        return opened(path, flags, *args, **kwargs)

    monkeypatch.setattr(generation_secrets.Ed25519PrivateKey, "generate", introduce_late_alias)
    monkeypatch.setattr(os, "open", record_creation)
    before = fingerprint(captured)
    assert generation_secrets.main() == 1
    assert publications == [], "inner helper published against an incomplete output set"
    assert recovery.stat().st_mode & 0o777 == 0o755
    assert fingerprint(captured) == before


def test_nested_success_retains_entry_ownership_for_later_rollback(tmp_path, monkeypatch):
    from gov_webui import generation_secrets

    root = tmp_path / "recovery"
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(sys, "argv", ["secrets", str(root)])
    generate = generation_secrets.create_generation_secrets

    def replace_completed_issuer(*args, **kwargs):
        issuer, evidence = generate(*args, **kwargs)
        issuer.unlink()
        issuer.write_bytes(b"replacement after nested success")
        return issuer, evidence

    def refused_rpc(*args, **kwargs):
        raise WriterLockRequired("fixture RPC refusal")

    monkeypatch.setattr(generation_secrets, "create_generation_secrets", replace_completed_issuer)
    monkeypatch.setattr(generation_secrets, "create_provider_rpc_identities", refused_rpc)
    assert generation_secrets.main() == 1
    assert (root / "marginalia-ag-issuer.pk8").read_bytes() == b"replacement after nested success"
    from gov_webui.evidence_store import Keyring

    assert (
        Keyring.load(root / "marginalia-evidence-keys.json").active_key_id
        == "marginalia-evidence-v1"
    )


GUARDS = [
    ("check", "procfs"),
    ("check", "directory_identity"),
    ("check", "io_classification"),
    ("_parent", "recheck"),
    ("__exit__", "rollback"),
    ("_retain_for_review", "entry_identity"),
    ("_verify_entry", "nofollow"),
    ("_verify_entry", "descriptor_identity"),
    ("atomic", "stage_before_link"),
    ("atomic", "destination_identity"),
    ("atomic", "fd_source"),
    ("_safe_path", "parent_components"),
    ("__enter__", "shared_parent"),
    ("require_targets", "subset"),
    ("_rollback", "independent_cleanup"),
    ("cleanup_created", "aggregate"),
    ("_pin_created_directory", "nofollow_open"),
    ("_retain", "retain_lease"),
    ("create", "retain_identity"),
    ("_verify_stage", "stage_descriptor"),
    ("_verify_stage", "mode"),
    ("_verify_stage", "content"),
    ("_restore_mode", "descriptor_identity"),
    ("_restore_mode", "procfs"),
    ("__init__", "parent_scope"),
    ("check", "parent_scope"),
    ("_cleanup_failure", "classification"),
    ("cleanup_created", "independent_cleanup"),
    ("_pin_created_directory", "descriptor_identity"),
]


@pytest.mark.parametrize("owner,guard", GUARDS)
def test_census_requires_substantive_custody_guard(tmp_path, owner, guard):
    root = Path(__file__).parents[1]
    source = tmp_path / "src/gov_webui/provisioning_custody.py"
    source.parent.mkdir(parents=True)
    tree = ast.parse((root / "src/gov_webui/provisioning_custody.py").read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "OutputCustody")
    container = tree if owner in {"_safe_path", "_cleanup_failure"} else cls
    method = next(n for n in container.body if isinstance(n, ast.FunctionDef) and n.name == owner)
    nodes = list(ast.walk(method))
    if guard in {
        "directory_identity",
        "stage_descriptor",
        "descriptor_identity",
        "parent_components",
        "subset",
        "aggregate",
        "mode",
        "content",
        "classification",
    }:
        if guard == "stage_descriptor":
            chosen = next(
                n
                for n in nodes
                if isinstance(n, ast.If) and "self._identity(metadata)" in ast.unparse(n.test)
            )
        elif guard == "directory_identity":
            chosen = next(
                n
                for n in nodes
                if isinstance(n, ast.If) and "self._identity(current)" in ast.unparse(n.test)
            )
        elif guard == "descriptor_identity":
            chosen = next(
                n for n in nodes if isinstance(n, ast.If) and "os.fstat" in ast.unparse(n.test)
            )
        elif guard in {"mode", "content"}:
            chosen = next(
                n
                for n in nodes
                if isinstance(n, ast.If)
                and ("stat.S_ISREG" if guard == "mode" else "os.pread") in ast.unparse(n.test)
            )
        else:
            chosen = next(n for n in nodes if isinstance(n, ast.If))
        chosen.test = ast.Constant(False)
    elif guard == "procfs":
        chosen = next(
            n
            for n in nodes
            if isinstance(n, ast.Expr)
            and isinstance(n.value, ast.Call)
            and ast.unparse(n.value.func) == "reject_captured_paths"
            and not any(isinstance(a, ast.Starred) for a in n.value.args)
        )
        chosen.value = ast.Constant(None)
    elif guard == "io_classification":
        handler = next(n for n in nodes if isinstance(n, ast.ExceptHandler))
        handler.type = ast.Name(id="OSError", ctx=ast.Load())
    elif guard == "nofollow":
        call = next(
            n for n in nodes if isinstance(n, ast.Call) and ast.unparse(n.func) == "os.stat"
        )
        next(k for k in call.keywords if k.arg == "follow_symlinks").value = ast.Constant(True)
    elif guard == "nofollow_open":
        call = next(
            n for n in nodes if isinstance(n, ast.Call) and ast.unparse(n.func) == "os.open"
        )
        call.args[1] = ast.parse("os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC", mode="eval").body
    elif guard == "fd_source":
        call = next(
            n for n in nodes if isinstance(n, ast.Call) and ast.unparse(n.func) == "os.link"
        )
        call.args[0] = ast.Name(id="temporary", ctx=ast.Load())
    elif guard == "shared_parent":
        chosen = next(
            n for n in nodes if isinstance(n, ast.Return) and ast.unparse(n.value) == "self.parent"
        )
        chosen.value = ast.Name(id="self", ctx=ast.Load())
    elif guard == "independent_cleanup":
        for n in nodes:
            if isinstance(n, ast.ExceptHandler):
                n.type = ast.Name(id="FileNotFoundError", ctx=ast.Load())
    elif guard == "parent_scope":
        target = "parent.require_targets" if owner == "__init__" else "self.parent.check"
        chosen = next(n for n in nodes if isinstance(n, ast.Call) and ast.unparse(n.func) == target)
        chosen.func = ast.Name(id="missing_guard", ctx=ast.Load())
    else:
        target = {
            "retain_lease": "self._leases.append",
            "retain_identity": "self._retain",
            "recheck": "self.check",
            "rollback": "self._rollback",
            "entry_identity": "self._verify_entry",
            "stage_before_link": "self._verify_stage",
            "destination_identity": "self._verify_entry",
        }[guard]
        chosen = min(
            (n for n in nodes if isinstance(n, ast.Call) and ast.unparse(n.func) == target),
            key=lambda n: n.lineno,
        )
        chosen.func = ast.Name(id="missing_guard", ctx=ast.Load())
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
    assert result.returncode == 1, result.stdout + result.stderr
    qualified = owner if owner in {"_safe_path", "_cleanup_failure"} else "OutputCustody." + owner
    assert (
        f"UNLOCKED src/gov_webui/provisioning_custody.py:{qualified} (external provisioning)"
        in result.stdout
    )


@pytest.mark.parametrize("phase", ["keyring", "generation", "all_rpc", "only_rpc"])
def test_census_requires_complete_scope_propagation(tmp_path, phase):
    root = Path(__file__).parents[1]
    source = tmp_path / "src/gov_webui/generation_secrets.py"
    source.parent.mkdir(parents=True)
    tree = ast.parse((root / "src/gov_webui/generation_secrets.py").read_text())
    owner = "create_generation_secrets" if phase == "keyring" else "main"
    method = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == owner)
    if phase == "keyring":
        nodes, target = method.body, "create_keyring"
    else:
        branch = next(
            n
            for n in ast.walk(method)
            if isinstance(n, ast.If) and ast.unparse(n.test) == "arguments.provider_identities_only"
        )
        nodes = branch.body if phase == "only_rpc" else branch.orelse
        target = (
            "create_generation_secrets"
            if phase == "generation"
            else "create_provider_rpc_identities"
        )
    call = next(
        c
        for n in nodes
        for c in ast.walk(n)
        if isinstance(c, ast.Call) and ast.unparse(c.func) == target
    )
    call.keywords = [k for k in call.keywords if k.arg != "_custody"]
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
    assert result.returncode == 1, result.stdout + result.stderr
    assert (
        f"UNLOCKED src/gov_webui/generation_secrets.py:{owner} (external provisioning)"
        in result.stdout
    )
