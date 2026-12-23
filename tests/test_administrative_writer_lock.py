"""Task 5D boundaries, using synthetic state and processes only."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from gov_webui.context_store import GovernorContextManager
from gov_webui.context_summary import ContextSummaryStore
from gov_webui.incident_store import IncidentStore
from gov_webui.project_store import CodeProjectStore
from gov_webui.state_layout import migrate_state_layout
from gov_webui.writer_lock import WriterLock, WriterLockRequired


@pytest.mark.parametrize(
    "operation", ["summary", "context", "incident", "code", "layout", "registry"]
)
def test_uninjected_writes_preserve_absent_root(tmp_path, operation):
    root = tmp_path / "absent"
    with pytest.raises(WriterLockRequired):
        if operation == "summary":
            ContextSummaryStore(root).set_enabled(True)
        elif operation == "context":
            GovernorContextManager(root)
        elif operation == "incident":
            IncidentStore(root, "project").record_occurrence("one", {})
        elif operation == "code":
            CodeProjectStore(root).add_phase("one")
        elif operation == "registry":
            from gov_webui.remediation_store import RemediationStore

            RemediationStore(root / "registry.sqlite")
        else:
            migrate_state_layout(root)
    assert not root.exists()


def test_external_install_rejects_captured_and_symlink_placement(tmp_path, monkeypatch):
    from gov_webui.remediation_controllers import install_bytes

    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(root))
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    for parent in (root, alias):
        with pytest.raises(WriterLockRequired):
            install_bytes(parent / "uncoordinated.json", b"{}")
    assert list(root.iterdir()) == []


def test_target_marker_requires_target_lock_and_exact_owner(tmp_path):
    from gov_webui.target_maintenance import mutate_marker

    lock = WriterLock(tmp_path, create=True)
    with pytest.raises(WriterLockRequired):
        mutate_marker(tmp_path, None, "create", "owner")
    mutate_marker(tmp_path, lock, "create", "owner")
    path = tmp_path / ".marginalia/shared/maintenance.txt"
    assert path.read_text() == "owner"
    with pytest.raises((ValueError, FileExistsError)):
        mutate_marker(tmp_path, lock, "create", "other")
    with pytest.raises(ValueError):
        mutate_marker(tmp_path, lock, "remove", "other")
    assert path.read_text() == "owner"
    mutate_marker(tmp_path, lock, "remove", "owner")
    assert not path.exists()


def test_unsupported_registry_exact_ids_durable_idempotent(tmp_path):
    from gov_webui.unsupported_writers import mark_unsupported_writer, unsupported_writer_ids

    lock = WriterLock(tmp_path, create=True)
    with pytest.raises(WriterLockRequired):
        mark_unsupported_writer(tmp_path, None, "CODE-02")
    for operation in ("CODE-02", "EXT-05", "EXT-06"):
        mark_unsupported_writer(tmp_path, lock, operation)
    path = tmp_path / ".marginalia/unsupported-writers.json"
    before = path.read_bytes()
    mark_unsupported_writer(tmp_path, lock, "CODE-02")
    assert path.read_bytes() == before
    assert set(unsupported_writer_ids(tmp_path)) == {"CODE-02", "EXT-05", "EXT-06"}
    value = json.loads(before)
    assert value["schema"] == "marginalia.unsupported-writers/v1"
    assert set(value) == {"schema", "operations"}
    assert all(isinstance(timestamp, str) for timestamp in value["operations"].values())
    with pytest.raises(ValueError):
        mark_unsupported_writer(tmp_path, lock, "secret command text")
    assert path.read_bytes() == before
    with pytest.raises(WriterLockRequired):
        mark_unsupported_writer(tmp_path, WriterLock(tmp_path / "wrong", create=True), "CODE-02")


@pytest.mark.parametrize(
    "operation",
    ["summary", "incident", "context", "layout", "registry", "target", "unsupported", "preflight"],
)
def test_real_process_local_writes_exclude_capture(tmp_path, operation):
    script = r"""
