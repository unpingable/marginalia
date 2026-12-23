# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import multiprocessing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from gov_webui.durable_io import write_json_atomic
from gov_webui.writer_lock import WriterLock


T0 = datetime(2026, 11, 4, 12, 0, tzinfo=timezone.utc)


def _observer():
    from gov_webui.worker_liveness import WorkerLiveness

    return WorkerLiveness(poll_seconds=2)


def _document(sequence: int, *, instance_id: str = "worker-a", heartbeat_at=None):
    return {
        "schema": "marginalia.generation-worker-heartbeat/v1",
        "instance_id": instance_id,
        "started_at": T0.isoformat(),
        "heartbeat_at": (heartbeat_at or T0 + timedelta(seconds=sequence)).isoformat(),
        "sequence": sequence,
    }


def _recent_document(sequence: int):
    return _document(
        sequence,
        heartbeat_at=datetime.now(timezone.utc) + timedelta(seconds=sequence),
    )


def test_missing_malformed_future_and_stale_worker_are_not_ready():
    observer = _observer()
    assert observer.observe(None, now=T0, monotonic_seconds=0).ready is False
    assert observer.observe({}, now=T0, monotonic_seconds=0).ready is False
    assert (
        observer.observe(
            _document(1, heartbeat_at=T0 + timedelta(seconds=6)),
            now=T0,
            monotonic_seconds=0,
        ).ready
        is False
    )
    assert (
        observer.observe(_document(1), now=T0 + timedelta(seconds=1), monotonic_seconds=1).ready
        is False
    )
    assert (
        observer.observe(_document(2), now=T0 + timedelta(seconds=2), monotonic_seconds=2).ready
        is True
    )
    assert (
        observer.observe(_document(2), now=T0 + timedelta(seconds=17), monotonic_seconds=17).ready
        is True
    )
    assert (
        observer.observe(_document(2), now=T0 + timedelta(seconds=18), monotonic_seconds=18).ready
        is False
    )


def test_progress_stall_reset_replacement_and_backward_time():
    observer = _observer()
    assert (
        observer.observe(_document(1), now=T0 + timedelta(seconds=1), monotonic_seconds=1).ready
        is False
    )
    assert (
        observer.observe(_document(2), now=T0 + timedelta(seconds=2), monotonic_seconds=2).ready
        is True
    )
    assert (
        observer.observe(_document(2), now=T0 + timedelta(seconds=3), monotonic_seconds=3).ready
        is True
    )
    assert (
        observer.observe(
            _document(2, heartbeat_at=T0 + timedelta(seconds=3)),
            now=T0 + timedelta(seconds=3),
            monotonic_seconds=3,
        ).ready
        is False
    )
    assert (
        observer.observe(_document(3), now=T0 + timedelta(seconds=4), monotonic_seconds=4).ready
        is True
    )
    assert (
        observer.observe(_document(2), now=T0 + timedelta(seconds=5), monotonic_seconds=5).ready
        is False
    )
    assert (
        observer.observe(_document(3), now=T0 + timedelta(seconds=6), monotonic_seconds=6).ready
        is True
    )
    assert (
        observer.observe(
            _document(1, instance_id="worker-b", heartbeat_at=T0 + timedelta(seconds=7)),
            now=T0 + timedelta(seconds=7),
            monotonic_seconds=7,
        ).ready
        is False
    )
    assert (
        observer.observe(
            _document(2, instance_id="worker-b", heartbeat_at=T0 + timedelta(seconds=8)),
            now=T0 + timedelta(seconds=8),
            monotonic_seconds=8,
        ).ready
        is True
    )
    assert (
        observer.observe(
            _document(3, instance_id="worker-b", heartbeat_at=T0 + timedelta(seconds=9)),
            now=T0 + timedelta(seconds=2),
            monotonic_seconds=9,
        ).ready
        is False
    )


def test_monotonic_stall_expires_with_an_allowed_future_heartbeat():
    observer = _observer()
    future = T0 + timedelta(seconds=5)
    assert (
        observer.observe(_document(1, heartbeat_at=future), now=T0, monotonic_seconds=0).ready
        is False
    )
    assert (
        observer.observe(_document(2, heartbeat_at=future), now=T0, monotonic_seconds=1).ready
        is True
    )
    observation = observer.observe(_document(2, heartbeat_at=future), now=T0, monotonic_seconds=18)
    assert observation.ready is False
    assert observation.reason == "stalled"


def test_small_backward_clock_adjustment_cannot_extend_progress():
    observer = _observer()
    future = T0 + timedelta(seconds=5)
    assert (
        observer.observe(_document(1, heartbeat_at=future), now=T0, monotonic_seconds=0).ready
        is False
    )
    assert (
        observer.observe(_document(2, heartbeat_at=future), now=T0, monotonic_seconds=1).ready
        is True
    )
    observation = observer.observe(
        _document(2, heartbeat_at=future),
        now=T0 - timedelta(seconds=2),
        monotonic_seconds=18,
    )
    assert observation.ready is False


def _owner_process(root: Path, hold, release, outcomes):
    from gov_webui.worker_liveness import WorkerOwnership

    with WorkerOwnership(root) as acquired:
        outcomes.put("acquired" if acquired else "inactive")
        if acquired:
            release.wait(timeout=10)


