# SPDX-License-Identifier: Apache-2.0
"""Live worker admission, independent-session continuity, and ownership tests."""

from __future__ import annotations

from writer_fixtures import generation_writer_lock

import time
from dataclasses import replace
from pathlib import Path
from threading import Event, Lock

import pytest

from gov_webui import generation_worker as worker
from gov_webui.evidence_store import create_keyring
from gov_webui.generation_store import GenerationSessionOccupied, GenerationStore, LogicalStatus
from test_generation_worker import _worker_config


def _config(tmp_path: Path, **overrides):
    create_keyring(tmp_path / "keys", key_id="fixture", key=b"k" * 32)
    return _worker_config(tmp_path, tmp_path / "contexts", **overrides)


def _request(config, context, session="s", client="one"):
    store = GenerationStore(
        config.contexts_root / context / "marginalia" / "generation.sqlite",
        writer_lock=generation_writer_lock(
            config.contexts_root / context / "marginalia" / "generation.sqlite"
        ),
    )
    request = store.create_request(
        client_request_id=client,
        project_id=context,
        session_id=session,
        expected_revision=0,
        canon_fingerprint="c",
        guidance_fingerprint="g",
        original_model="m",
        original_route="r",
        request={"context_id": context, "messages": [], "model": "m"},
    ).request
    store.set_dispatch_enabled(context, True)
    return store, request


def _finish(store, request):
    dispatch = store.reserve_dispatch(request.id)
    store.mark_failed(dispatch.id, "fixture terminal refusal")
    return "failed"


def _until(scheduler, predicate):
    deadline = time.monotonic() + 3
    results = []
    while not predicate():
        assert time.monotonic() < deadline, "scheduler failed to make bounded progress"
        results.extend(scheduler.poll())
        time.sleep(0.005)
    return results


