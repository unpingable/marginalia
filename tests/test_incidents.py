# SPDX-License-Identifier: Apache-2.0
"""Frozen failure evidence, bounded disclosure, and HTTP report identity checks."""

from __future__ import annotations

from writer_fixtures import generation_writer_lock

import json
from pathlib import Path

import pytest
from gov_webui.incident_store import IncidentConflict, IncidentStore
from test_marginalia_product import product_client as _product_client

product_client = _product_client


def _source():
    return {"occurrence_id": "request-one", "session_id": "session-one", "expected_revision": 2}


def test_report_is_immutable_and_retry_does_not_capture_new_state(tmp_path: Path):
    store = IncidentStore(tmp_path, "project-one", writer_lock=generation_writer_lock(tmp_path))
    source = _source()
    first = store.submit("report-one", source, "I could not continue", {"build_sha": "capture-one"})
    path = store._path(first["incident_id"])
    before = path.read_bytes()
    source["expected_revision"] = 99
    repeated = store.submit(
        "report-one", source, "I could not continue", {"build_sha": "capture-two"}
    )
    assert repeated == first
    assert path.read_bytes() == before
    assert path.stat().st_mode & 0o777 == 0o600
    assert (
        IncidentStore(tmp_path, "project-one", writer_lock=generation_writer_lock(tmp_path)).get(
            first["incident_id"]
        )
        == first
    )
    with pytest.raises(IncidentConflict):
        store.submit("report-one", source, "Different observation", {})
    with pytest.raises(IncidentConflict):
        store.submit(
            "report-one", {**source, "occurrence_id": "request-two"}, "I could not continue", {}
        )


def test_report_is_bounded_and_pathnames_and_hashes_fail_closed(tmp_path: Path):
    store = IncidentStore(tmp_path, "project-one", writer_lock=generation_writer_lock(tmp_path))
    with pytest.raises(ValueError):
        store.submit("../../replacement", _source(), "", {})
    with pytest.raises(ValueError):
        store.submit("report-one", _source(), "x" * 4001, {})
    with pytest.raises(ValueError):
        store.submit("report-two", {**_source(), "oversized": "x" * 64_000}, "", {})
    report = store.submit("report-three", _source(), "", {})
    path = store._path(report["incident_id"])
    changed = json.loads(path.read_text())
    changed["source"]["expected_revision"] = 99
    path.write_text(json.dumps(changed))
    with pytest.raises(ValueError, match="hash"):
        store.get(report["incident_id"])


def _failed_request(client, adapter, monkeypatch):
    monkeypatch.setattr(adapter, "MARGINALIA_DURABLE_GENERATION_AVAILABLE", True)
    client.put("/v1/generation/settings", json={"enabled": True, "expected_version": 0})
    session = client.post(
        "/sessions/",
        json={"title": "Report witness", "model": "fiction-model", "project_id": "default"},
    ).json()
    request = client.post(
        "/v1/chat/completions",
        json={
            "model": "fiction-model",
            "project_id": "default",
            "session_id": session["id"],
            "client_request_id": "diagnostic-witness",
            "messages": [{"role": "user", "content": "PRIVATE NARRATIVE MUST NOT BE COPIED"}],
        },
    ).json()
    store = adapter._get_generation_store("default")
    dispatch = store.list_dispatches(request["request_id"])[0]
    store.mark_executing(dispatch.id, "provider-dispatch-witness")
    store.mark_failed(dispatch.id, "private provider response must not be copied")
    return session, request, store


def test_http_report_binds_failure_and_excludes_story_and_unbounded_logs(
    product_client, monkeypatch
):
    client, adapter = product_client
    session, request, store = _failed_request(client, adapter, monkeypatch)
    prior_events = store.events(request["request_id"])
    diagnostic = {
        "schema_version": 1,
        "http_status": 200,
        "upstream_error_code": 429,
        "configured_provider_id": "openrouter",
        "configured_model_id": "z-ai/glm-5.3",
        "observed_at": "2026-10-03T22:00:00Z",
        "provider_error_id": "error-42",
        "provider_request_ids": {"x-request-id": "request-42", "authorization": "SECRET"},
        "raw_body": "PRIVATE BODY",
        "message": "PRIVATE PROVIDER TEXT",
    }
    monkeypatch.setattr(
        store,
        "events",
        lambda _: [
            *prior_events,
            {
                "sequence": 999,
                "dispatch_id": "dispatch",
                "candidate_id": None,
                "event_type": "dispatch_failed",
                "detail": {"provider_diagnostics": diagnostic},
                "created_at": "2026-10-03T22:00:00Z",
            },
        ],
    )
    submission = {
        "project_id": "default",
        "session_id": session["id"],
        "occurrence_id": request["request_id"],
        "client_report_id": "report-http",
        "testimony": "It stopped writing",
    }
    response = client.post("/v1/incidents", json=submission)
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["status"] == "saved_for_diagnosis"
    assert report["source"]["expected_revision"] == 0
    assert report["source"]["generation_deployment"] is None
    saved = report["source"]["provider_diagnostics"]
    assert saved["http_status"] == 200 and saved["upstream_error_code"] == 429
    assert saved["provider_request_ids"] == {"x-request-id": "request-42"}
    assert saved["provider_error_id"] == "error-42"
    assert "PRIVATE" not in response.text and "SECRET" not in response.text
    assert not report["authority"]["mutation_authorized"]
    assert not report["authority"]["external_disclosure"]
    assert (
        client.get(
            f"/v1/incidents/{report['incident_id']}", params={"project_id": "default"}
        ).json()
        == report
    )
    assert client.post("/v1/incidents", json=submission).json() == report
    assert (
        client.post("/v1/incidents", json={**submission, "testimony": "changed"}).status_code == 409
    )
    assert adapter._get_session_store("default").get(session["id"]).messages == []
    assert store.get_request(request["request_id"]).status.value == "failed"


