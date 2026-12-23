"""Intake has no execution authority; report status is a bounded read projection."""

from writer_fixtures import generation_writer_lock

import json

import pytest

from gov_webui.incident_store import IncidentStore
from gov_webui.remediation_intake import RemediationIntake, public_state, report_status
from test_incidents import _failed_request, product_client as _product_client

product_client = _product_client


def enrolled(tmp_path):
    store = IncidentStore(
        tmp_path / "context",
        "project-one",
        writer_lock=generation_writer_lock(tmp_path / "context"),
    )
    report = store.submit(
        "report-one",
        {"session_id": "session-one", "occurrence_id": "request-one"},
        "private testimony",
        {"build_sha": "old-source"},
    )
    status = store.root / "status"
    status.mkdir(mode=0o700)
    config = tmp_path / "intake.json"
    config.write_text(
        json.dumps(
            {
                "schema": "marginalia.remediation-intake/v1",
                "reports": [
                    {
                        "project_id": "project-one",
                        "path": str(store.root / "reports"),
                        "status_path": str(status),
                    }
                ],
                "poll_seconds": 5,
                "max_reports_per_scan": 32,
            }
        )
    )
    config.chmod(0o600)
    return store, report, config


def test_idempotent_intake_preserves_original_and_needs_no_policy(tmp_path):
    store, report, config = enrolled(tmp_path)
    raw = store._path(report["incident_id"]).read_bytes()
    original_tree = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
    assert RemediationIntake(config).cycle(inspect_only=True)["reports"][0]["status"] == "reported"
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == original_tree
    first = RemediationIntake(config).cycle()
    target = store.root / "status" / (report["incident_id"] + ".json")
    stat_before = target.stat()
    assert RemediationIntake(config).cycle() == first
    assert target.stat().st_mtime_ns == stat_before.st_mtime_ns
    assert store._path(report["incident_id"]).read_bytes() == raw
    result = report_status(store.root, "project-one", "session-one", "request-one")
    assert result["status"] == "needs_review"
    assert "private" not in json.dumps(result)
    assert set(result) == {"incident_id", "status", "message", "updated_at"}
    assert not list(tmp_path.rglob("*.sqlite"))


def test_intake_cli_never_constructs_execution(monkeypatch, tmp_path, capsys):
    from gov_webui import remediation_worker as worker

    _, _, config = enrolled(tmp_path)

    def forbidden(*args, **kwargs):
        pytest.fail("execution boundary entered by intake")

    for name in (
        "RemediationWorker",
        "RemediationPolicy",
        "RemediationActionDriver",
        "RemediationStore",
        "RemediationWorkflow",
    ):
        monkeypatch.setattr(worker, name, forbidden)
    monkeypatch.setattr("sys.argv", ["worker", "intake-once", "--config", str(config)])
    assert worker.main() == 0
    assert json.loads(capsys.readouterr().out)["automatic_repair_enabled"] is False


@pytest.mark.parametrize(
    "field", ["policy_path", "transport", "automatic_repair_enabled", "executor"]
)
def test_intake_configuration_cannot_enable_execution(tmp_path, field):
    _, _, config = enrolled(tmp_path)
    value = json.loads(config.read_text())
    value[field] = True
    config.write_text(json.dumps(value))
    with pytest.raises(ValueError):
        RemediationIntake(config)


def test_substituted_report_or_output_refuses_without_touching_original(tmp_path):
    store, report, config = enrolled(tmp_path)
    intake = RemediationIntake(config)
    path = store._path(report["incident_id"])
    original = path.read_bytes()
    moved = tmp_path / "original.json"
    path.rename(moved)
    path.symlink_to(moved)
    assert intake.cycle()["errors"]
    assert moved.read_bytes() == original
    path.unlink()
    moved.rename(path)
    status = store.root / "status"
    status.rmdir()
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    status.symlink_to(replacement, target_is_directory=True)
    with pytest.raises(ValueError):
        intake.cycle()
    assert list(replacement.iterdir()) == []


def test_missing_stale_or_forged_projection_never_says_fixed(tmp_path):
    store, report, config = enrolled(tmp_path)
    lookup = lambda: report_status(store.root, "project-one", "session-one", "request-one")
    assert lookup()["status"] == "reported"
    RemediationIntake(config).cycle()
    path = store.root / "status" / (report["incident_id"] + ".json")
    original = json.loads(path.read_text())
    for change in (
        {"status": "fixed"},
        {"report_sha256": "0" * 64},
        {"updated_at": "invalid"},
        {"project_id": "other"},
    ):
        path.write_text(json.dumps({**original, **change}))
        result = lookup()
        assert result["status"] == "reported"
        assert "unavailable" in result["message"]
    path.write_text("[]")
    assert lookup()["status"] == "reported"


