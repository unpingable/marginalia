# SPDX-License-Identifier: Apache-2.0
"""Docket executor idempotency and crash-boundary tests."""

from __future__ import annotations

from writer_fixtures import generation_writer_lock

import hashlib
import json
import base64
from dataclasses import replace
from pathlib import Path

import pytest

from gov_webui.generation_executor import (
    DocketDispatch,
    EvidenceReference,
    ExecutorAttemptStore,
    ExecutorError,
    ExecutorPlan,
    GenerationExecutor,
    ProviderDefinitiveFailure,
    ProviderOutcomeUnknown,
    ProviderRefusedBeforeSend,
)
from gov_webui.generation_executor_cli import run
from gov_webui.generation_store import GenerationStore, GenerationStoreError, LogicalStatus


def digest(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode()).hexdigest()


def fixture(tmp_path: Path):
    generation_path = tmp_path / "generation.sqlite"
    store = GenerationStore(generation_path, writer_lock=generation_writer_lock(generation_path))
    request = store.create_request(
        client_request_id="client-1",
        project_id="project-a",
        session_id="session-a",
        expected_revision=0,
        canon_fingerprint=digest("canon"),
        guidance_fingerprint=digest("guidance"),
        original_model="model-a",
        original_route="route-a",
        request={
            "context_id": "context-a",
            "messages": [{"role": "user", "content": "Write"}],
            "model": "model-a",
        },
    ).request
    store.set_dispatch_enabled("project-a", True)
    reserved = store.reserve_dispatch(request.id)
    plan = ExecutorPlan(
        attempt_store=tmp_path / "attempts.sqlite",
        generation_store=generation_path,
        evidence_root=tmp_path / "evidence",
        evidence_keyring=tmp_path / "keys.json",
        evidence_retention_days=30,
        marginalia_dispatch_id=reserved.id,
        request_digest=reserved.request_digest,
        subject=digest("subject"),
        scope=digest("scope"),
    )
    dispatch = DocketDispatch(
        attempt=digest("attempt"),
        marker=digest("marker"),
        work_schema="marginalia.generation-dispatch/v1",
        work=plan.identity,
        subject=plan.subject,
        scope=plan.scope,
    )
    return store, request, plan, dispatch


def test_execute_runs_provider_once_and_exact_replay_returns_same_outcome(tmp_path: Path) -> None:
    store, request, plan, dispatch = fixture(tmp_path)
    calls = 0

    def provider(payload):
        nonlocal calls
        calls += 1
        assert payload["messages"][0]["content"] == "Write"
        assert payload["model"] == "model-a"
        return {"outcome": "authored", "content": "Result"}

    def evidence(response, **_identity):
        assert response["content"] == "Result"
        return EvidenceReference("evidence:key-1:one", digest("response"))

    executor = GenerationExecutor(
        plan,
        provider=provider,
        evidence_writer=evidence,
        writer_lock=generation_writer_lock(plan.generation_store),
    )
    first = executor.execute(dispatch)
    second = executor.execute(dispatch)

    assert first == second
    assert first.outcome == "success"
    assert calls == 1
    assert store.get_request(request.id).status is LogicalStatus.CANDIDATE


def test_crash_after_mechanics_boundary_cannot_repeat_provider(tmp_path: Path) -> None:
    _store, _request, plan, dispatch = fixture(tmp_path)
    attempts = ExecutorAttemptStore(
        plan.attempt_store, writer_lock=generation_writer_lock(plan.attempt_store)
    )
    assert attempts.reserve(dispatch) is None
    attempts.begin(dispatch)
    calls = 0

    def provider(_payload):
        nonlocal calls
        calls += 1
        return {}

    executor = GenerationExecutor(
        plan,
        provider=provider,
        evidence_writer=lambda *_args, **_kwargs: EvidenceReference("unused", digest("unused")),
        writer_lock=generation_writer_lock(plan.generation_store),
    )
    with pytest.raises(ExecutorError, match="already crossed"):
        executor.execute(dispatch)
    assert calls == 0
    reconciled = executor.reconcile(dispatch)
    assert reconciled.outcome == "indeterminate"


