"""MON-01 is external-only for direct calls and the actual standalone script."""

from datetime import datetime, timezone
import ast
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from gov_webui.library_store import LibraryStore
from gov_webui.writer_lock import WriterLock, WriterLockRequired

REPO = Path(__file__).parents[1]
SCRIPT = REPO / "tools/monitoring/synthetic_status.py"
spec = importlib.util.spec_from_file_location("placement_monitor", SCRIPT)
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)


def tree(root):
    return {
        str(p.relative_to(root)): (
            p.lstat().st_mode,
            os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None,
        )
        for p in (root, *root.rglob("*"))
    }


def command(entry, output, records):
    if entry == "cli":
        # Match the service's standalone interpreter: no site packages/PYTHONPATH.
        return [
            sys.executable,
            "-B",
            "-I",
            "-S",
            str(SCRIPT),
            "--records",
            str(records),
            "--models",
            "fixture@3600",
            "--probe-timeout",
            "10",
            "--output",
            str(output),
        ]
    program = """
import importlib.util
from pathlib import Path
import sys
spec = importlib.util.spec_from_file_location('monitor', sys.argv[1])
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)
monitor.atomic_write(Path(sys.argv[2]), 'external fixture output\\n')
"""
    return [sys.executable, "-B", "-I", "-S", "-c", program, str(SCRIPT), str(output)]