import sys
from pathlib import Path
from gov_webui.writer_lock import WriterLock, WriterLockTimeout
root=Path(sys.argv[1]); operation=sys.argv[2]
lock=WriterLock(root, create=True, timeout_seconds=.08)
try:
 if operation=='summary':
  from gov_webui.context_summary import ContextSummaryStore
  ContextSummaryStore(root/'ctx', writer_lock=lock).set_enabled(True)
 elif operation=='incident':
  from gov_webui.incident_store import IncidentStore
  IncidentStore(root, 'project', writer_lock=lock).record_occurrence('one', {})
 elif operation=='context':
  from gov_webui.context_store import GovernorContextManager
  GovernorContextManager(root/'contexts', writer_lock=lock).create('one')
 elif operation=='layout':
  from gov_webui.state_layout import migrate_state_layout
  migrate_state_layout(root, writer_lock=lock)
 elif operation=='registry':
  from gov_webui.remediation_store import RemediationStore
  RemediationStore(root/'registry.sqlite', writer_lock=lock)
 elif operation=='preflight':
  from gov_webui.ops import migration_preflight
  migration_preflight(data_root=root,default_context_id='one',apply_migrations=True,writer_lock=lock)
 elif operation=='target':
  from gov_webui.target_maintenance import mutate_marker
  mutate_marker(root, lock, 'create', 'owner')
 else:
  from gov_webui.unsupported_writers import mark_unsupported_writer
  mark_unsupported_writer(root, lock, 'EXT-06')
except WriterLockTimeout:
 sys.exit(23)
"""
    lock = WriterLock(tmp_path, create=True)
    with lock.exclusive():
        result = subprocess.run(
            [sys.executable, "-c", script, str(tmp_path), operation],
            capture_output=True,
            text=True,
            timeout=8,
        )
        assert result.returncode == 23, result.stderr
        assert sorted(p.name for p in tmp_path.iterdir()) == [".marginalia"]
    with lock.shared():
        result = subprocess.run(
            [sys.executable, "-c", script, str(tmp_path), operation],
            capture_output=True,
            text=True,
            timeout=8,
        )
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("surface", ["sandbox", "deployment", "image", "agent", "driver", "cut"])
def test_external_surfaces_reject_captured_roots_before_effect(tmp_path, monkeypatch, surface):
    from types import SimpleNamespace

    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(root))
    with pytest.raises(WriterLockRequired):
        if surface == "sandbox":
            from gov_webui.remediation_controllers import TrustedSandbox

            TrustedSandbox(root, SimpleNamespace(validate=lambda: None))
        elif surface == "deployment":
            from gov_webui.remediation_controllers import DeploymentController

            DeploymentController(
                root,
                inspect_target=None,
                deploy_artifact=None,
                verify_artifact=None,
                rollback_artifact=None,
            )
        elif surface == "image":
            from gov_webui.remediation_image import QualifiedImageProof

            QualifiedImageProof(root)
        elif surface == "agent":
            from gov_webui.remediation_agent import CodingAgent

            CodingAgent(
                SimpleNamespace(data={}),
                root,
                tmp_path / "ref",
                tmp_path / "state",
                None,
                test_runner=None,
                owner_check=None,
            )
        elif surface == "driver":
            from gov_webui.remediation_driver import RemediationActionDriver

            RemediationActionDriver(None, None, root)
        else:
            from gov_webui.household_cut import _clone

            _clone(tmp_path / "source", root / "copy", maximum_bytes=1024)
    assert list(root.iterdir()) == []


@pytest.mark.asyncio
async def test_local_command_records_exact_id_then_releases_lock(tmp_path, monkeypatch):
    from test_local_command_provider import _catalog, _executable
    from gov_webui.model_providers import LocalCommandTransport
    from gov_webui.unsupported_writers import unsupported_writer_ids

    root = tmp_path / "data"
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(root))
    child = _executable(
        tmp_path / "command",
        """import os,json