def test_real_process_ownership_and_successor_progress(tmp_path):
    context = multiprocessing.get_context("fork")
    hold = context.Event()
    release = context.Event()
    outcomes = context.Queue()
    first = context.Process(target=_owner_process, args=(tmp_path, hold, release, outcomes))
    first.start()
    assert outcomes.get(timeout=5) == "acquired"
    second = context.Process(target=_owner_process, args=(tmp_path, hold, release, outcomes))
    second.start()
    second.join(timeout=5)
    assert not second.is_alive()
    assert outcomes.get(timeout=5) == "inactive"
    release.set()
    first.join(timeout=5)
    assert not first.is_alive()

    from gov_webui.worker_liveness import WorkerHeartbeat, WorkerLiveness, WorkerOwnership

    with WorkerOwnership(tmp_path) as acquired:
        assert acquired is True
        heartbeat = WorkerHeartbeat(tmp_path, instance_id="successor")
        heartbeat.publish(1)
        document = json.loads(heartbeat.path.read_text(encoding="utf-8"))
        observer = WorkerLiveness(poll_seconds=2)
        now = datetime.now(timezone.utc)
        assert observer.observe(document, now=now, monotonic_seconds=0).ready is False
        heartbeat.publish(2)
        progressed = json.loads(heartbeat.path.read_text(encoding="utf-8"))
        assert observer.observe(progressed, now=now, monotonic_seconds=1).ready is True


def test_run_once_does_not_claim_scheduler_ownership(tmp_path):
    from gov_webui.generation_worker import WorkerConfig, run_once
    from gov_webui.worker_liveness import WorkerHeartbeat, WorkerOwnership

    config = WorkerConfig(
        contexts_root=tmp_path,
        ag_loopctl=tmp_path / "ag",
        docket=tmp_path / "docket",
        observation_resolver=tmp_path / "observation",
        standing_resolver=tmp_path / "standing",
        docket_standing_resolver=tmp_path / "docket-standing",
        executor=tmp_path / "executor",
        issuer_key=tmp_path / "issuer",
        evidence_keyring=tmp_path / "keys",
    )
    with WorkerOwnership(tmp_path):
        assert run_once(config) == []
        assert not WorkerHeartbeat(tmp_path).path.exists()


async def _ready(adapter):
    import json as json_module

    response = await adapter.health_ready()
    return response.status_code, json_module.loads(response.body)


def test_readiness_requires_progress_and_recovers(tmp_path, monkeypatch):
    import gov_webui.adapter as adapter
    from unittest.mock import AsyncMock

    monkeypatch.setattr(adapter, "health", AsyncMock(return_value={"status": "healthy"}))
    monkeypatch.setattr(
        adapter,
        "migration_preflight",
        lambda **_kwargs: {"ready": True, "errors": []},
    )
    monkeypatch.setattr(
        adapter,
        "_context_preparation_health",
        lambda: {"ready": True},
    )
    monkeypatch.setattr(adapter, "MARGINALIA_DURABLE_GENERATION_AVAILABLE", True)
    monkeypatch.setattr(
        adapter, "MARGINALIA_GENERATION_HEARTBEAT_FILE", tmp_path / "heartbeat.json"
    )
    monkeypatch.setattr(adapter, "MARGINALIA_GENERATION_POLL_SECONDS", 2)

    async def exercise():
        assert (await _ready(adapter))[0] == 503
        write_json_atomic(tmp_path / "heartbeat.json", _recent_document(1))
        assert (await _ready(adapter))[0] == 503
        write_json_atomic(tmp_path / "heartbeat.json", _recent_document(2))
        status, payload = await _ready(adapter)
        assert status == 200
        assert payload["generation_worker"]["ready"] is True
        write_json_atomic(
            tmp_path / "heartbeat.json",
            _document(2, heartbeat_at=T0 - timedelta(seconds=20)),
        )
        assert (await _ready(adapter))[0] == 503

    import asyncio

    asyncio.run(exercise())


def test_generation_settings_availability_uses_worker_progress(tmp_path, monkeypatch):
    import gov_webui.adapter as adapter

    settings = SimpleNamespace(
        fallback_policy=[],
        dispatch_enabled=True,
        version=1,
        policy_semantics="generation-enabled/v1",
        migration_disposition="current",
        migrated_at=T0.isoformat(),
    )
    store = SimpleNamespace(settings=lambda _project_id: settings)
    monkeypatch.setattr(
        adapter, "_project_record", lambda _project_id: SimpleNamespace(id="default")
    )
    monkeypatch.setattr(adapter, "_get_generation_store", lambda _project_id: store)
    monkeypatch.setattr(adapter, "MARGINALIA_DURABLE_GENERATION_AVAILABLE", True)
    monkeypatch.setattr(
        adapter, "MARGINALIA_GENERATION_HEARTBEAT_FILE", tmp_path / "heartbeat.json"
    )
    monkeypatch.setattr(adapter, "MARGINALIA_GENERATION_POLL_SECONDS", 2)

    async def exercise():
        missing = await adapter.get_generation_settings("default")
        assert missing["available"] is False
        write_json_atomic(tmp_path / "heartbeat.json", _recent_document(1))
        initial = await adapter.get_generation_settings("default")
        assert initial["available"] is False
        write_json_atomic(tmp_path / "heartbeat.json", _recent_document(2))
        ready = await adapter.get_generation_settings("default")
        assert ready["available"] is True

    import asyncio

    asyncio.run(exercise())