@pytest.mark.parametrize("entry", ["direct", "cli"])
@pytest.mark.parametrize("existing", [False, True])
def test_monitor_refuses_capture_during_and_after_exclusive_ownership(tmp_path, entry, existing):
    root = tmp_path / "data"
    output = root / ".marginalia/shared/library.json"
    output.parent.mkdir(parents=True)
    if existing:
        LibraryStore(
            output, default_context_id="project", writer_lock=WriterLock(root, create=True)
        )
    records = tmp_path / "observations.jsonl"
    records.write_text(
        json.dumps(
            {
                "event": "governor_synthetic",
                "model": "fixture",
                "result": "PASS",
                "receipt_id": "fixture-receipt",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
        + "\n"
    )
    external = tmp_path / "external/metrics.prom"
    environment = {**os.environ, "MARGINALIA_DATA_ROOT": str(root)}
    with WriterLock(root, create=True).exclusive():
        before = tree(root)
        refused = subprocess.run(
            command(entry, output, records),
            env=environment,
            text=True,
            capture_output=True,
            timeout=10,
        )
        assert refused.returncode != 0 and "WriterLockRequired" in refused.stderr, refused
        assert tree(root) == before
        allowed = subprocess.run(
            command(entry, external, records),
            env=environment,
            text=True,
            capture_output=True,
            timeout=10,
        )
        assert allowed.returncode == 0, allowed.stderr
        assert external.is_file()
        assert stat.S_IMODE(external.stat().st_mode) == 0o600
        assert tree(root) == before
    refused = subprocess.run(
        command(entry, output, records), env=environment, text=True, capture_output=True, timeout=10
    )
    assert refused.returncode != 0 and "WriterLockRequired" in refused.stderr, refused
    assert tree(root) == before


@pytest.mark.parametrize(
    "placement", ["parent_alias", "destination_alias", "hidden_parent", "ancestor", "descendant"]
)
def test_monitor_refuses_overlaps_and_aliases_before_any_creation(tmp_path, monkeypatch, placement):
    root = tmp_path / "data"
    library = root / ".marginalia/shared/library.json"
    LibraryStore(library, default_context_id="project", writer_lock=WriterLock(root, create=True))
    external = tmp_path / "external"
    external.mkdir()
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(root))
    if placement == "parent_alias":
        (external / "alias").symlink_to(library.parent, target_is_directory=True)
        output = external / "alias/new/metrics.prom"
    elif placement == "destination_alias":
        output = external / "metrics.prom"
        output.symlink_to(library)
    elif placement == "hidden_parent":
        target = external / "retained.prom"
        target.write_bytes(b"retained external bytes")
        output = library.parent / "hidden.prom"
        output.symlink_to(target)
    elif placement == "ancestor":
        output = tmp_path
    else:
        output = root / "fresh/nested/metrics.prom"
    before = tree(tmp_path)
    with pytest.raises(WriterLockRequired):
        monitor.atomic_write(output, "must not publish")
    assert tree(tmp_path) == before


@pytest.mark.parametrize("existing", [False, True])
def test_cli_input_error_cannot_publish_to_captured_library(tmp_path, existing):
    root = tmp_path / "data"
    output = root / ".marginalia/shared/library.json"
    output.parent.mkdir(parents=True)
    if existing:
        LibraryStore(
            output, default_context_id="project", writer_lock=WriterLock(root, create=True)
        )
    before = tree(root)
    child = subprocess.run(
        command("cli", output, tmp_path / "missing-records.jsonl"),
        env={**os.environ, "MARGINALIA_DATA_ROOT": str(root)},
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert child.returncode != 0 and "WriterLockRequired" in child.stderr, child
    assert tree(root) == before


def test_failed_external_replace_preserves_previous_output_and_cleans_staging(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    output = tmp_path / "external/metrics.prom"
    output.parent.mkdir()
    output.write_bytes(b"previous metrics")
    before = tree(tmp_path)

    def fail_replace(*args, **kwargs):
        raise OSError("fixture replacement failure")

    monkeypatch.setattr(monitor.os, "replace", fail_replace)
    with pytest.raises(OSError, match="fixture replacement failure"):
        monitor.atomic_write(output, "new metrics")
    assert tree(tmp_path) == before


@pytest.mark.parametrize("substitution", ["parent", "destination"])
def test_monitor_rechecks_publication_and_cleans_original_external_temp(
    tmp_path, monkeypatch, substitution
):
    root = tmp_path / "data"
    library = root / ".marginalia/shared/library.json"
    LibraryStore(library, default_context_id="project", writer_lock=WriterLock(root, create=True))
    external = tmp_path / "external"
    external.mkdir()
    retired = tmp_path / "retired-external"
    output = external / "metrics.prom"
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(root))
    before = tree(root)
    fsync = os.fsync
    changed = []

    def substitute_after_staging(fd):
        fsync(fd)
        if not changed:
            changed.append(True)
            if substitution == "parent":
                external.rename(retired)
                external.symlink_to(library.parent, target_is_directory=True)
            else:
                output.symlink_to(library)

    monkeypatch.setattr(monitor.os, "fsync", substitute_after_staging)
    with pytest.raises(WriterLockRequired):
        monitor.atomic_write(output, "must not publish")
    assert changed == [True]
    assert tree(root) == before
    assert not list(tmp_path.rglob(".marginalia-synthetic-*"))
    assert not (retired / "metrics.prom").exists()


def test_external_projection_and_failure_preserve_exact_metrics_and_private_mode(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(monitor.time, "time", lambda: 2000.25)
    records = tmp_path / "records.jsonl"
    records.write_text(
        '{"event":"governor_synthetic","model":"fixture","result":"PASS",'
        '"receipt_id":"fixture-receipt","timestamp":"1970-01-01T00:31:40+00:00"}\n'
    )
    output = tmp_path / "external/metrics.prom"
    args = [
        "--records",
        str(records),
        "--models",
        "fixture@3600",
        "--probe-timeout",
        "10",
        "--output",
        str(output),
    ]
    samples = (
        'marginalia_synthetic_consecutive_failures{model="fixture"} 0\n'
        'marginalia_synthetic_failure_open{model="fixture"} 0\n'
        'marginalia_synthetic_observation_timestamp_seconds{model="fixture"} 1900.0\n'
        'marginalia_synthetic_success_timestamp_seconds{model="fixture"} 1900.0\n'
        'marginalia_synthetic_stale_after_seconds{model="fixture"} 3730\n'
        'marginalia_synthetic_last_result{model="fixture",result="PASS"} 1\n'
    )
    assert monitor.main(args) == 0
    assert output.read_text() == (
        "# TYPE marginalia_synthetic_export_timestamp_seconds gauge\n"
        "marginalia_synthetic_export_timestamp_seconds 2000.250\n"
        "# TYPE marginalia_synthetic_input_ok gauge\n"
        "marginalia_synthetic_input_ok 1\n" + samples
    )
    records.write_text("invalid complete record\n")
    assert monitor.main(args) == 1
    assert output.read_text() == (
        "marginalia_synthetic_export_timestamp_seconds 2000.250\n"
        "marginalia_synthetic_input_ok 0\n" + samples
    )
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert not (tmp_path / "data").exists()
    assert not list(tmp_path.rglob(".marginalia-synthetic-*"))


@pytest.mark.parametrize(
    "removed",
    ["direct_precheck", "staging_recheck", "publication_recheck", "cli_precheck", "cli_handoff"],
)
def test_inventory_refuses_missing_monitor_boundaries(tmp_path, removed):
    source = tmp_path / "tools/monitoring/synthetic_status.py"
    source.parent.mkdir(parents=True)
    (tmp_path / "src/gov_webui").mkdir(parents=True)
    tree = ast.parse(SCRIPT.read_text())
    owner = "main" if removed.startswith("cli") else "atomic_write"
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == owner)
    if removed == "cli_handoff":
        for node in ast.walk(function):
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "atomic_write":
                node.func = ast.Name(id="unguarded_write", ctx=ast.Load())
    else:
        calls = [
            n
            for n in ast.walk(function)
            if isinstance(n, ast.Expr)
            and isinstance(n.value, ast.Call)
            and ast.unparse(n.value.func) == "reject_captured_paths"
        ]
        if calls:
            calls.sort(key=lambda n: n.lineno)
            chosen = (
                calls[-1]
                if removed == "publication_recheck"
                else calls[1]
                if removed == "staging_recheck" and len(calls) > 1
                else calls[0]
            )
            chosen.value = ast.Constant(None)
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
        cwd=REPO,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert (
        f"UNLOCKED tools/monitoring/synthetic_status.py:{owner} (external output)" in result.stdout
    )