from pathlib import Path
from gov_webui.writer_lock import WriterLock
root=Path(os.environ['MARGINALIA_DATA_ROOT'])
with WriterLock(root,create=False,timeout_seconds=.05).exclusive():
 print(json.dumps({'role':'assistant','content':'checkpointed'}))
""",
    )
    catalog, env = _catalog(tmp_path, child)
    env["MARGINALIA_DATA_ROOT"] = str(root)
    response = await LocalCommandTransport(
        catalog.resolve("command-writing"), environ=env
    ).complete("secret story")
    assert response.content == "checkpointed"
    assert set(unsupported_writer_ids(root)) == {"EXT-06"}
    assert b"secret story" not in (root / ".marginalia/unsupported-writers.json").read_bytes()


def test_synthetic_append_requires_explicit_lock(tmp_path):
    from gov_webui.synthetic_worker import _append_record

    path = tmp_path / "history.jsonl"
    with pytest.raises(WriterLockRequired):
        _append_record(path, {"result": "PASS"})
    assert not path.exists()
    _append_record(path, {"result": "PASS"}, writer_lock=WriterLock(tmp_path, create=True))
    assert json.loads(path.read_text()) == {"result": "PASS"}


def test_layout_refuses_symlink_targets_before_move(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    app = tmp_path / ".marginalia"
    app.mkdir()
    (app / "contexts").symlink_to(outside, target_is_directory=True)
    from gov_webui.state_layout import StateLayoutError

    with pytest.raises(StateLayoutError):
        migrate_state_layout(tmp_path, writer_lock=WriterLock(tmp_path, create=True))
    assert not (tmp_path / "marginalia").exists()


def test_unsupported_publication_failure_prevents_command(tmp_path, monkeypatch):
    from gov_webui import durable_io, unsupported_writers

    def refuse(*args, **kwargs):
        raise OSError("synthetic prepublication failure")

    monkeypatch.setattr(durable_io.os, "replace", refuse)
    with pytest.raises(OSError):
        unsupported_writers.mark_unsupported_writer(
            tmp_path, WriterLock(tmp_path, create=True), "EXT-05"
        )
    assert unsupported_writers.unsupported_writer_ids(tmp_path) == {}


def test_unsupported_published_uncertainty_retains_refusal(tmp_path, monkeypatch):
    from gov_webui import durable_io, unsupported_writers

    original = durable_io.os.replace

    def publish_then_fail(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("synthetic postpublication failure")

    monkeypatch.setattr(durable_io.os, "replace", publish_then_fail)
    with pytest.raises(durable_io.PublicationUncertainError):
        unsupported_writers.mark_unsupported_writer(
            tmp_path, WriterLock(tmp_path, create=True), "EXT-06"
        )
    assert set(unsupported_writers.unsupported_writer_ids(tmp_path)) == {"EXT-06"}


def test_unsupported_registry_survives_process_exit(tmp_path):
    subprocess.run(
        [
            sys.executable,
            "-c",
            """from pathlib import Path
import sys
from gov_webui.unsupported_writers import mark_unsupported_writer
from gov_webui.writer_lock import WriterLock
root=Path(sys.argv[1]);mark_unsupported_writer(root,WriterLock(root,create=True),'CODE-02')
""",
            str(tmp_path),
        ],
        check=True,
        timeout=8,
    )
    from gov_webui.unsupported_writers import unsupported_writer_ids

    assert set(unsupported_writer_ids(tmp_path)) == {"CODE-02"}


def test_native_delegate_records_before_unlocked_child(tmp_path, monkeypatch):
    from gov_webui import provider_cli
    from gov_webui.unsupported_writers import unsupported_writer_ids

    root = tmp_path / "data"
    child = tmp_path / "native"
    child.write_text("""#!/usr/bin/env python3