@pytest.mark.parametrize(
    "terminal,action,label",
    [
        (None, None, "reported"),
        ("ACTIVE", "reproduce", "investigating"),
        ("ACTIVE", "agent", "repairing"),
        ("ACTIVE", "qualify", "repairing"),
        ("ACTIVE", "build", "repairing"),
        ("ACTIVE", "deploy", "repairing"),
        ("ACTIVE", "verify", "verifying"),
        ("ACTIVE", "rollback", "needs_review"),
        ("REPAIRED_AND_VERIFIED", None, "fixed"),
        ("NOT_REPRODUCED", None, "couldnt_reproduce"),
        ("DEPLOYMENT_FAILED_ROLLED_BACK", None, "needs_review"),
        ("EXTERNAL_FAILURE", None, "needs_review"),
        ("EXPECTED_BEHAVIOR", None, "needs_review"),
        ("INDETERMINATE", None, "needs_review"),
        ("RECONCILIATION_REQUIRED", "verify", "needs_review"),
    ],
)
def test_public_state_requires_actual_outcomes(terminal, action, label):
    assert public_state(terminal, action) == label


def test_report_status_http_is_read_only_and_project_scoped(product_client, monkeypatch):
    client, adapter = product_client
    session, request, _ = _failed_request(client, adapter, monkeypatch)
    params = {
        "project_id": "default",
        "session_id": session["id"],
        "occurrence_id": request["request_id"],
    }
    store = adapter._get_incident_store("default")
    assert client.get("/v1/incidents/status", params=params).json()["incident_id"] is None
    assert not store.root.exists() or not (store.root / "status").exists()
    captured = client.post(
        "/v1/incidents", json={**params, "client_report_id": "capture", "testimony": "PRIVATE NOTE"}
    ).json()
    original = store._path(captured["incident_id"]).read_bytes()
    response = client.get("/v1/incidents/status", params=params)
    assert response.status_code == 200
    assert response.json()["status"] == "reported"
    assert "PRIVATE" not in response.text and "source" not in response.json()
    assert store._path(captured["incident_id"]).read_bytes() == original
    other = client.post("/v1/projects", json={"name": "Other report owner"}).json()["id"]
    assert (
        client.get("/v1/incidents/status", params={**params, "project_id": other}).status_code
        == 404
    )


def test_fifo_report_refuses_without_blocking(tmp_path):
    import os

    store, report, config = enrolled(tmp_path)
    path = store._path(report["incident_id"])
    path.unlink()
    os.mkfifo(path)
    assert RemediationIntake(config).cycle()["errors"][0]["reason"] == "intake_requires_review"


def test_status_never_enrolls_legacy_sessions_or_creates_context(product_client, monkeypatch):
    client, adapter = product_client
    session, request, _ = _failed_request(client, adapter, monkeypatch)

    def forbidden(*args, **kwargs):
        pytest.fail("status attempted state construction")

    for name in (
        "_get_library_store",
        "_get_context_manager",
        "_conversation_location",
        "_get_incident_store",
    ):
        monkeypatch.setattr(adapter, name, forbidden)
    params = {
        "project_id": "default",
        "session_id": session["id"],
        "occurrence_id": request["request_id"],
    }
    assert client.get("/v1/incidents/status", params=params).status_code == 200
    assert (
        client.get(
            "/v1/incidents/status", params={**params, "session_id": "legacy-unenrolled"}
        ).status_code
        == 404
    )


def test_standalone_intake_entry_has_no_execution_imports(tmp_path):
    import subprocess, sys, os

    _, _, config = enrolled(tmp_path)
    code = """import sys
from gov_webui import remediation_intake
sys.argv=['intake','once','--config',sys.argv[1]]
remediation_intake.main()
assert not any(n in sys.modules for n in ('gov_webui.remediation_worker','gov_webui.remediation_driver','gov_webui.remediation_policy','gov_webui.remediation_governed'))
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(config)],
        capture_output=True,
        timeout=5,
        env=dict(os.environ),
    )
    assert result.returncode == 0, result.stderr.decode()