def test_slow_project_does_not_block_existing_or_new_project(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _, slow = _request(config, "a")
    fast_store, fast = _request(config, "b")
    entered = Event()
    release = Event()

    def drive(config, store, request):
        if request.id == slow.id:
            entered.set()
            assert release.wait(3)
        return _finish(store, request)

    monkeypatch.setattr(worker, "process_one", drive)
    scheduler = worker.GenerationScheduler(config)
    try:
        _until(scheduler, entered.is_set)
        _until(scheduler, lambda: fast_store.get_request(fast.id).status is LogicalStatus.FAILED)
        new_store, new = _request(config, "c")
        _until(scheduler, lambda: new_store.get_request(new.id).status is LogicalStatus.FAILED)
        assert not release.is_set()
    finally:
        release.set()
        scheduler.close()


def test_same_session_and_request_have_exactly_one_active_owner(tmp_path, monkeypatch):
    config = _config(tmp_path)
    store, first = _request(config, "a", client="first")
    # Reconstruct an existing queue from the prior admission policy, then
    # restore the current guard before exercising scheduler ownership.
    with monkeypatch.context() as prior_admission:
        prior_admission.setattr(GenerationStore, "_blocking_conversation", lambda *_a, **_k: None)
        _, second = _request(config, "a", client="second")
    with pytest.raises(GenerationSessionOccupied) as occupied:
        _request(config, "a", client="third")
    assert occupied.value.request_id == first.id
    assert len(store.list_requests()) == 2
    entered = Event()
    release = Event()
    calls = []

    def drive(config, store, request):
        calls.append(request.id)
        if request.id == first.id:
            entered.set()
            assert release.wait(3)
        return _finish(store, request)

    monkeypatch.setattr(worker, "process_one", drive)
    scheduler = worker.GenerationScheduler(config)
    try:
        _until(scheduler, entered.is_set)
        for _ in range(5):
            scheduler.poll()
        assert calls == [first.id]
        assert scheduler.active_count == 1
        assert store.list_dispatches(second.id) == []
        release.set()
        _until(scheduler, lambda: store.get_request(second.id).status is LogicalStatus.FAILED)
        assert calls == [first.id, second.id]
        assert len(store.list_dispatches(first.id)) == len(store.list_dispatches(second.id)) == 1
    finally:
        release.set()
        scheduler.close()


def test_admission_bound_and_round_robin_database_fairness(tmp_path, monkeypatch):
    config = _config(tmp_path, max_concurrent_sessions=2)
    for index in range(4):
        _request(config, "a", session=f"s{index}", client=f"c{index}")
    _, b = _request(config, "b")
    c_store, c = _request(config, "c")
    releases = {"a": Event(), "b": Event(), "c": Event()}
    calls = []
    lock = Lock()
    entered = Event()

    def drive(config, store, request):
        with lock:
            calls.append(request.project_id)
            if len(calls) == 2:
                entered.set()
        assert releases[request.project_id].wait(3)
        return _finish(store, request)

    monkeypatch.setattr(worker, "process_one", drive)
    scheduler = worker.GenerationScheduler(config)
    try:
        # Admission is fair among completed inspection snapshots. Stage all
        # three initial scans before asserting the first ready-database round;
        # serving B/C while A's scan is still pending is also valid continuity.
        scheduler.poll()
        scans = tuple(scheduler._inspections.values())
        assert len(scans) == 3
        for scan in scans:
            scan.result(timeout=2)
        _until(scheduler, entered.is_set)
        assert sorted(calls) == ["a", "b"]
        for _ in range(5):
            scheduler.poll()
        assert scheduler.active_count == 2 and len(calls) == 2
        releases["b"].set()
        _until(scheduler, lambda: "c" in calls)
        assert set(calls[:2]) == {"a", "b"} and calls[2] == "c"
        assert scheduler.active_count <= 2
        releases["c"].set()
        _until(scheduler, lambda: c_store.get_request(c.id).status is LogicalStatus.FAILED)
        assert b.id != c.id
    finally:
        for event in releases.values():
            event.set()
        scheduler.close()


def test_new_unknown_is_backed_off_before_owner_is_released(tmp_path, monkeypatch):
    config = _config(tmp_path)
    store, request = _request(config, "a")
    calls = []

    def drive(config, store, request):
        calls.append(request.id)
        dispatch = store.reserve_dispatch(request.id)
        store.mark_unknown(dispatch.id, "fixture unavailable terminal event")
        return "reconciliation_required"

    monkeypatch.setattr(worker, "process_one", drive)
    scheduler = worker.GenerationScheduler(config)
    try:
        _until(scheduler, lambda: store.get_request(request.id).next_reconcile_at is not None)
        _until(scheduler, lambda: scheduler.active_count == 0)
        refreshed = store.get_request(request.id)
        assert refreshed.status is LogicalStatus.UNKNOWN
        assert refreshed.next_reconcile_at is not None and refreshed.reconcile_attempts == 1
        for _ in range(5):
            scheduler.poll()
        assert calls == [request.id]
        assert len(store.list_dispatches(request.id)) == 1
    finally:
        scheduler.close()


def test_drive_exception_preserves_unknown_and_allows_other_work(tmp_path, monkeypatch):
    config = _config(tmp_path)
    store, request = _request(config, "a")
    other_store, other = _request(config, "b")

    def drive(config, current_store, current):
        if current.id == request.id:
            dispatch = current_store.reserve_dispatch(current.id)
            current_store.mark_unknown(dispatch.id, "fixture process deadline")
            raise worker.GenerationWorkerError("fixture deadline")
        return _finish(current_store, current)

    monkeypatch.setattr(worker, "process_one", drive)
    scheduler = worker.GenerationScheduler(config)
    try:
        results = _until(
            scheduler, lambda: other_store.get_request(other.id).status is LogicalStatus.FAILED
        )
        results.extend(_until(scheduler, lambda: scheduler.active_count == 0))
        assert any(
            item.get("request_id") == request.id and item["state"] == "error" for item in results
        )
        assert store.get_request(request.id).status is LogicalStatus.UNKNOWN
        assert store.get_request(request.id).next_reconcile_at is not None
        assert len(store.list_dispatches(request.id)) == 1
    finally:
        scheduler.close()


def test_slow_readiness_does_not_block_live_main_admission(tmp_path, monkeypatch):
    config = _config(tmp_path)
    store, request = _request(config, "a")
    readiness_entered = Event()
    readiness_release = Event()
    ticks = 0

    def readiness(config):
        readiness_entered.set()
        assert readiness_release.wait(3)
        return {"state": "fixture_readiness"}

    class Finished(Exception):
        pass

    def tick(_seconds):
        nonlocal ticks
        ticks += 1
        if store.get_request(request.id).status is LogicalStatus.FAILED:
            assert readiness_entered.is_set() and not readiness_release.is_set()
            readiness_release.set()
            raise Finished
        assert ticks < 1000
        # Event.wait avoids replacing sleep used by executor fixture machinery.
        Event().wait(0.005)

    monkeypatch.setattr(worker.WorkerConfig, "from_environment", lambda: config)
    monkeypatch.setattr(worker, "refresh_provider_readiness", readiness)
    monkeypatch.setattr(
        worker, "process_one", lambda config, store, request: _finish(store, request)
    )
    monkeypatch.setattr(worker.time, "sleep", tick)
    try:
        with pytest.raises(Finished):
            worker.main()
    finally:
        readiness_release.set()


@pytest.mark.parametrize("value", [0, 5])
def test_scheduler_refuses_outside_provider_resource_envelope(tmp_path, value):
    config = _config(tmp_path)
    with pytest.raises(worker.GenerationWorkerError, match="between 1 and 4"):
        worker.GenerationScheduler(replace(config, max_concurrent_sessions=value))


def test_independent_schedulers_refuse_second_live_session_owner(tmp_path, monkeypatch):
    config = _config(tmp_path)
    store, request = _request(config, "a")
    store.reserve_dispatch(request.id)
    entered, release = Event(), Event()
    calls = []

    def drive(config, store, current):
        calls.append(current.id)
        entered.set()
        assert release.wait(3)
        dispatch = store.list_dispatches(current.id)[0]
        store.mark_unknown(dispatch.id, "fixture indeterminate outcome")
        return "reconciliation_required"

    monkeypatch.setattr(worker, "process_one", drive)
    schedulers = [worker.GenerationScheduler(config), worker.GenerationScheduler(config)]
    try:
        _until(schedulers[0], entered.is_set)
        schedulers[1].poll()
        results = []
        deadline = time.monotonic() + 2
        while not any(result["state"] == "owned_elsewhere" for result in results):
            assert time.monotonic() < deadline
            results.extend(schedulers[1].poll())
            time.sleep(0.005)
        assert calls == [request.id]
        assert len(store.list_dispatches(request.id)) == 1
        release.set()
        _until(schedulers[0], lambda: schedulers[0].active_count == 0)
        for scheduler in schedulers:
            scheduler.poll()
        assert calls == [request.id]
    finally:
        release.set()
        for scheduler in schedulers:
            scheduler.close()


def test_worker_process_death_releases_owner_without_new_dispatch(tmp_path, monkeypatch):
    import json
    import os
    import signal
    import subprocess
    import sys

    config = _config(tmp_path)
    store, request = _request(config, "a")
    dispatch = store.reserve_dispatch(request.id)
    ready = tmp_path / "owned.json"
    child = tmp_path / "worker-owner.py"
    child.write_text("""import sys,json,time
from pathlib import Path
from gov_webui import generation_worker as worker
from gov_webui.generation_store import GenerationStore
from test_generation_worker import _worker_config
from gov_webui.writer_lock import WriterLock
root,ready,request_id=Path(sys.argv[1]),Path(sys.argv[2]),sys.argv[3]
config=_worker_config(root,root/"contexts")
store=GenerationStore(config.contexts_root/"a"/"marginalia"/"generation.sqlite",writer_lock=WriterLock(root,create=True))
def held(config,store,request):
    dispatch=store.list_dispatches(request.id)[0]
    store.mark_unknown(dispatch.id,"fixture provider outcome unavailable")
    ready.write_text(json.dumps({"dispatch_id":dispatch.id}))
    while True: time.sleep(1)
worker.process_one=held
worker._drive_request(config,store,store.get_request(request_id))
""")
    process = subprocess.Popen(
        [sys.executable, str(child), str(tmp_path), str(ready), request.id],
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 3
        while not ready.exists():
            assert process.poll() is None, "fixture failed before ownership"
            assert time.monotonic() < deadline
            time.sleep(0.005)
        assert json.loads(ready.read_text())["dispatch_id"] == dispatch.id
        called = []

        def recover(config, current_store, current):
            called.append(current.id)
            assert current_store.get_request(current.id).status is LogicalStatus.UNKNOWN
            assert [item.id for item in current_store.list_dispatches(current.id)] == [dispatch.id]
            return "reconciliation_required"

        monkeypatch.setattr(worker, "process_one", recover)
        assert worker._drive_request(config, store, request)["state"] == "owned_elsewhere"
        assert called == []
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=2)
        assert worker._drive_request(config, store, request)["state"] == "reconciliation_required"
        assert called == [request.id]
        assert [item.id for item in store.list_dispatches(request.id)] == [dispatch.id]
        assert store.get_request(request.id).status is LogicalStatus.UNKNOWN
        assert store.get_request(request.id).next_reconcile_at is not None
        # Independent work can continue after the same process-death boundary.
        other_store, other = _request(config, "b")
        monkeypatch.setattr(
            worker, "process_one", lambda config, store, request: _finish(store, request)
        )
        assert worker._drive_request(config, other_store, other)["state"] == "failed"
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=2)