import os
from pathlib import Path
from gov_webui.writer_lock import WriterLock
from gov_webui.unsupported_writers import unsupported_writer_ids
root=Path(os.environ['MARGINALIA_DATA_ROOT'])
assert set(unsupported_writer_ids(root))=={'EXT-05'}
with WriterLock(root,create=False,timeout_seconds=.05).exclusive(): pass
""")
    child.chmod(0o700)
    monkeypatch.setenv("CODEX_NATIVE_PATH", str(child))
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(root))
    assert provider_cli._delegate_native([], None) == 0
    assert set(unsupported_writer_ids(root)) == {"EXT-05"}


@pytest.mark.parametrize(
    "filename,class_name,method",
    [
        ("context_summary.py", "ContextSummaryStore", "save_policy"),
        ("context_store.py", "GovernorContextManager", "create"),
        ("incident_store.py", "IncidentStore", "submit"),
        ("project_store.py", "CodeProjectStore", "put_file"),
        ("remediation_store.py", "RemediationStore", "_initialize"),
    ],
)
def test_census_rejects_removed_admin_boundary(tmp_path, filename, class_name, method):
    from tools.audit_writers import unlocked_creative_boundaries

    target = tmp_path / "src/gov_webui" / filename
    target.parent.mkdir(parents=True)
    target.write_text(f"class {class_name}:\n    def {method}(self): pass\n")
    assert any(f"{class_name}.{method}" in row for row in unlocked_creative_boundaries(tmp_path))


@pytest.mark.parametrize(
    "filename,old",
    [
        ("model_providers.py", 'mark_configured_command("EXT-06", environ=self._environ)'),
        ("provider_cli.py", 'mark_configured_command("EXT-05")'),
        (
            "adapter.py",
            'mark_unsupported_writer(Path(MARGINALIA_DATA_ROOT), _get_writer_lock(), "CODE-02")',
        ),
        ("remediation_target.py", "gov_webui.target_maintenance"),
        ("remediation_controllers.py", "reject_captured_paths(path.parent, path)"),
    ],
)
def test_inventory_rejects_missing_external_boundary(tmp_path, filename, old):
    from tools.audit_writers import unlocked_creative_boundaries

    path = tmp_path / "src/gov_webui" / filename
    path.parent.mkdir(parents=True)
    source = (Path(__file__).parents[1] / "src/gov_webui" / filename).read_text()
    if old.startswith("mark_unsupported_writer("):
        import ast

        call = next(
            n
            for n in ast.walk(ast.parse(source))
            if isinstance(n, ast.Call) and ast.unparse(n.func) == "mark_unsupported_writer"
        )
        old = ast.get_source_segment(source, call)
    assert old in source
    path.write_text(source.replace(old, "None" if "(" in old else "uncoordinated_target"))
    assert unlocked_creative_boundaries(tmp_path)


def test_worker_captured_status_needs_explicit_root_authority(tmp_path, monkeypatch):
    from gov_webui.remediation_worker import RemediationWorker

    root = tmp_path / "data"
    output = root / ".marginalia/contexts/one/marginalia/incidents/status"
    output.mkdir(parents=True, mode=0o700)
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(root))
    worker = object.__new__(RemediationWorker)
    worker.writer_lock = None
    worker.user_requests = {
        "job": [(output.parent, {"incident_id": "one", "project_id": "p"}, "hash", {}, "request")]
    }
    with pytest.raises(WriterLockRequired):
        worker._publish("job")
    assert list(output.iterdir()) == []
    worker.writer_lock = WriterLock(root, create=True)
    worker._publish("job")
    assert json.loads((output / "repair-one.json").read_text())["terminal"] == "OPEN"


def test_corrupt_layout_marker_refuses_before_tree_move(tmp_path):
    (tmp_path / ".governor").mkdir()
    app = tmp_path / ".marginalia"
    app.mkdir()
    (app / "state-layout.json").write_text("{broken")
    from gov_webui.state_layout import StateLayoutError

    with pytest.raises(StateLayoutError):
        migrate_state_layout(tmp_path, writer_lock=WriterLock(tmp_path, create=True))
    assert (tmp_path / ".governor").is_dir() and not (tmp_path / ".governor").is_symlink()
    assert not (app / "contexts").exists()


@pytest.mark.asyncio
async def test_accepted_code_records_then_executes_without_root_lock(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from gov_webui import adapter
    from gov_webui.unsupported_writers import unsupported_writer_ids

    root = tmp_path / "data"
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(root))
    monkeypatch.setattr(adapter, "MARGINALIA_DATA_ROOT", str(root))
    monkeypatch.setattr(adapter, "_get_writer_lock", lambda: WriterLock(root, create=True))
    code = """import os