def test_http_report_refuses_wrong_session_unknown_occurrence_and_pending_work(
    product_client, monkeypatch
):
    client, adapter = product_client
    session, request, _ = _failed_request(client, adapter, monkeypatch)
    other = client.post(
        "/sessions/", json={"title": "Other", "model": "fiction-model", "project_id": "default"}
    ).json()
    submission = {
        "project_id": "default",
        "session_id": other["id"],
        "occurrence_id": request["request_id"],
        "client_report_id": "report-scope",
    }
    assert client.post("/v1/incidents", json=submission).status_code == 404
    assert (
        client.post(
            "/v1/incidents",
            json={**submission, "session_id": session["id"], "occurrence_id": "missing"},
        ).status_code
        == 404
    )
    pending = client.post(
        "/v1/chat/completions",
        json={
            "model": "fiction-model",
            "project_id": "default",
            "session_id": other["id"],
            "client_request_id": "pending-report-witness",
            "messages": [{"role": "user", "content": "write"}],
        },
    ).json()
    assert (
        client.post(
            "/v1/incidents", json={**submission, "occurrence_id": pending["request_id"]}
        ).status_code
        == 409
    )


def test_predispatch_refusal_has_durable_reportable_identity(product_client, monkeypatch):
    client, adapter = product_client
    monkeypatch.setattr(adapter, "MARGINALIA_AG_NG_ONLY", True)
    monkeypatch.setattr(adapter, "MARGINALIA_DURABLE_GENERATION_AVAILABLE", False)
    session = client.post(
        "/sessions/", json={"title": "Refusal", "model": "fiction-model", "project_id": "default"}
    ).json()
    failure = client.post(
        "/v1/chat/completions",
        json={
            "model": "fiction-model",
            "project_id": "default",
            "session_id": session["id"],
            "client_request_id": "refused-one",
            "messages": [{"role": "user", "content": "private prompt"}],
        },
    )
    assert failure.status_code == 503
    body = failure.json()
    report = client.post(
        "/v1/incidents",
        json={
            "project_id": "default",
            "session_id": session["id"],
            "occurrence_id": body["report_occurrence_id"],
            "client_report_id": "predispatch-report",
        },
    )
    assert report.status_code == 200, report.text
    source = report.json()["source"]
    assert source["kind"] == "operational_refusal"
    assert source["http_status"] == 503 and source["provider_http_status"] is None
    assert "private prompt" not in report.text


def test_reporting_auth_uses_existing_product_permission_boundary(product_client, monkeypatch):
    client, adapter = product_client
    monkeypatch.setattr(adapter, "GOVERNOR_AUTH_TOKEN", "qualification-token")
    response = client.post(
        "/v1/incidents",
        json={
            "project_id": "default",
            "session_id": "unknown",
            "occurrence_id": "missing",
            "client_report_id": "one",
        },
    )
    assert response.status_code == 401


def test_backup_roundtrip_keeps_exact_incident_and_operational_occurrence(tmp_path: Path):
    from test_backup_store import _populated_manager
    from gov_webui.state_layout import contexts_root

    manager, session_id = _populated_manager(tmp_path)
    project = manager._library().default_project()
    context = contexts_root(manager.data_root) / project.context_id
    store = IncidentStore(context, project.id, writer_lock=generation_writer_lock(context))
    source = {**_source(), "session_id": session_id, "provider_http_status": 429}
    store.record_occurrence("gen-one", source)
    report = store.submit("backup-report", source, "Visible refusal", {"build_sha": "capture"})
    before = store._path(report["incident_id"]).read_bytes()
    archive = Path(manager.create("default")["path"])
    assert manager.restore_test(archive)["restore_tested"] is True
    restored_root = tmp_path / "isolated-report-restore"
    manager.restore(archive, target_data_root=restored_root)
    restored = IncidentStore(
        contexts_root(restored_root) / project.context_id,
        project.id,
        writer_lock=generation_writer_lock(contexts_root(restored_root) / project.context_id),
    )
    assert restored.get(report["incident_id"]) == report
    assert restored._path(report["incident_id"]).read_bytes() == before
    assert restored.occurrence("gen-one") == source