def test_expiry_purge_waiting_on_audit_writer_does_not_block_new_project(tmp_path, monkeypatch):
    import fcntl
    from datetime import datetime, timedelta, timezone
    from gov_webui.evidence_store import EncryptedEvidenceStore

    config = _config(tmp_path)
    store, request = _request(config, "a")
    evidence = EncryptedEvidenceStore(
        store.path.parent / "generation-evidence",
        config.evidence_keyring,
        writer_lock=generation_writer_lock(store.path.parent / "generation-evidence"),
    )
    ref = evidence.write(
        {"fixture": "expiry"},
        logical_request_id=request.id,
        dispatch_id="fixture",
        docket_attempt="fixture",
        now=datetime.now(timezone.utc) - timedelta(days=31),
    )
    blob = evidence.blobs / (ref.reference.split(":")[-1] + ".json")
    monkeypatch.setattr(
        worker, "process_one", lambda config, store, request: _finish(store, request)
    )
    scheduler = worker.GenerationScheduler(config)
    with evidence.audit_lock_path.open("a+b") as audit_writer:
        fcntl.flock(audit_writer.fileno(), fcntl.LOCK_EX)
        try:
            scheduler.poll()
            deadline = time.monotonic() + 2
            while blob.exists():
                assert time.monotonic() < deadline, (
                    "actual expiry purge did not reach audit boundary"
                )
                time.sleep(0.005)
            new_store, new = _request(config, "c")
            # Purge is blocked on the actual writer lock throughout this drive.
            _until(scheduler, lambda: new_store.get_request(new.id).status is LogicalStatus.FAILED)
            assert len(new_store.list_dispatches(new.id)) == 1
        finally:
            fcntl.flock(audit_writer.fileno(), fcntl.LOCK_UN)
            scheduler.close()