from pathlib import Path
from gov_webui.unsupported_writers import unsupported_writer_ids
from gov_webui.writer_lock import WriterLock
root=Path(os.environ['MARGINALIA_DATA_ROOT'])
assert set(unsupported_writer_ids(root))=={'CODE-02'}
with WriterLock(root,create=False,timeout_seconds=.05).exclusive(): print('released')
"""
    monkeypatch.setattr(
        adapter,
        "_get_project_store",
        lambda: SimpleNamespace(
            get_state=lambda: {"files": {"main.py": {}}}, get_file_content=lambda _: code
        ),
    )
    monkeypatch.setattr(adapter, "_resolve_context", lambda: (None, None))
    response = await adapter.code_run(adapter.RunRequest(filepath="main.py"))
    assert response["success"] and response["stdout"].strip() == "released", response
    assert set(unsupported_writer_ids(root)) == {"CODE-02"}


def test_target_marker_removal_serializes_owner_check_with_unlink(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from gov_webui.target_maintenance import mutate_marker

    mutate_marker(tmp_path, WriterLock(tmp_path, create=True), "create", "first")
    path = tmp_path / ".marginalia/shared/maintenance.txt"
    observed, release, replaced = threading.Event(), threading.Event(), threading.Event()
    identity = (path.stat().st_dev, path.stat().st_ino)
    original = os.read

    def paused_read(descriptor, bound):
        value = original(descriptor, bound)
        info = os.fstat(descriptor)
        if (info.st_dev, info.st_ino) == identity and threading.current_thread().name.startswith(
            "remover"
        ):
            observed.set()
            assert release.wait(3)
        return value

    monkeypatch.setattr(os, "read", paused_read)

    def remove_first():
        threading.current_thread().name = "remover"
        mutate_marker(tmp_path, WriterLock(tmp_path, create=True), "remove", "first")

    def replace_owner():
        try:
            mutate_marker(tmp_path, WriterLock(tmp_path, create=True), "remove", "first")
        except FileNotFoundError:
            pass
        mutate_marker(tmp_path, WriterLock(tmp_path, create=True), "create", "second")
        replaced.set()

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(remove_first)
        assert observed.wait(3)
        second = pool.submit(replace_owner)
        try:
            assert not replaced.wait(0.15), "another owner entered the marker transaction"
        finally:
            release.set()
        first.result(3)
        second.result(3)
    assert path.read_text() == "second"


@pytest.mark.parametrize("surface", ["registry", "synthetic"])
def test_captured_checkpoint_rejects_lock_for_different_root(tmp_path, monkeypatch, surface):
    root = tmp_path / "data"
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(root))
    wrong = tmp_path / "wrong"
    with pytest.raises(WriterLockRequired):
        if surface == "registry":
            from gov_webui.remediation_store import RemediationStore

            RemediationStore(root / "registry.sqlite", writer_lock=WriterLock(wrong, create=True))
        else:
            from gov_webui.synthetic_worker import _append_record

            _append_record(root / "history.jsonl", {}, writer_lock=WriterLock(wrong, create=True))
    assert not root.exists() and not wrong.exists()


def test_context_activation_requires_authority_before_local_validation():
    from gov_webui.context_ops import ContextOperations

    operations = object.__new__(ContextOperations)
    operations.writer_lock = None
    operations._projects = lambda **kwargs: []
    with pytest.raises(WriterLockRequired):
        operations.activate(enabled=False)


@pytest.mark.asyncio
async def test_context_provider_work_releases_capture_lock(tmp_path):
    from gov_webui.context_maintenance import ContextMaintainer
    from test_context_budget import WordCounter
    from test_context_maintenance import maintenance_policy, result_for, make_session

    async def generate(messages, model):
        with WriterLock(tmp_path, create=False, timeout_seconds=0.05).exclusive():
            pass
        return result_for(messages, 1)

    store = ContextSummaryStore(tmp_path, writer_lock=WriterLock(tmp_path, create=True))
    session = make_session()
    maintainer = ContextMaintainer(
        store=store,
        policy=maintenance_policy(),
        counter=WordCounter(),
        configured_model="claude",
        provider_id="fixture",
        model_id="claude",
        generate=generate,
    )
    summary = await maintainer.maintain(session, session.messages)
    assert store.load(session) == summary


@pytest.mark.parametrize(
    "document",
    [
        "{invalid",
        '{"schema":"marginalia.unsupported-writers/v1","operations":{},"command":"sensitive"}',
        '{"schema":"marginalia.unsupported-writers/v1","operations":{"unknown":"2026-11-03T00:00:00+00:00"}}',
        '{"schema":"marginalia.unsupported-writers/v1","operations":{"CODE-02":"sensitive"}}',
    ],
)
def test_malformed_unsupported_registry_refuses_without_disclosing(tmp_path, document):
    from gov_webui.unsupported_writers import unsupported_writer_ids

    directory = tmp_path / ".marginalia"
    directory.mkdir()
    path = directory / "unsupported-writers.json"
    path.write_text(document)
    with pytest.raises(WriterLockRequired) as error:
        unsupported_writer_ids(tmp_path)
    assert "sensitive" not in str(error.value)
    assert path.read_text() == document


@pytest.mark.asyncio
async def test_registry_failure_prevents_local_command_spawn(tmp_path, monkeypatch):
    from gov_webui import unsupported_writers
    from gov_webui.model_providers import LocalCommandTransport
    from test_local_command_provider import _catalog, _executable

    executed = tmp_path / "executed"
    child = _executable(
        tmp_path / "command", f"from pathlib import Path\nPath({str(executed)!r}).touch()\n"
    )
    catalog, env = _catalog(tmp_path, child)
    env["MARGINALIA_DATA_ROOT"] = str(tmp_path / "data")

    def refuse(*args, **kwargs):
        raise OSError("fixture registry failure")

    monkeypatch.setattr(unsupported_writers, "write_json_atomic", refuse)
    with pytest.raises(OSError):
        await LocalCommandTransport(catalog.resolve("command-writing"), environ=env).complete(
            "secret"
        )
    assert not executed.exists()


@pytest.mark.asyncio
async def test_local_cli_wrapper_records_both_exact_boundaries(tmp_path, monkeypatch):
    from gov_webui import provider_cli
    from gov_webui.unsupported_writers import unsupported_writer_ids
    from test_local_command_provider import _catalog, _executable

    root = tmp_path / "data"
    child = _executable(
        tmp_path / "command",
        """import os,json