def test_http_report_retry_after_unknown_reconciles_uses_frozen_report(product_client, monkeypatch):
    from dataclasses import replace
    from gov_webui.generation_store import LogicalStatus

    client, adapter = product_client
    session, request, store = _failed_request(client, adapter, monkeypatch)
    logical = store.get_request(request["request_id"])
    monkeypatch.setattr(
        store, "get_request", lambda _: replace(logical, status=LogicalStatus.UNKNOWN)
    )
    submission = {
        "project_id": "default",
        "session_id": session["id"],
        "occurrence_id": request["request_id"],
        "client_report_id": "unknown-retry",
    }
    first = client.post("/v1/incidents", json=submission)
    assert first.status_code == 200
    monkeypatch.setattr(
        store, "get_request", lambda _: replace(logical, status=LogicalStatus.ACCEPTED)
    )
    assert client.post("/v1/incidents", json=submission).json() == first.json()
    later = client.post(
        "/v1/incidents", json={**submission, "client_report_id": "different-after-success"}
    )
    assert later.status_code == 200
    assert later.json()["source"]["status"] == "accepted"
    assert later.json()["source"]["reported_operational_event"]["status"] == "failed"
    monkeypatch.setattr(store, "events", lambda _: [])
    assert (
        client.post(
            "/v1/incidents", json={**submission, "client_report_id": "clean-success"}
        ).status_code
        == 409
    )


def test_http_incident_isolation_uses_project_owner(product_client, monkeypatch):
    client, adapter = product_client
    session, request, _ = _failed_request(client, adapter, monkeypatch)
    submission = {
        "project_id": "default",
        "session_id": session["id"],
        "occurrence_id": request["request_id"],
        "client_report_id": "owner-report",
    }
    report = client.post("/v1/incidents", json=submission).json()
    other = client.post("/v1/projects", json={"name": "Other owner project"}).json()
    other_id = other["id"]
    assert (
        client.post("/v1/incidents", json={**submission, "project_id": other_id}).status_code == 404
    )
    assert (
        client.get(
            f"/v1/incidents/{report['incident_id']}", params={"project_id": other_id}
        ).status_code
        == 404
    )


@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        ("https://openrouter.ai/api/v1", "https://openrouter.ai/api/v1"),
        (
            "https://synthetic-user:SYNTHETIC-SECRET@provider.invalid:8443/api/v1"
            "?api_key=SYNTHETIC-QUERY-SECRET#SYNTHETIC-FRAGMENT",
            "https://provider.invalid:8443/api/v1",
        ),
        ("http://user:secret@[::1]:11434/v1?token=secret", "http://[::1]:11434/v1"),
        ("https://provider.invalid:invalid/v1", None),
        ("https://[invalid/v1", None),
        ("file:///tmp/synthetic-private-file", None),
        ("relative/synthetic-private-path", None),
        ("", None),
    ],
)
def test_incident_endpoint_projection_keeps_route_without_url_credentials(endpoint, expected):
    import gov_webui.adapter as adapter

    projected = adapter._incident_provider_diagnostics(
        {
            "endpoint_base_url": endpoint,
            "http_status": 502,
            "provider_error_id": "synthetic-error-42",
            "provider_request_ids": {"x-request-id": "synthetic-request-42"},
        }
    )
    assert projected.get("endpoint_base_url") == expected
    assert projected["http_status"] == 502
    assert projected["provider_error_id"] == "synthetic-error-42"
    assert projected["provider_request_ids"] == {"x-request-id": "synthetic-request-42"}


def test_endpoint_projection_does_not_rewrite_an_existing_immutable_report(
    product_client, monkeypatch
):
    client, adapter = product_client
    session, request, _ = _failed_request(client, adapter, monkeypatch)
    source = adapter._incident_source("default", session["id"], request["request_id"])
    # Historical synthetic evidence intentionally models a report created
    # before projection normalization. A retry must return its frozen bytes.
    source["provider_diagnostics"] = {
        "endpoint_base_url": "https://user:SYNTHETIC-OLD-SECRET@provider.invalid/v1"
    }
    store = adapter._get_incident_store("default")
    prior = store.submit("old-projection-report", source, "", {})
    before = store._path(prior["incident_id"]).read_bytes()
    retry = client.post(
        "/v1/incidents",
        json={
            "project_id": "default",
            "session_id": session["id"],
            "occurrence_id": request["request_id"],
            "client_report_id": "old-projection-report",
        },
    )
    assert retry.status_code == 200
    assert retry.json() == prior
    assert store._path(prior["incident_id"]).read_bytes() == before
