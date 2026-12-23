"""External provisioning custody; diagnostics never emit fixture key payloads."""

import hashlib
import ast
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from gov_webui.library_store import LibraryStore
from gov_webui.writer_lock import WriterLock, WriterLockRequired
from gov_webui.evidence_store import create_keyring, Keyring
from gov_webui.generation_secrets import create_generation_secrets, create_provider_rpc_identities


def fingerprint(root):
    return {
        str(p.relative_to(root)): (
            p.lstat().st_mode,
            hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None,
        )
        for p in (root, *root.rglob("*"))
    }


@pytest.mark.parametrize(
    "entry",
    ["keyring", "generation_secrets", "rpc_identities", "secrets_cli", "rpc_cli", "config_cli"],
)
@pytest.mark.parametrize("existing_directory", [False, True])
def test_external_provisioner_cannot_publish_captured_state_under_exclusive_owner(
    tmp_path, entry, existing_directory
):
    root = tmp_path / "data"
    lock = WriterLock(root, create=True)
    LibraryStore(
        root / ".marginalia/shared/library.json", default_context_id="project", writer_lock=lock
    )
    destination = root / ".marginalia/contexts/project/marginalia/provisioned"
    if existing_directory:
        destination.mkdir(parents=True, mode=0o755)
        destination.chmod(0o755)
    catalog = tmp_path / "fixture-catalog.json"
    catalog.write_text(
        json.dumps(
            {
                "version": 1,
                "default_model": "fixture",
                "providers": [
                    {
                        "id": "fixture-provider",
                        "protocol": "openai-compatible",
                        "base_url": "https://example.invalid/v1",
                        "api_key_env": "UNUSED_FIXTURE_KEY",
                        "models": [{"id": "fixture", "model": "fixture-model", "label": "Fixture"}],
                    }
                ],
            }
        )
    )
    metadata = tmp_path / "fixture-public-metadata.json"
    metadata.write_text(
        json.dumps(
            {
                "schema": "marginalia.ag-ng-provider-identities/v1",
                "providerd": {
                    "principal": "fixture-daemon",
                    "key_id": "fixture-d",
                    "public_key": "fixture-public-d",
                },
                "providerctl": {
                    "principal": "fixture-client",
                    "key_id": "fixture-c",
                    "public_key": "fixture-public-c",
                },
            }
        )
    )
    if entry == "config_cli":
        command = [
            sys.executable,
            "-B",
            "-m",
            "gov_webui.ag_provider_config",
            str(catalog),
            str(metadata),
            str(destination),
        ]
    elif entry in {"secrets_cli", "rpc_cli"}:
        command = [sys.executable, "-B", "-m", "gov_webui.generation_secrets", str(destination)]
        if entry == "rpc_cli":
            command.append("--provider-identities-only")
    else:
        program = """
from pathlib import Path
import sys
from gov_webui.evidence_store import create_keyring
from gov_webui.generation_secrets import create_generation_secrets, create_provider_rpc_identities
destination = Path(sys.argv[2])
if sys.argv[1] == 'keyring':
    create_keyring(destination / 'fixture-keyring.json', key_id='fixture', key=b'k' * 32)
elif sys.argv[1] == 'generation_secrets':
    create_generation_secrets(destination, key_id='fixture')
else:
    create_provider_rpc_identities(destination)
"""
        command = [sys.executable, "-B", "-c", program, entry, str(destination)]
    with lock.exclusive():
        before = fingerprint(root)
        child = subprocess.run(
            command,
            env={**os.environ, "MARGINALIA_DATA_ROOT": str(root)},
            capture_output=True,
            text=True,
            timeout=10,
        )
        after = fingerprint(root)
        assert child.returncode != 0, "captured provisioning was admitted"
        assert after == before, (
            f"{entry} mutated captured state under independent exclusive root ownership; "
            f"exit={child.returncode}; created_entries={sorted(set(after) - set(before))}"
        )

    # Exit/inactivity never discharges unsupported captured placement.
    child = subprocess.run(
        command,
        env={**os.environ, "MARGINALIA_DATA_ROOT": str(root)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert child.returncode != 0
    assert fingerprint(root) == before
    external = tmp_path / "recovery/provisioned"
    allowed = [str(external) if arg == str(destination) else arg for arg in command]
    # A root observer may remain exclusive during genuinely external provisioning.
    with lock.exclusive():
        child = subprocess.run(
            allowed,
            env={**os.environ, "MARGINALIA_DATA_ROOT": str(root)},
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert child.returncode == 0, "external fixture provisioning failed"
        assert external.is_dir()
        assert all(p.stat().st_mode & 0o077 == 0 for p in external.rglob("*") if p.is_file())
        assert fingerprint(root) == before


@pytest.mark.parametrize("entry", ["keyring", "generation", "rpc", "cli"])
@pytest.mark.parametrize("placement", ["parent", "leaf", "ancestor", "hidden"])
def test_invalid_output_set_refuses_before_any_mutation(tmp_path, monkeypatch, entry, placement):
    from gov_webui import generation_secrets

    captured = tmp_path / "data"
    library = captured / ".marginalia/shared/library.json"
    LibraryStore(
        library, default_context_id="project", writer_lock=WriterLock(captured, create=True)
    )
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(captured))
    directory = tmp_path / "recovery"
    directory.mkdir(mode=0o755)
    if placement == "parent":
        directory.rmdir()
        directory.symlink_to(library.parent, target_is_directory=True)
    elif placement == "ancestor":
        directory = tmp_path
    elif placement == "hidden" and entry in {"rpc", "cli"}:
        # A late invalid RPC descendant must be caught before issuer generation.
        (directory / "providerctl").symlink_to(library.parent, target_is_directory=True)
    elif placement == "hidden":
        # Resolve the final leaf outside capture while its publication parent is captured.
        external = directory / "external.json"
        external.write_text("{}")
        directory = library.parent
        names = (
            ("fixture-keyring.json",)
            if entry == "keyring"
            else ("marginalia-ag-issuer.pk8", "marginalia-evidence-keys.json")
        )
        for name in names:
            (directory / name).symlink_to(external)
    elif entry in {"rpc", "cli"}:
        (directory / "provider-identities.json").symlink_to(library)
    else:
        name = "fixture-keyring.json" if entry == "keyring" else "marginalia-evidence-keys.json"
        (directory / name).symlink_to(library)
    before = fingerprint(tmp_path)
    if entry == "cli":
        monkeypatch.setattr(sys, "argv", ["generation-secrets", str(directory)])
        assert generation_secrets.main() == 1
    else:
        with pytest.raises(WriterLockRequired):
            if entry == "keyring":
                create_keyring(directory / "fixture-keyring.json", key_id="fixture", key=b"k" * 32)
            elif entry == "generation":
                create_generation_secrets(directory, key_id="fixture")
            else:
                create_provider_rpc_identities(directory)
    assert fingerprint(tmp_path) == before


@pytest.mark.parametrize("entry", ["keyring", "generation", "rpc"])
def test_substitution_before_publication_refuses_and_cleans_original_directory(
    tmp_path, monkeypatch, entry
):
    from gov_webui import generation_secrets

    captured = tmp_path / "data"
    library = captured / ".marginalia/shared/library.json"
    LibraryStore(
        library, default_context_id="project", writer_lock=WriterLock(captured, create=True)
    )
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(captured))
    directory = tmp_path / "recovery"
    directory.mkdir(mode=0o700)
    retired = tmp_path / "retired"
    before = fingerprint(captured)
    changed = []

    def substitute():
        if not changed:
            changed.append(True)
            directory.rename(retired)
            directory.symlink_to(library.parent, target_is_directory=True)

    if entry == "keyring":
        fsync = os.fsync

        def during_staging(fd):
            fsync(fd)
            substitute()

        monkeypatch.setattr(os, "fsync", during_staging)
    else:
        generate = generation_secrets.Ed25519PrivateKey.generate

        def before_create():
            private = generate()
            substitute()
            return private

        monkeypatch.setattr(generation_secrets.Ed25519PrivateKey, "generate", before_create)
    with pytest.raises(WriterLockRequired):
        if entry == "keyring":
            create_keyring(directory / "fixture.json", key_id="fixture", key=b"k" * 32)
        elif entry == "generation":
            create_generation_secrets(directory, key_id="fixture")
        else:
            create_provider_rpc_identities(directory)
    assert changed == [True]
    assert fingerprint(captured) == before
    if entry == "rpc":
        # mkdir has no atomic creation descriptor: preserve uncertain directories.
        assert set(p.relative_to(retired) for p in retired.rglob("*")) == {
            Path("providerd"),
            Path("providerctl"),
        }
        assert all(p.is_dir() and p.stat().st_mode & 0o777 == 0o700 for p in retired.iterdir())
    else:
        assert not list(retired.rglob("*"))


def test_external_partial_failure_and_nonreplacement_controls(tmp_path, monkeypatch):
    from gov_webui import generation_secrets

    directory = tmp_path / "recovery"

    def unavailable_keyring(*args, **kwargs):
        raise OSError("fixture keyring failure")

    monkeypatch.setattr(generation_secrets, "create_keyring", unavailable_keyring)
    from test_controller_cleanup_review import cleanup_errors, retained_reports

    with pytest.raises(ExceptionGroup) as error:
        create_generation_secrets(directory, key_id="fixture")
    assert any(
        isinstance(e, OSError) and str(e) == "fixture keyring failure"
        for e in cleanup_errors(error.value)
    )
    issuer = directory / "marginalia-ag-issuer.pk8"
    assert list(directory.iterdir()) == [issuer]
    assert issuer.stat().st_mode & 0o777 == 0o600
    assert {r.path for r in retained_reports(error.value)} == {issuer}
    keyring = directory / "standalone.json"
    create_keyring(keyring, key_id="fixture", key=b"k" * 32)
    before = fingerprint(directory)
    with pytest.raises(FileExistsError):
        create_keyring(keyring, key_id="replacement", key=b"x" * 32)
    assert fingerprint(directory) == before
    assert Keyring.load(keyring).active_key_id == "fixture"


@pytest.mark.parametrize("mode", ["config", "all_secrets", "rpc_only"])
def test_cli_rejects_late_invalid_destination_before_creating_partial_set(
    tmp_path, monkeypatch, mode
):
    from gov_webui import generation_secrets, ag_provider_config

    captured = tmp_path / "data"
    library = captured / ".marginalia/shared/library.json"
    LibraryStore(
        library, default_context_id="project", writer_lock=WriterLock(captured, create=True)
    )
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(captured))
    directory = tmp_path / "recovery"
    directory.mkdir(mode=0o755)
    if mode == "config":
        (directory / "providerctl.toml").symlink_to(library)
        monkeypatch.setattr(
            ag_provider_config,
            "render_provider_configs",
            lambda *args, **kwargs: ("fixture daemon", "fixture client"),
        )
        monkeypatch.setattr(
            sys, "argv", ["config", "fixture-catalog", "fixture-public-metadata", str(directory)]
        )
        main = ag_provider_config.main
    else:
        (directory / "providerctl").symlink_to(library.parent, target_is_directory=True)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "secrets",
                str(directory),
                *(["--provider-identities-only"] if mode == "rpc_only" else []),
            ],
        )
        main = generation_secrets.main
    before = fingerprint(tmp_path)
    assert main() == 1
    assert fingerprint(tmp_path) == before