from pathlib import Path
from gov_webui.writer_lock import WriterLock
from gov_webui.unsupported_writers import unsupported_writer_ids
root=Path(os.environ['MARGINALIA_DATA_ROOT'])
assert set(unsupported_writer_ids(root))=={'EXT-05','EXT-06'}
with WriterLock(root,create=False,timeout_seconds=.05).exclusive():
 print(json.dumps({'role':'assistant','content':'checkpointed'}))
""",
    )
    catalog, env = _catalog(tmp_path, child)
    env["MARGINALIA_DATA_ROOT"] = str(root)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    await provider_cli._run_local_command(catalog.resolve("command-writing"), "secret")
    assert set(unsupported_writer_ids(root)) == {"EXT-05", "EXT-06"}


@pytest.mark.asyncio
async def test_remote_http_wrapper_does_not_record_unsupported(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from gov_webui import provider_cli
    from gov_webui.model_providers import ProviderChunk
    from gov_webui.unsupported_writers import unsupported_writer_ids

    root = tmp_path / "data"
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(root))

    async def stream(messages):
        yield ProviderChunk(content="fixture")

    monkeypatch.setattr(
        provider_cli, "AnthropicMessagesTransport", lambda _: SimpleNamespace(stream=stream)
    )
    await provider_cli._run_http_provider(SimpleNamespace(protocol="anthropic-messages"), "secret")
    assert unsupported_writer_ids(root) == {} and not root.exists()


def test_applying_preflight_requires_explicit_root_lock(tmp_path):
    from gov_webui.ops import migration_preflight

    with pytest.raises(WriterLockRequired):
        migration_preflight(
            data_root=tmp_path / "absent", default_context_id="one", apply_migrations=True
        )
    assert not (tmp_path / "absent").exists()


def test_readonly_preflight_has_no_writer_effect(tmp_path, monkeypatch):
    from gov_webui.library_store import LibraryStore
    from gov_webui.ops import migration_preflight

    lock = WriterLock(tmp_path, create=True)
    migrate_state_layout(tmp_path, writer_lock=lock)
    LibraryStore(
        tmp_path / ".marginalia/shared/library.json", default_context_id="one", writer_lock=lock
    )
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    def refuse(_):
        raise AssertionError("read-only preflight acquired root ownership")

    monkeypatch.setattr(WriterLock, "shared", refuse)
    result = migration_preflight(data_root=tmp_path, default_context_id="one")
    assert result["ready"]
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize(
    "method_name",
    [
        "register_incident",
        "record_user_request",
        "record_source_reconciliation",
        "claim",
        "renew",
        "require_budget_review",
        "release",
        "append_stage",
        "record_action_intent",
        "record_action_result",
        "release_pre_effect_deployment_slot",
        "release_deployment_slot",
        "reconcile_action",
        "close_job",
        "_append",
        "_record_result",
    ],
)
def test_remediation_public_writes_require_authority_before_validation(method_name):
    import inspect
    from gov_webui.remediation_store import RemediationStore

    store = object.__new__(RemediationStore)
    store.writer_lock = None
    method = getattr(store, method_name)
    arguments = {
        name: None
        for name, parameter in inspect.signature(method).parameters.items()
        if parameter.default is inspect.Parameter.empty
    }
    with pytest.raises(WriterLockRequired):
        method(**arguments)


def test_existing_target_gate_cannot_be_reclaimed_even_by_same_profile(tmp_path):
    from gov_webui.target_maintenance import mutate_marker

    lock = WriterLock(tmp_path, create=True)
    mutate_marker(tmp_path, lock, "create", "same-profile")
    with pytest.raises(FileExistsError):
        mutate_marker(tmp_path, lock, "create", "same-profile")
    assert (tmp_path / ".marginalia/shared/maintenance.txt").read_text() == "same-profile"


def test_captured_remediation_reads_never_checkpoint_retained_wal(tmp_path, monkeypatch):
    from gov_webui.remediation_store import RemediationStore

    root = tmp_path / "data"
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(root))
    lock = WriterLock(root, create=True)
    path = root / "registry.sqlite"
    store = RemediationStore(path, writer_lock=lock)
    # A killed writer leaves a committed WAL without closing/checkpointing it.
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            """import sqlite3,sys,os
c=sqlite3.connect(sys.argv[1]);c.execute('PRAGMA wal_autocheckpoint=0')
c.execute("INSERT INTO metadata VALUES ('synthetic-read-probe','retained')");c.commit();os._exit(17)
""",
            str(path),
        ],
        timeout=8,
    )
    assert child.returncode == 17
    wal = Path(str(path) + "-wal")
    before = (path.read_bytes(), wal.read_bytes())
    with lock.exclusive():
        assert store.jobs() == []
        assert path.read_bytes() == before[0]
        assert wal.exists() and wal.read_bytes() == before[1]
