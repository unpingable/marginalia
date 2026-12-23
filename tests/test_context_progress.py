"""Durable progress is observation, not permission to run maintenance."""

from writer_fixtures import generation_writer_lock

from pathlib import Path
from unittest.mock import Mock

from test_marginalia_product import product_client
from test_context_maintenance import make_session
from gov_webui.context_jobs import MaintenanceQueue
from gov_webui.context_progress import context_progress
from gov_webui.context_summary import (
    ContextSummaryStore,
    SummaryWork,
    SummaryWorkChunk,
    SummarySections,
    ContextSummary,
    SummaryGenerator,
    source_for,
    utc_now,
)


def snapshot(root: Path):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_projection_is_read_only_and_reports_saved_checkpoints(tmp_path):
    session = make_session()
    store = ContextSummaryStore(tmp_path, writer_lock=generation_writer_lock(tmp_path))
    before = snapshot(tmp_path)
    assert context_progress(store, session, None)["status"] == "disabled"
    assert snapshot(tmp_path) == before
    store.set_enabled(True)
    queue = MaintenanceQueue(store, session.id)
    job = queue.enqueue(source_for(session, session.messages), None, 2)
    store.save_work(
        SummaryWork(
            source=job.source,
            generator_model="fixture",
            updated_at=utc_now(),
            chunks=[
                SummaryWorkChunk(
                    source_sha256="a" * 64,
                    message_ids=[session.messages[0].id],
                    sections=SummarySections(),
                )
            ],
        )
    )
    before = snapshot(tmp_path)
    status = context_progress(
        ContextSummaryStore(tmp_path, writer_lock=generation_writer_lock(tmp_path)), session, None
    )
    assert status["status"] == "queued"
    assert status["sections_completed"] == 1
    assert snapshot(tmp_path) == before
    queue.finish(job, success=False)
    assert context_progress(store, session, None)["status"] == "failed"
    queue.enqueue(job.source, ("other", "provider", "model", "o200k_base", 1.0, None), 3)
    assert context_progress(store, session, None)["status"] == "failed"
    session.messages[0].content = "changed source"
    assert context_progress(store, session, None)["status"] == "stale"


def test_saved_context_does_not_claim_arbitrary_prompt_readiness(tmp_path):
    session = make_session()
    store = ContextSummaryStore(tmp_path, writer_lock=generation_writer_lock(tmp_path))
    store.set_enabled(True)
    store.save(
        ContextSummary(
            source=source_for(session, session.messages[:1]),
            generator=SummaryGenerator(configured_model="fixture"),
            created_at=utc_now(),
            sections=SummarySections(),
        )
    )
    result = context_progress(store, session, None)
    assert result["status"] == "prepared"
    assert result["covered_messages"] == 1
    assert "ready" not in result


def test_status_endpoint_binds_project_and_cannot_schedule_or_enroll(product_client, monkeypatch):  # noqa: F811
    client, adapter = product_client
    session = client.post("/sessions/", json={"model": "fixture"}).json()
    project = session["project_id"]
    store = adapter._get_context_summary_store(project)
    store.set_enabled(True)
    forbidden = Mock(side_effect=AssertionError("status must not schedule inference"))
    monkeypatch.setattr(adapter, "_schedule_context_maintenance", forbidden)
    monkeypatch.setattr(adapter, "_generate_context_summary", forbidden)
    roots = [Path(adapter.MARGINALIA_DATA_ROOT), Path(adapter.MARGINALIA_CONTEXTS_DIR)]
    before = [snapshot(root) for root in roots]
    path = f"/sessions/{session['id']}/context-preparation"
    response = client.get(path, params={"project_id": project})
    assert response.status_code == 200
    assert response.json()["status"] == "idle"
    assert response.json()["session_id"] == session["id"]
    assert client.get(path, params={"project_id": "wrong"}).status_code == 404
    assert (
        client.get(
            "/sessions/missing/context-preparation", params={"project_id": project}
        ).status_code
        == 404
    )
    assert [snapshot(root) for root in roots] == before
    forbidden.assert_not_called()
    store.policy_path.write_text("{bad")
    assert client.get(path, params={"project_id": project}).json()["status"] == "unavailable"


def test_cold_status_read_does_not_enroll_legacy_or_finalize_library(product_client):  # noqa: F811
    client, adapter = product_client
    existing = client.post("/sessions/", json={"model": "fixture"}).json()
    adapter._get_default_session_store().create(
        context_id=adapter.GOVERNOR_CONTEXT_ID, model="fixture", title="Unenrolled synthetic legacy"
    )
    adapter._library_store = None
    roots = [Path(adapter.MARGINALIA_DATA_ROOT), Path(adapter.MARGINALIA_CONTEXTS_DIR)]
    before = [snapshot(root) for root in roots]
    response = client.get(
        f"/sessions/{existing['id']}/context-preparation",
        params={"project_id": existing["project_id"]},
    )
    assert response.status_code == 200
    assert [snapshot(root) for root in roots] == before
    assert adapter._library_store is None


def test_later_sufficient_recovery_supersedes_historical_failed_job(tmp_path, monkeypatch):
    monkeypatch.setattr("gov_webui.context_jobs.utc_now", lambda: "2026-10-20T18:17:20+00:00")
    session = make_session()
    store = ContextSummaryStore(tmp_path, writer_lock=generation_writer_lock(tmp_path))
    store.set_enabled(True)
    queue = MaintenanceQueue(store, session.id)
    job = queue.enqueue(source_for(session, session.messages), None, 2)
    queue.finish(job, success=False)
    for covered, created, expected in [
        (3, "2026-10-20T18:17:19+00:00", "failed"),
        (1, "2026-10-20T23:12:15+00:00", "failed"),
        (3, "2026-10-20T23:12:15+00:00", "prepared"),
        (3, "invalid", "failed"),
    ]:
        store.save(
            ContextSummary(
                source=source_for(session, session.messages[:covered]),
                generator=SummaryGenerator(configured_model="fixture"),
                created_at=created,
                sections=SummarySections(),
            )
        )
        before = snapshot(tmp_path)
        result = context_progress(store, session, None)
        assert result["status"] == expected
        assert snapshot(tmp_path) == before
    # Existing pending work is still presented as queued, even when an older
    # summary is saved. Status never changes the queue's historical records.
    queue.enqueue(job.source, None, 2)
    assert context_progress(store, session, None)["status"] == "queued"