def test_all_output_cli_rolls_back_first_phase_and_modes_on_late_substitution(
    tmp_path, monkeypatch
):
    from gov_webui import generation_secrets

    captured = tmp_path / "data"
    library = captured / ".marginalia/shared/library.json"
    LibraryStore(
        library, default_context_id="project", writer_lock=WriterLock(captured, create=True)
    )
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(captured))
    directory = tmp_path / "recovery"
    directory.mkdir(mode=0o755)
    retired = tmp_path / "retired"
    generate = generation_secrets.create_generation_secrets
    first_phase = []

    def swap_after_first_phase(*args, **kwargs):
        result = generate(*args, **kwargs)
        first_phase.append({k: v for k, v in fingerprint(directory).items() if k != "."})
        directory.rename(retired)
        directory.symlink_to(library.parent, target_is_directory=True)
        return result

    monkeypatch.setattr(generation_secrets, "create_generation_secrets", swap_after_first_phase)
    monkeypatch.setattr(sys, "argv", ["secrets", str(directory)])
    before = fingerprint(captured)
    assert generation_secrets.main() == 1
    assert fingerprint(captured) == before
    assert {k: v for k, v in fingerprint(retired).items() if k != "."} == first_phase[0]
    assert set(retired.iterdir()) == {
        retired / "marginalia-ag-issuer.pk8",
        retired / "marginalia-evidence-keys.json",
    }
    assert retired.stat().st_mode & 0o777 == 0o755