def test_malformed_databases_are_isolated_from_healthy_admission(tmp_path, monkeypatch):
    config = _config(tmp_path)
    for index in range(5):
        path = config.contexts_root / f"a{index}" / "marginalia" / "generation.sqlite"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"campaign-owned malformed database fixture")
    healthy, request = _request(config, "z")
    monkeypatch.setattr(
        worker, "process_one", lambda config, store, request: _finish(store, request)
    )
    scheduler = worker.GenerationScheduler(config)
    try:
        results = _until(
            scheduler, lambda: healthy.get_request(request.id).status is LogicalStatus.FAILED
        )
        assert any(item["state"] == "store_inspection_error" for item in results)
        for path in config.contexts_root.glob("a*/marginalia/generation.sqlite"):
            assert path.read_bytes() == b"campaign-owned malformed database fixture"
    finally:
        scheduler.close()


def test_new_project_discovery_with_twenty_cached_stores_and_actual_busy_inspection(
    tmp_path, monkeypatch
):
    config = _config(tmp_path)
    warm = [_request(config, f"cached{index:02}") for index in range(20)]
    monkeypatch.setattr(
        worker, "process_one", lambda config, store, request: _finish(store, request)
    )
    scheduler = worker.GenerationScheduler(config)
    connection = None
    try:
        _until(
            scheduler,
            lambda: all(
                store.get_request(request.id).status is LogicalStatus.FAILED
                for store, request in warm
            ),
        )
        slow_store, _ = _request(config, "aa-slow")
        connection = slow_store._connect()
        connection.execute("BEGIN IMMEDIATE")
        scheduler.poll()  # first initialization waits on the actual writer
        new_store, new = _request(config, "zz-new")
        began = time.monotonic()
        _until(scheduler, lambda: new_store.get_request(new.id).status is LogicalStatus.FAILED)
        assert connection.in_transaction
        assert len(new_store.list_dispatches(new.id)) == 1
        print(
            f"NEW_PROJECT_DISCOVERY: twenty cached databases, one actual writer-blocked initialization; continuation {time.monotonic() - began:.3f}s"
        )
    finally:
        if connection is not None:
            connection.rollback()
            connection.close()
        scheduler.close()