def test_timeout_is_indeterminate_and_reconcile_never_calls_provider(tmp_path: Path) -> None:
    store, request, plan, dispatch = fixture(tmp_path)
    calls = 0

    def provider(_payload):
        nonlocal calls
        calls += 1
        raise TimeoutError("provider deadline ended without lookup evidence")

    executor = GenerationExecutor(
        plan,
        provider=provider,
        evidence_writer=lambda *_args, **_kwargs: pytest.fail("no response exists"),
        writer_lock=generation_writer_lock(plan.generation_store),
    )
    result = executor.execute(dispatch)
    assert result.outcome == "indeterminate"
    assert store.get_request(request.id).status is LogicalStatus.UNKNOWN

    reconciled = executor.reconcile(dispatch)
    assert reconciled == result
    assert calls == 1


@pytest.mark.parametrize("already_unknown", [False, True])
def test_terminal_gateway_error_settles_and_independent_work_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, already_unknown: bool
) -> None:
    from test_ag_provider_gateway import _gateway

    gateway = _gateway(tmp_path)
    provider = FakeDurableProvider()
    current_body = {
        "error": {"code": 429, "message": "PRIVATE_BODY_SENTINEL"},
        "id": "response-error-1",
    }
    receipt_digest = None

    def providerctl(_operation, _request, **_kwargs):
        nonlocal receipt_digest
        body = json.dumps(current_body).encode()
        event = json.dumps(
            {
                "event": "http_response",
                "status": 200,
                "headers": {"x-request-id": "request-1"},
                "protocol_terminal": True,
                "body": base64.b64encode(body).decode(),
            }
        ).encode()
        receipt_digest = "sha256:" + hashlib.sha256(event).hexdigest()
        return {
            "status": "ok",
            "response": {
                "kind": "inference",
                "dispatch": provider.dispatch,
                "event_stream": base64.b64encode(event).decode(),
                "exact_event_stream": receipt_digest,
            },
        }

    monkeypatch.setattr(gateway, "_invoke", providerctl)

    def execute(transaction, *, selected_model):
        provider.execute_calls += 1
        if already_unknown and provider.execute_calls == 1:
            raise ProviderOutcomeUnknown("fixture wait ended before inspecting custody")
        return gateway.fetch(provider.dispatch, selected_model="writer")

    def fetch(dispatch_id, *, selected_model):
        provider.fetch_calls += 1
        return gateway.fetch(dispatch_id, selected_model="writer")

    def acknowledge(dispatch_id, exact_event_stream, custody):
        provider.ack_calls += 1
        assert exact_event_stream == receipt_digest

    monkeypatch.setattr(provider, "execute", execute)
    monkeypatch.setattr(provider, "fetch", fetch)
    monkeypatch.setattr(provider, "acknowledge", acknowledge)
    store, request, plan, dispatch = fixture(tmp_path)
    evidence_calls = []

    def retain(response, **_identity):
        evidence_calls.append(response)
        assert response["content"] == "Independent continuation."
        return EvidenceReference("evidence:fixture:success", digest("success-response"))

    executor = GenerationExecutor(
        plan,
        provider=provider,
        evidence_writer=retain,
        writer_lock=generation_writer_lock(plan.generation_store),
    )
    first = executor.execute(dispatch)
    if already_unknown:
        assert first.outcome == "indeterminate"
        assert store.get_request(request.id).status is LogicalStatus.UNKNOWN
    else:
        assert first.outcome == "failure"
    for _ in range(3):
        assert executor.reconcile(dispatch).outcome == "failure"
    assert store.get_request(request.id).status is LogicalStatus.FAILED
    assert provider.execute_calls == 1 and provider.ack_calls == 0
    assert evidence_calls == []
    events = store.events(request.id)
    failure = [event for event in events if event["event_type"] == "dispatch_failed"][-1]
    diagnostics = failure["detail"]["provider_diagnostics"]
    assert diagnostics["http_status"] == 200
    assert diagnostics["upstream_error_code"] == 429
    assert diagnostics["provider_event_digest"] == receipt_digest
    assert "PRIVATE_BODY_SENTINEL" not in json.dumps(events)
    assert store.request_payload(request.id)["messages"][0]["content"] == "Write"

    # The same store, project, session and provider can execute new work after
    # the failed attempt, without retrying its frozen identity or losing input.
    successor = store.create_request(
        client_request_id="independent-next",
        project_id=request.project_id,
        session_id=request.session_id,
        expected_revision=request.expected_revision,
        canon_fingerprint=request.canon_fingerprint,
        guidance_fingerprint=request.guidance_fingerprint,
        original_model=request.original_model,
        original_route=request.original_route,
        request=store.request_payload(request.id),
    ).request
    reserved = store.reserve_dispatch(successor.id)
    successor_plan = replace(
        plan, marginalia_dispatch_id=reserved.id, request_digest=reserved.request_digest
    )
    successor_dispatch = replace(
        dispatch,
        attempt=digest("independent-attempt"),
        marker=digest("independent-marker"),
        work=successor_plan.identity,
    )
    current_body = {
        "model": "upstream-writer",
        "choices": [
            {
                "message": {"role": "assistant", "content": "Independent continuation."},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 2, "completion_tokens": 3},
    }
    successor_executor = GenerationExecutor(
        successor_plan,
        provider=provider,
        evidence_writer=retain,
        writer_lock=generation_writer_lock(successor_plan.generation_store),
    )
    assert successor_executor.execute(successor_dispatch).outcome == "success"
    assert store.get_request(successor.id).status is LogicalStatus.CANDIDATE
    assert len(evidence_calls) == 1 and provider.execute_calls == 2 and provider.ack_calls == 1
    assert store.get_request(request.id).status is LogicalStatus.FAILED


def test_unknown_receipt_diagnostics_are_retained_once_without_redispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = FakeDurableProvider()
    provider.fail_execute = True
    diagnostics = {
        "schema_version": 1,
        "provider_event_digest": digest("ambiguous-response"),
        "provider_dispatch": provider.dispatch,
        "http_status": 200,
        "observed_at": "2026-10-03T22:00:00+00:00",
    }

    def fetch(dispatch_id, *, selected_model):
        provider.fetch_calls += 1
        raise ProviderOutcomeUnknown(
            "held receipt has no terminal event", provider_diagnostics=diagnostics
        )

    monkeypatch.setattr(provider, "fetch", fetch)
    store, request, dispatch, executor = _durable_executor(tmp_path, provider)
    assert executor.execute(dispatch).outcome == "indeterminate"
    frozen_updated_at = store.get_request(request.id).updated_at
    for _ in range(3):
        assert executor.reconcile(dispatch).outcome == "indeterminate"
    assert store.get_request(request.id).status is LogicalStatus.UNKNOWN
    assert store.get_request(request.id).updated_at == frozen_updated_at
    observations = [
        event
        for event in store.events(request.id)
        if event["event_type"] == "provider_diagnostics_observed"
    ]
    assert (
        len(observations) == 1 and observations[0]["detail"]["provider_diagnostics"] == diagnostics
    )
    assert provider.execute_calls == 1 and provider.fetch_calls == 3


def test_substituted_dispatch_is_refused_without_mechanics(tmp_path: Path) -> None:
    _store, _request, plan, dispatch = fixture(tmp_path)
    calls = 0

    def provider(_payload):
        nonlocal calls
        calls += 1
        return {}

    executor = GenerationExecutor(
        plan,
        provider=provider,
        evidence_writer=lambda *_args, **_kwargs: EvidenceReference("unused", digest("unused")),
        writer_lock=generation_writer_lock(plan.generation_store),
    )
    substituted = DocketDispatch(
        attempt=dispatch.attempt,
        marker=dispatch.marker,
        work_schema=dispatch.work_schema,
        work=dispatch.work,
        subject=digest("different-subject"),
        scope=dispatch.scope,
    )
    with pytest.raises(ExecutorError, match="subject or scope"):
        executor.execute(substituted)
    assert calls == 0


def test_plan_file_round_trips_and_plan_id_operation_is_exact(tmp_path: Path) -> None:
    _store, _request, plan, _dispatch = fixture(tmp_path)
    path = tmp_path / "executor-plan.json"
    path.write_text(json.dumps(plan.canonical_value()), encoding="utf-8")

    loaded = ExecutorPlan.from_file(path)
    assert loaded == plan
    assert run(["plan-id", str(path)]) == plan.identity


class FakeDurableProvider:
    def __init__(self, response: dict | None = None) -> None:
        self.dispatch = digest("provider-dispatch")
        self.exact = digest("provider-event-stream")
        self.response = response or {
            "outcome": "authored",
            "content": "Durably retained",
            "provider_evidence": {
                "dispatch": self.dispatch,
                "exact_event_stream": self.exact,
                "event_stream": "fixture",
            },
        }
        self.execute_calls = 0
        self.fetch_calls = 0
        self.ack_calls = 0
        self.fail_execute = False
        self.fail_first_ack = False

    def prepare(self, payload, **identity):
        assert payload["model"] == "model-a"
        assert identity["actual_route"] == "route-a"
        return {"schema": "fixture", "dispatch": self.dispatch}

    def execute(self, transaction, *, selected_model):
        self.execute_calls += 1
        assert transaction["dispatch"] == self.dispatch
        assert selected_model == "model-a"
        if self.fail_execute:
            raise ProviderOutcomeUnknown("browser wait ended")
        return self.response

    def fetch(self, dispatch, *, selected_model):
        self.fetch_calls += 1
        assert dispatch == self.dispatch
        assert selected_model == "model-a"
        return self.response

    def acknowledge(self, dispatch, exact_event_stream, custody):
        self.ack_calls += 1
        assert (dispatch, exact_event_stream) == (self.dispatch, self.exact)
        assert custody == digest("response")
        if self.fail_first_ack and self.ack_calls == 1:
            raise ProviderOutcomeUnknown("acknowledgment lost")


def _durable_executor(tmp_path: Path, provider: FakeDurableProvider):
    store, request, plan, dispatch = fixture(tmp_path)

    def evidence(response, **_identity):
        assert response["content"] == "Durably retained"
        return EvidenceReference("evidence:key-1:durable", digest("response"))

    return (
        store,
        request,
        dispatch,
        GenerationExecutor(
            plan,
            provider=provider,
            evidence_writer=evidence,
            writer_lock=generation_writer_lock(plan.generation_store),
        ),
    )


def test_durable_timeout_reconciles_fetched_response_without_redispatch(tmp_path: Path) -> None:
    provider = FakeDurableProvider()
    provider.fail_execute = True
    store, request, dispatch, executor = _durable_executor(tmp_path, provider)

    first = executor.execute(dispatch)
    assert first.outcome == "indeterminate"
    assert store.get_request(request.id).status is LogicalStatus.UNKNOWN

    recovered = executor.reconcile(dispatch)
    assert recovered.outcome == "success"
    assert provider.execute_calls == 1
    assert provider.fetch_calls == 1
    assert provider.ack_calls == 1
    assert store.get_request(request.id).status is LogicalStatus.CANDIDATE


def test_lost_ack_after_candidate_reconciles_existing_candidate(tmp_path: Path) -> None:
    provider = FakeDurableProvider()
    provider.fail_first_ack = True
    store, request, dispatch, executor = _durable_executor(tmp_path, provider)

    first = executor.execute(dispatch)
    assert first.outcome == "indeterminate"
    assert store.get_request(request.id).status is LogicalStatus.CANDIDATE

    recovered = executor.reconcile(dispatch)
    assert recovered.outcome == "success"
    assert provider.execute_calls == 1
    assert provider.fetch_calls == 0
    assert provider.ack_calls == 2
    assert len(store.list_dispatches(request.id)) == 1


def test_prepare_failure_is_definitive_before_provider_boundary(tmp_path: Path) -> None:
    provider = FakeDurableProvider()

    def refuse(*_args, **_kwargs):
        raise ExecutorError("route policy refused")

    provider.prepare = refuse
    store, request, dispatch, executor = _durable_executor(tmp_path, provider)

    result = executor.execute(dispatch)
    assert result.outcome == "failure"
    assert provider.execute_calls == 0
    assert store.get_request(request.id).status is LogicalStatus.FAILED
    assert store.get_request(request.id).failure_type == "provider_unavailable"


def test_execute_predispatch_refusal_is_definitive_provider_unavailable(tmp_path: Path) -> None:
    provider = FakeDurableProvider()

    def refuse(transaction, *, selected_model):
        provider.execute_calls += 1
        raise ProviderRefusedBeforeSend("provider refused before send: unavailable")

    provider.execute = refuse
    store, request, dispatch, executor = _durable_executor(tmp_path, provider)

    result = executor.execute(dispatch)

    assert result.outcome == "failure"
    assert store.get_request(request.id).status is LogicalStatus.FAILED
    assert store.get_request(request.id).failure_type == "provider_unavailable"
    events = store.events(request.id)
    assert events[-1]["event_type"] == "dispatch_failed"
    assert events[-1]["detail"] == {
        "reason": "provider refused before send: unavailable",
        "failure_type": "provider_unavailable",
    }


def test_reconcile_predispatch_refusal_fails_executing_dispatch(tmp_path: Path) -> None:
    provider = FakeDurableProvider()

    def interrupt(_transaction, *, selected_model):
        raise KeyboardInterrupt

    provider.execute = interrupt
    store, request, dispatch, executor = _durable_executor(tmp_path, provider)

    # A crash after the mechanics boundary leaves the attempt executing and the
    # durable dispatch executing without an unknown projection.
    with pytest.raises(KeyboardInterrupt):
        executor.execute(dispatch)
    assert store.get_request(request.id).status is LogicalStatus.DISPATCHING

    def refuse_fetch(dispatch_id, *, selected_model):
        raise ProviderRefusedBeforeSend("provider refused before send: unavailable")

    provider.fetch = refuse_fetch

    recovered = executor.reconcile(dispatch)

    assert recovered.outcome == "failure"
    assert store.get_request(request.id).status is LogicalStatus.FAILED
    assert store.get_request(request.id).failure_type == "provider_unavailable"


def test_reconcile_predispatch_refusal_settles_unknown_dispatch(tmp_path: Path) -> None:
    provider = FakeDurableProvider()
    provider.fail_execute = True
    store, request, dispatch, executor = _durable_executor(tmp_path, provider)

    first = executor.execute(dispatch)
    assert first.outcome == "indeterminate"
    assert store.get_request(request.id).status is LogicalStatus.UNKNOWN

    def refuse_fetch(dispatch_id, *, selected_model):
        raise ProviderRefusedBeforeSend(
            "provider transport failed before any request was sent: connect"
        )

    provider.fetch = refuse_fetch

    recovered = executor.reconcile(dispatch)

    assert recovered.outcome == "failure"
    settled = store.get_request(request.id)
    assert settled.status is LogicalStatus.FAILED
    assert settled.failure_type == "provider_unavailable"
    assert store.list_dispatches(request.id)[0].status.value == "failed"
    events = store.events(request.id)
    assert events[-1]["event_type"] == "dispatch_failed"
    assert events[-1]["detail"] == {
        "reason": "provider transport failed before any request was sent: connect",
        "failure_type": "provider_unavailable",
        "disposition": "executor_reconcile",
        "ground": "providerd_transport_connect_predispatch",
    }
    # The settlement is terminal: a later reconcile returns the stored outcome.
    assert executor.reconcile(dispatch) == recovered


def test_reconcile_terminal_response_settles_unknown_dispatch(tmp_path: Path) -> None:
    provider = FakeDurableProvider()
    provider.fail_execute = True
    store, request, dispatch, executor = _durable_executor(tmp_path, provider)

    first = executor.execute(dispatch)
    assert first.outcome == "indeterminate"
    assert store.get_request(request.id).status is LogicalStatus.UNKNOWN

    def terminal_fetch(dispatch_id, *, selected_model):
        raise ProviderDefinitiveFailure(
            "provider returned a terminal response with no authored text "
            "(finish_reason='length'); the output budget may be exhausted by reasoning"
        )

    provider.fetch = terminal_fetch

    recovered = executor.reconcile(dispatch)

    assert recovered.outcome == "failure"
    settled = store.get_request(request.id)
    assert settled.status is LogicalStatus.FAILED
    assert settled.failure_type == "provider_execution"
    assert store.list_dispatches(request.id)[0].status.value == "failed"
    events = store.events(request.id)
    assert events[-1]["event_type"] == "dispatch_failed"
    assert events[-1]["detail"] == {
        "reason": "provider returned a terminal response with no authored text "
        "(finish_reason='length'); the output budget may be exhausted by reasoning",
        "failure_type": "provider_execution",
        "disposition": "executor_reconcile",
        "ground": "providerd_terminal_response",
    }
    # The settlement is terminal: a later reconcile returns the stored outcome.
    assert executor.reconcile(dispatch) == recovered


def test_provider_callbacks_have_no_root_ownership_or_open_store_transaction(tmp_path, monkeypatch):
    import sqlite3
    from gov_webui.writer_lock import WriterLock

    provider = FakeDurableProvider()
    provider.fail_execute = True
    store, request, dispatch, executor = _durable_executor(tmp_path, provider)
    observed = []

    def instrument(name, callback):
        def call(*args, **kwargs):
            # A separate descriptor can obtain exclusive ownership only after
            # every local store and coordinator shared acquisition has ended.
            with WriterLock(tmp_path, create=False, timeout_seconds=0.2).exclusive():
                for path in (store.path, executor.attempts.path):
                    with sqlite3.connect(path, timeout=0.2) as connection:
                        connection.execute("BEGIN IMMEDIATE")
                        connection.rollback()
                observed.append(name)
            return callback(*args, **kwargs)

        return call

    for name in ("execute", "fetch", "acknowledge"):
        monkeypatch.setattr(provider, name, instrument(name, getattr(provider, name)))
    assert executor.execute(dispatch).outcome == "indeterminate"
    provider.fail_execute = False
    assert executor.reconcile(dispatch).outcome == "success"
    assert observed == ["execute", "fetch", "acknowledge"]
    assert store.get_request(request.id).status is LogicalStatus.CANDIDATE


def _contend_future_schema(store_type, path: Path, root: Path, start, results) -> None:
    from gov_webui.writer_lock import WriterLock

    store_type._schema_current = lambda self: False
    start.wait(10)
    try:
        store_type(path, writer_lock=WriterLock(root, create=False))
    except (ExecutorError, GenerationStoreError) as error:
        results.put(type(error).__name__)


def test_future_attempt_schema_is_revalidated_without_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3
    from gov_webui.writer_lock import WriterLock

    path = tmp_path / "attempts.sqlite"
    lock = WriterLock(tmp_path, create=True)
    ExecutorAttemptStore(path, writer_lock=lock)
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA user_version=99")
    before = {item.name: item.read_bytes() for item in tmp_path.iterdir() if item.is_file()}
    monkeypatch.setattr(ExecutorAttemptStore, "_schema_current", lambda self: False)

    with pytest.raises(ExecutorError, match="unsupported future executor attempt schema"):
        ExecutorAttemptStore(path, writer_lock=lock)

    after = {item.name: item.read_bytes() for item in tmp_path.iterdir() if item.is_file()}
    assert after == before
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 99


@pytest.mark.parametrize("kind", ["generation", "attempt"])
def test_two_processes_refuse_future_schema_without_mutation(kind: str, tmp_path: Path) -> None:
    import multiprocessing as mp
    import sqlite3
    from gov_webui.writer_lock import WriterLock

    store_type = GenerationStore if kind == "generation" else ExecutorAttemptStore
    path = tmp_path / f"{kind}.sqlite"
    lock = WriterLock(tmp_path, create=True)
    store_type(path, writer_lock=lock)
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA user_version=99")
    before = {item.name: item.read_bytes() for item in tmp_path.iterdir() if item.is_file()}
    context = mp.get_context("fork")
    start, results = context.Event(), context.Queue()
    processes = [
        context.Process(
            target=_contend_future_schema,
            args=(store_type, path, tmp_path, start, results),
        )
        for _ in range(2)
    ]
    try:
        for process in processes:
            process.start()
        start.set()
        observed = {results.get(timeout=10) for _ in processes}
        for process in processes:
            process.join(10)
        assert observed == {
            "GenerationTransitionError" if kind == "generation" else "ExecutorError"
        }
        assert all(process.exitcode == 0 for process in processes)
        after = {item.name: item.read_bytes() for item in tmp_path.iterdir() if item.is_file()}
        assert after == before
    finally:
        for process in processes:
            if process.is_alive():
                process.kill()
                process.join()