def test_rpc_io_failure_retains_original_partial_failure_semantics(tmp_path, monkeypatch):
    from gov_webui import generation_secrets

    directory = tmp_path / "recovery"
    generate = generation_secrets._create_ring_identity
    count = []

    def fail_second(*args, **kwargs):
        count.append(True)
        if len(count) == 2:
            raise OSError("fixture second identity failure")
        return generate(*args, **kwargs)

    monkeypatch.setattr(generation_secrets, "_create_ring_identity", fail_second)
    from test_controller_cleanup_review import cleanup_errors, retained_reports

    with pytest.raises(ExceptionGroup) as error:
        create_provider_rpc_identities(directory)
    assert any(
        isinstance(e, OSError) and str(e) == "fixture second identity failure"
        for e in cleanup_errors(error.value)
    )
    first = directory / "providerd/rpc.pk8"
    assert {p for p in directory.rglob("*") if p.is_file()} == {first}
    assert first.stat().st_mode & 0o777 == 0o600
    assert {r.path for r in retained_reports(error.value)} == {first}
    assert (directory / "providerd").is_dir()
    assert (directory / "providerctl").is_dir()


@pytest.mark.parametrize("failure", ["io", "substitution"])
def test_config_cli_preserves_partial_io_contract_and_refuses_substitution(
    tmp_path, monkeypatch, failure
):
    from gov_webui import ag_provider_config
    from gov_webui.provisioning_custody import OutputCustody

    captured = tmp_path / "data"
    library = captured / ".marginalia/shared/library.json"
    LibraryStore(
        library, default_context_id="project", writer_lock=WriterLock(captured, create=True)
    )
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(captured))
    directory = tmp_path / "recovery"
    directory.mkdir(mode=0o700)
    retired = tmp_path / "retired"
    monkeypatch.setattr(
        ag_provider_config,
        "render_provider_configs",
        lambda *a, **k: ("fixture daemon", "fixture client"),
    )
    monkeypatch.setattr(sys, "argv", ["config", "catalog", "public-metadata", str(directory)])
    create = OutputCustody.create
    count = []

    def interrupted(custody, path, content):
        count.append(True)
        if failure == "io" and len(count) == 2:
            raise OSError("fixture second config failure")
        create(custody, path, content)
        if failure == "substitution":
            directory.rename(retired)
            directory.symlink_to(library.parent, target_is_directory=True)

    monkeypatch.setattr(OutputCustody, "create", interrupted)
    before = fingerprint(captured)
    assert ag_provider_config.main() == 1
    assert fingerprint(captured) == before
    if failure == "io":
        assert (directory / "providerd.toml").read_text() == "fixture daemon"
        assert not (directory / "providerctl.toml").exists()
    else:
        assert list(retired.iterdir()) == [retired / "providerd.toml"]
        assert (retired / "providerd.toml").read_text() == "fixture daemon"


INVENTORY_CASES = (
    [("evidence_store.py", "create_keyring", mode) for mode in ("precheck", "publication")]
    + [
        ("generation_secrets.py", owner, mode)
        for owner in ("create_generation_secrets", "create_provider_rpc_identities")
        for mode in ("precheck", "publication")
    ]
    + [
        ("generation_secrets.py", "main", mode)
        for mode in ("precheck", "all_generation", "all_rpc", "only_rpc")
    ]
    + [("ag_provider_config.py", "main", mode) for mode in ("precheck", "publication")]
)
INVENTORY_CASES += [("generation_secrets.py", "_create_ring_identity", "publication")]
INVENTORY_CASES += [
    ("provisioning_custody.py", "OutputCustody." + owner, mode)
    for owner, mode in [
        ("check", "placement"),
        ("__enter__", "publication"),
        ("_directory", "publication"),
        ("mkdir", "publication"),
        ("create", "publication"),
        ("atomic", "prepublish"),
        ("unlink", "retention"),
    ]
]


@pytest.mark.parametrize("filename,owner,removed", INVENTORY_CASES)
def test_inventory_rejects_missing_provisioning_boundary(tmp_path, filename, owner, removed):
    root = Path(__file__).parents[1]
    source = tmp_path / "src/gov_webui" / filename
    source.parent.mkdir(parents=True)
    tree = ast.parse((root / "src/gov_webui" / filename).read_text())
    if "." in owner:
        cls, method = owner.split(".")
        container = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls)
    else:
        container, method = tree, owner
    function = next(
        n for n in container.body if isinstance(n, ast.FunctionDef) and n.name == method
    )
    if removed == "precheck":
        node = next(
            n
            for n in ast.walk(function)
            if isinstance(n, ast.With)
            and any(
                isinstance(i.context_expr, ast.Call)
                and ast.unparse(i.context_expr.func) == "OutputCustody"
                for i in n.items
            )
        )
        node.items[0].context_expr = ast.Call(
            func=ast.Name(id="unguarded_outputs", ctx=ast.Load()), args=[], keywords=[]
        )
    elif removed == "retention":
        call = next(
            n
            for n in ast.walk(function)
            if isinstance(n, ast.Call) and ast.unparse(n.func) == "self._retain_for_review"
        )
        call.func = ast.Name(id="missing_retention", ctx=ast.Load())
    elif removed in {"publication", "prepublish", "placement"}:
        checks = [
            n
            for n in ast.walk(function)
            if isinstance(n, ast.Expr)
            and isinstance(n.value, ast.Call)
            and (
                ast.unparse(n.value) in {"custody.check()", "self.check()"}
                or (removed == "placement" and ast.unparse(n.value.func) == "reject_captured_paths")
            )
        ]
        checks.sort(key=lambda n: n.lineno)
        chosen = (
            checks[-2]
            if removed == "prepublish"
            else checks[0]
            if removed == "placement"
            else checks[-1]
        )
        chosen.value = ast.Constant(None)
    else:
        branch = next(
            n
            for n in ast.walk(function)
            if isinstance(n, ast.If) and ast.unparse(n.test) == "arguments.provider_identities_only"
        )
        nodes = branch.body if removed == "only_rpc" else branch.orelse
        target = (
            "create_generation_secrets"
            if removed == "all_generation"
            else "create_provider_rpc_identities"
        )
        call = next(
            c
            for n in nodes
            for c in ast.walk(n)
            if isinstance(c, ast.Call) and ast.unparse(c.func) == target
        )
        call.func = ast.Name(id="unguarded_provision", ctx=ast.Load())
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
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"UNLOCKED src/gov_webui/{filename}:{owner} (external provisioning)" in result.stdout
