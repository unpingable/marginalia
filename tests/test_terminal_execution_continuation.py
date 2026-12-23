"""Exact closed local execution permits new work without settling UNKNOWN."""

from __future__ import annotations

from writer_fixtures import generation_writer_lock

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sqlite3
import threading

import pytest

from gov_webui.generation_executor import (
    AttemptState,
    ExecutorAttemptStore,
    ExecutorError,
    GenerationExecutor,
    ProviderOutcomeUnknown,
    VerifiedProviderExecutionClosure,
)
from gov_webui.generation_store import (
    GenerationSessionOccupied,
    GenerationStore,
    GenerationTransitionError,
    LogicalStatus,
)
from test_ag_provider_gateway import _anthropic_gateway, _gateway
from test_generation_executor import FakeDurableProvider, digest, fixture
from test_marginalia_product import product_client as _product_client

product_client = _product_client
BODY = b'{"class":"body","event":"transport_failure"}'
EXACT = "sha256:" + hashlib.sha256(BODY).hexdigest()
PROVIDER = digest("closed-provider")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def native_incomplete_event(receipt):
    if receipt == "body":
        return BODY
    if receipt in {"timeout", "other"}:
        return canonical({"event": "transport_failure", "class": receipt})
    if receipt == "limit":
        return canonical(
            {
                "event": "response_limit_exceeded",
                "status": 200,
                "headers": {},
                "maximum_bytes": 4096,
            }
        )
    body = b"{incomplete JSON"
    if receipt == "missing_choices":
        body = canonical({"model": "upstream-writer"})
    if receipt in {"length", "protocol_incomplete"}:
        body = canonical(
            {
                "model": "upstream-writer",
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "PRIVATE_PARTIAL_TEXT"},
                        "finish_reason": "length" if receipt == "length" else "stop",
                    }
                ],
            }
        )
    return canonical(
        {
            "event": "http_response",
            "status": 200,
            "headers": {"x-request-id": "bounded-local-fixture"},
            "protocol_terminal": receipt != "protocol_incomplete",
            "body": base64.b64encode(body).decode(),
        }
    )


def test_current_anthropic_adapter_max_tokens_partial_is_unknown_with_exact_closure(
    tmp_path, monkeypatch
):
    gateway = _anthropic_gateway(tmp_path)
    model = gateway.catalog.resolve("writer")
    body = canonical(
        {
            "model": model.model_id,
            "content": [{"type": "text", "text": "PRIVATE_PARTIAL_TEXT"}],
            "stop_reason": "max_tokens",
            "usage": {},
        }
    )
    event = canonical(
        {
            "event": "http_response",
            "status": 200,
            "headers": {},
            "protocol_terminal": True,
            "body": base64.b64encode(body).decode(),
        }
    )
    exact = "sha256:" + hashlib.sha256(event).hexdigest()
    monkeypatch.setattr(
        gateway,
        "_invoke",
        lambda *_a, **_k: {
            "status": "ok",
            "response": {
                "kind": "inference",
                "dispatch": PROVIDER,
                "exact_event_stream": exact,
                "event_stream": base64.b64encode(event).decode(),
            },
        },
    )
    with pytest.raises(ProviderOutcomeUnknown, match="incomplete Anthropic") as caught:
        gateway.fetch(PROVIDER, selected_model="writer")
    assert caught.value.execution_closure == VerifiedProviderExecutionClosure(
        PROVIDER, exact, event
    )


@pytest.mark.parametrize(
    "receipt",
    [
        "malformed_json",
        "missing_choices",
        "length",
        "protocol_incomplete",
        "timeout",
        "other",
        "limit",
    ],
)
def test_known_native_available_incomplete_events_close_locally_and_remain_unknown(
    tmp_path, monkeypatch, receipt
):
    event = native_incomplete_event(receipt)
    exact = "sha256:" + hashlib.sha256(event).hexdigest()
    gateway = _gateway(tmp_path)
    monkeypatch.setattr(
        gateway,
        "_invoke",
        lambda *_a, **_k: {
            "status": "ok",
            "response": {
                "kind": "inference",
                "dispatch": PROVIDER,
                "exact_event_stream": exact,
                "event_stream": base64.b64encode(event).decode(),
            },
        },
    )
    with pytest.raises(ProviderOutcomeUnknown) as caught:
        gateway.fetch(PROVIDER, selected_model="writer")
    assert caught.value.execution_closure == VerifiedProviderExecutionClosure(
        PROVIDER, exact, event
    )
    path = tmp_path / "generation.sqlite"
    store = GenerationStore(path, writer_lock=generation_writer_lock(path))
    old, dispatch = unknown(store)
    before = store.get_request(old.id)
    store.record_execution_closure(
        dispatch.id, provider_dispatch=PROVIDER, exact_event_stream=exact, event_stream=event
    )
    reopened = GenerationStore(path, writer_lock=generation_writer_lock(path))
    assert reopened.get_request(old.id) == before
    assert reopened.execution_closure(old.id)["provider_event_digest"] == exact
    assert create(reopened, "independent-new-input").id != old.id
    assert len(reopened.list_dispatches(old.id)) == 1
    with pytest.raises(GenerationTransitionError):
        reopened.record_candidate(
            dispatch.id, response_digest=digest("late-partial"), evidence_ref="fixture"
        )


@pytest.mark.parametrize(
    "invalid",
    [
        "duplicate",
        "noncanonical",
        "boolean_status",
        "boolean_limit",
        "unknown_variant",
        "extra_field",
        "bad_base64",
        "untyped_terminal",
        "bounded",
    ],
)
def test_native_closure_shape_and_canonical_bound_fail_closed(tmp_path, monkeypatch, invalid):
    event = json.loads(native_incomplete_event("malformed_json"))
    if invalid == "boolean_status":
        event["status"] = True
    if invalid == "boolean_limit":
        event = {
            "event": "response_limit_exceeded",
            "status": 200,
            "headers": {},
            "maximum_bytes": True,
        }
    if invalid == "unknown_variant":
        event["event"] = "future_variant"
    if invalid == "extra_field":
        event["unexpected"] = "fixture"
    if invalid == "bad_base64":
        event["body"] = "not base64!"
    if invalid == "untyped_terminal":
        event["protocol_terminal"] = 1
    raw = canonical(event)
    if invalid == "duplicate":
        raw = b'{"class":"other","class":"body","event":"transport_failure"}'
    if invalid == "noncanonical":
        raw = json.dumps(event).encode()
    if invalid == "bounded":
        monkeypatch.setattr(
            "gov_webui.generation_store.MAX_PROVIDER_EVENT_STREAM_BYTES", len(raw) - 1
        )
    store = GenerationStore(
        tmp_path / "generation.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "generation.sqlite"),
    )
    old, dispatch = unknown(store)
    with pytest.raises(GenerationTransitionError, match="invalid exact native"):
        store.record_execution_closure(
            dispatch.id,
            provider_dispatch=PROVIDER,
            exact_event_stream="sha256:" + hashlib.sha256(raw).hexdigest(),
            event_stream=raw,
        )
    assert store.execution_closure(old.id) is None
    with pytest.raises(GenerationSessionOccupied):
        create(store)


@pytest.mark.parametrize("status", [0, 600, 999, 65535, -1, 65536, True])
def test_closure_status_matches_native_u16_domain_without_outcome_inference(status):
    event = canonical(
        {"event": "response_limit_exceeded", "status": status, "headers": {}, "maximum_bytes": 4096}
    )
    valid = GenerationStore._valid_available_closure(
        PROVIDER, "sha256:" + hashlib.sha256(event).hexdigest(), event
    )
    assert valid is (type(status) is int and 0 <= status <= 65535)


def create(store, client_id="new", *, purpose="conversation", session="session-a", fallbacks=()):
    return store.create_request(
        client_request_id=client_id,
        project_id="project-a",
        session_id=session,
        purpose=purpose,
        expected_revision=0,
        canon_fingerprint=digest("canon"),
        fallback_policy=fallbacks,
        guidance_fingerprint=digest("guidance"),
        original_model="model-a",
        original_route="route-a",
        request={
            "model": "model-a",
            "messages": [{"role": "user", "content": "Keep exact input."}],
        },
    ).request


def unknown(store):
    request = create(store, "old")
    dispatch = store.reserve_dispatch(request.id)
    store.mark_executing(dispatch.id, PROVIDER)
    store.mark_unknown(dispatch.id, "opaque outcome; no prose inference")
    return store.get_request(request.id), dispatch


def close(store, dispatch):
    store.record_execution_closure(
        dispatch.id, provider_dispatch=PROVIDER, exact_event_stream=EXACT, event_stream=BODY
    )


@pytest.mark.parametrize("invalid", [None, "digest", "dispatch", "shape", "kind"])
def test_gateway_closure_requires_exact_available_body_receipt(tmp_path, monkeypatch, invalid):
    gateway = _gateway(tmp_path)
    event = BODY if invalid != "shape" else b'{"class":"not_native","event":"transport_failure"}'
    response = {
        "kind": "inference",
        "dispatch": PROVIDER,
        "event_stream": base64.b64encode(event).decode(),
        "exact_event_stream": "sha256:" + hashlib.sha256(event).hexdigest(),
    }
    if invalid == "digest":
        response["exact_event_stream"] = digest("wrong")
    if invalid == "dispatch":
        response["dispatch"] = digest("wrong")
    if invalid == "kind":
        response["kind"] = "reserved"
    monkeypatch.setattr(
        gateway, "_invoke", lambda *_args, **_kwargs: {"status": "ok", "response": response}
    )
    with pytest.raises(ProviderOutcomeUnknown) as caught:
        gateway.fetch(PROVIDER, selected_model="writer")
    closure = caught.value.execution_closure
    if invalid is None:
        assert closure == VerifiedProviderExecutionClosure(PROVIDER, EXACT, BODY)
    else:
        assert closure is None


def test_closure_is_additive_durable_permanent_unknown_and_new_input_authority(tmp_path):
    path = tmp_path / "generation.sqlite"
    store = GenerationStore(path, writer_lock=generation_writer_lock(path))
    old, dispatch = unknown(store)
    before = store.get_request(old.id)
    before_dispatch = store.get_dispatch(dispatch.id)
    with pytest.raises(GenerationSessionOccupied):
        create(store)
    assert create(store, "old").id == old.id
    close(store, dispatch)
    close(store, dispatch)
    reopened = GenerationStore(path, writer_lock=generation_writer_lock(path))
    assert reopened.get_request(old.id) == before
    assert reopened.get_dispatch(dispatch.id) == before_dispatch
    assert (
        len(
            [
                event
                for event in reopened.events(old.id)
                if event["event_type"] == "provider_execution_closed"
            ]
        )
        == 1
    )
    assert reopened.execution_closure(old.id)["provider_event_digest"] == EXACT
    assert reopened.request_payload(old.id)["messages"][-1]["content"] == "Keep exact input."
    fresh = create(reopened)
    assert fresh.id != old.id
    assert len(reopened.list_dispatches(old.id)) == 1
    with pytest.raises(GenerationTransitionError, match="remain unknown"):
        reopened.record_candidate(
            dispatch.id, response_digest=digest("late"), evidence_ref="fixture"
        )
    with pytest.raises(GenerationTransitionError, match="remain unknown"):
        reopened.settle_unknown_dispatch(
            old.id,
            dispatch.id,
            "no guess",
            disposition="operator_settlement",
            ground="operator_attested_no_send",
        )
    assert reopened.get_request(old.id).status is LogicalStatus.UNKNOWN


@pytest.mark.parametrize("invalid", ["provider", "digest", "bytes", "candidate_first"])
def test_invalid_or_contradictory_closure_cannot_release_admission(tmp_path, invalid):
    store = GenerationStore(
        tmp_path / "generation.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "generation.sqlite"),
    )
    old, dispatch = unknown(store)
    if invalid == "candidate_first":
        store.record_candidate(
            dispatch.id, response_digest=digest("candidate"), evidence_ref="fixture"
        )
    with pytest.raises(GenerationTransitionError):
        store.record_execution_closure(
            dispatch.id,
            provider_dispatch=digest("substitute") if invalid == "provider" else PROVIDER,
            exact_event_stream=digest("wrong") if invalid == "digest" else EXACT,
            event_stream=b"wrong" if invalid == "bytes" else BODY,
        )
    assert store.execution_closure(old.id) is None
    with pytest.raises(GenerationSessionOccupied):
        create(store)


@pytest.mark.parametrize(
    "corrupt", ["event_digest", "provider_dispatch", "request_digest", "event_bytes", "json"]
)
def test_corrupted_retained_proof_fails_closed_after_restart(tmp_path, corrupt):
    path = tmp_path / "generation.sqlite"
    store = GenerationStore(path, writer_lock=generation_writer_lock(path))
    old, dispatch = unknown(store)
    close(store, dispatch)
    with sqlite3.connect(path) as connection:
        detail = json.loads(
            connection.execute(
                "SELECT detail_json FROM generation_event WHERE event_type='provider_execution_closed'"
            ).fetchone()[0]
        )
        field = {
            "event_digest": "provider_event_digest",
            "provider_dispatch": "provider_dispatch",
            "request_digest": "request_digest",
            "event_bytes": "event_stream_base64",
        }.get(corrupt)
        if field:
            detail[field] = "corrupt"
        encoded = "[invalid" if corrupt == "json" else canonical(detail).decode()
        connection.execute(
            "UPDATE generation_event SET detail_json=? WHERE event_type='provider_execution_closed'",
            (encoded,),
        )
    reopened = GenerationStore(path, writer_lock=generation_writer_lock(path))
    assert reopened.execution_closure(old.id) is None
    with pytest.raises(GenerationSessionOccupied):
        create(reopened)
    assert reopened.get_request(old.id).status is LogicalStatus.UNKNOWN


@pytest.mark.parametrize("old_closed", [False, True])
def test_two_independent_writers_admit_at_most_one_competing_conversation(tmp_path, old_closed):
    path = tmp_path / "generation.sqlite"
    store = GenerationStore(path, writer_lock=generation_writer_lock(path))
    if old_closed:
        _, dispatch = unknown(store)
        close(store, dispatch)
    writers = [
        GenerationStore(path, writer_lock=generation_writer_lock(path)),
        GenerationStore(path, writer_lock=generation_writer_lock(path)),
    ]
    barrier = threading.Barrier(2)

    def admit(index):
        barrier.wait(timeout=3)
        try:
            return create(writers[index], f"writer-{index}").id
        except GenerationSessionOccupied:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(admit, range(2)))
    assert sum(value is not None for value in outcomes) == 1
    assert len(store.list_requests()) == (2 if old_closed else 1)


def test_concurrent_candidate_and_closure_have_exclusive_durable_outcomes(tmp_path):
    path = tmp_path / "generation.sqlite"
    store = GenerationStore(path, writer_lock=generation_writer_lock(path))
    old, dispatch = unknown(store)
    writers = [
        GenerationStore(path, writer_lock=generation_writer_lock(path)),
        GenerationStore(path, writer_lock=generation_writer_lock(path)),
    ]
    barrier = threading.Barrier(2)

    def transition(index):
        barrier.wait(timeout=3)
        try:
            if index == 0:
                close(writers[index], dispatch)
            else:
                writers[index].record_candidate(
                    dispatch.id, response_digest=digest("candidate"), evidence_ref="fixture"
                )
            return True
        except GenerationTransitionError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(transition, range(2)))
    assert sum(outcomes) == 1
    reopened = GenerationStore(path, writer_lock=generation_writer_lock(path))
    if outcomes[0]:
        assert reopened.get_request(old.id).status is LogicalStatus.UNKNOWN
        assert reopened.execution_closure(old.id) is not None
        assert create(reopened, "new").id != old.id
    else:
        assert reopened.get_request(old.id).status is LogicalStatus.CANDIDATE
        assert reopened.execution_closure(old.id) is None
        with pytest.raises(GenerationSessionOccupied):
            create(reopened)


def test_maintenance_keeps_its_existing_exact_identity_and_admission_scope(tmp_path):
    store = GenerationStore(
        tmp_path / "generation.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "generation.sqlite"),
    )
    maintenance = create(store, "summary", purpose="context-maintenance")
    conversation = create(store, "conversation")
    assert create(store, "summary", purpose="context-maintenance").id == maintenance.id
    assert conversation.id != maintenance.id
    with pytest.raises(GenerationSessionOccupied):
        create(store, "competing")


def test_qualified_failed_request_retains_admission_until_authorized_fallback_exhausted(tmp_path):
    store = GenerationStore(
        tmp_path / "generation.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "generation.sqlite"),
    )
    old = create(store, "with-fallback", fallbacks=[{"model": "model-b", "route": "route-b"}])
    primary = store.reserve_dispatch(old.id)
    store.mark_executing(primary.id, PROVIDER)
    store.mark_failed(primary.id, "qualified terminal provider refusal")
    with pytest.raises(GenerationSessionOccupied):
        create(store, "fresh")
    fallback = store.reserve_fallback(old.id)
    assert fallback.ordinal == 1
    store.mark_executing(fallback.id, digest("fallback-provider"))
    store.mark_failed(fallback.id, "qualified fallback refusal")
    assert create(store, "fresh").id != old.id


def test_atomic_failed_fallback_and_new_input_race_preserves_owed_owner(tmp_path):
    path = tmp_path / "generation.sqlite"
    store = GenerationStore(path, writer_lock=generation_writer_lock(path))
    old = create(store, "with-fallback", fallbacks=[{"model": "model-b", "route": "route-b"}])
    primary = store.reserve_dispatch(old.id)
    store.mark_failed(primary.id, "qualified pre-send refusal")
    writers = [
        GenerationStore(path, writer_lock=generation_writer_lock(path)),
        GenerationStore(path, writer_lock=generation_writer_lock(path)),
    ]
    barrier = threading.Barrier(2)

    def fallback():
        barrier.wait(timeout=3)
        return writers[0].reserve_fallback(old.id)

    def new_input():
        barrier.wait(timeout=3)
        with pytest.raises(GenerationSessionOccupied):
            create(writers[1], "fresh")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(fallback)
        second = pool.submit(new_input)
        assert first.result(timeout=3).ordinal == 1
        second.result(timeout=3)
    assert len(store.list_requests()) == 1
    assert len(store.list_dispatches(old.id)) == 2


def test_legacy_queued_rows_reservation_race_has_one_oldest_session_owner(tmp_path):
    path = tmp_path / "generation.sqlite"
    store = GenerationStore(path, writer_lock=generation_writer_lock(path))
    first = create(store, "legacy-first")
    # Reconstruct the formerly supported queue using a named local substitution
    # fixture; ordinary create_request now correctly refuses this state.
    second = create(store, "legacy-second", purpose="synthetic")
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE logical_request SET purpose='conversation' WHERE id=?", (second.id,)
        )
    writers = [
        GenerationStore(path, writer_lock=generation_writer_lock(path)),
        GenerationStore(path, writer_lock=generation_writer_lock(path)),
    ]
    barrier = threading.Barrier(2)

    def reserve(index):
        barrier.wait(timeout=3)
        try:
            return writers[index].reserve_dispatch([first, second][index].id)
        except GenerationSessionOccupied:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(reserve, range(2)))
    assert outcomes[0] is not None and outcomes[1] is None
    assert len(store.list_dispatches(first.id)) == 1
    assert store.list_dispatches(second.id) == []


@pytest.mark.parametrize("substitute", [False, True])
def test_executor_binds_verified_receipt_to_its_durable_transaction(
    tmp_path, monkeypatch, substitute
):
    store, request, plan, dispatch = fixture(tmp_path)
    provider = FakeDurableProvider()
    proof = VerifiedProviderExecutionClosure(
        digest("substituted") if substitute else provider.dispatch, EXACT, BODY
    )

    def interrupted(*_args, **_kwargs):
        error = ProviderOutcomeUnknown("opaque reason")
        error.execution_closure = proof
        raise error

    monkeypatch.setattr(provider, "execute", interrupted)
    executor = GenerationExecutor(
        plan,
        provider=provider,
        evidence_writer=lambda *_a, **_k: pytest.fail("no candidate"),
        writer_lock=generation_writer_lock(plan.generation_store),
    )
    if substitute:
        with pytest.raises(ExecutorError, match="substituted"):
            executor.execute(dispatch)
        assert store.execution_closure(request.id) is None
    else:
        assert executor.execute(dispatch).outcome == "indeterminate"
        assert store.execution_closure(request.id) is not None
    assert store.get_request(request.id).status is LogicalStatus.UNKNOWN


def test_exception_prose_and_diagnostics_cannot_claim_closure(tmp_path, monkeypatch):
    store, request, plan, dispatch = fixture(tmp_path)
    provider = FakeDurableProvider()

    def unknown_result(*_args, **_kwargs):
        raise ProviderOutcomeUnknown(
            "provider transport ended without complete response: body",
            provider_diagnostics={
                "execution_terminal": True,
                "provider_dispatch": provider.dispatch,
                "provider_event_digest": EXACT,
            },
        )

    monkeypatch.setattr(provider, "execute", unknown_result)
    executor = GenerationExecutor(
        plan,
        provider=provider,
        evidence_writer=lambda *_a, **_k: pytest.fail("no candidate"),
        writer_lock=generation_writer_lock(plan.generation_store),
    )
    assert executor.execute(dispatch).outcome == "indeterminate"
    assert store.execution_closure(request.id) is None
    with pytest.raises(GenerationSessionOccupied):
        create(store)


@pytest.mark.parametrize("receipt", ["body", "malformed_json"])
def test_retired_model_alias_cannot_hide_exact_available_local_closure(
    tmp_path, monkeypatch, receipt
):
    gateway = _gateway(tmp_path)
    event = native_incomplete_event(receipt)
    exact = "sha256:" + hashlib.sha256(event).hexdigest()
    monkeypatch.setattr(
        gateway,
        "_invoke",
        lambda *_a, **_k: {
            "status": "ok",
            "response": {
                "kind": "inference",
                "dispatch": PROVIDER,
                "exact_event_stream": exact,
                "event_stream": base64.b64encode(event).decode(),
            },
        },
    )
    with pytest.raises(ProviderOutcomeUnknown) as caught:
        gateway.fetch(PROVIDER, selected_model="retired-model-alias")
    assert caught.value.execution_closure == VerifiedProviderExecutionClosure(
        PROVIDER, exact, event
    )
    assert caught.value.provider_diagnostics["configuration_status"] == "model_unavailable"
    assert "configured_model_id" not in caught.value.provider_diagnostics
    assert "protocol" not in caught.value.provider_diagnostics


def test_executor_restart_reconciles_retired_alias_body_without_provider_redispatch(
    tmp_path, monkeypatch
):
    store, request, plan, dispatch = fixture(tmp_path)
    provider = FakeDurableProvider()
    provider.fail_execute = True
    gateway = _gateway(tmp_path)
    monkeypatch.setattr(
        gateway,
        "_invoke",
        lambda *_a, **_k: {
            "status": "ok",
            "response": {
                "kind": "inference",
                "dispatch": provider.dispatch,
                "exact_event_stream": EXACT,
                "event_stream": base64.b64encode(BODY).decode(),
            },
        },
    )
    # Frozen model-a is intentionally absent from the current writer catalog.
    monkeypatch.setattr(provider, "fetch", gateway.fetch)
    executor = GenerationExecutor(
        plan,
        provider=provider,
        evidence_writer=lambda *_a, **_k: pytest.fail("no candidate"),
        writer_lock=generation_writer_lock(plan.generation_store),
    )
    assert executor.execute(dispatch).outcome == "indeterminate"
    before = store.get_request(request.id)
    restarted = GenerationExecutor(
        plan,
        provider=provider,
        evidence_writer=lambda *_a, **_k: pytest.fail("no candidate"),
        writer_lock=generation_writer_lock(plan.generation_store),
    )
    recovered = restarted.reconcile(dispatch)
    assert recovered.outcome == "indeterminate"
    assert store.get_request(request.id) == before
    assert store.execution_closure(request.id) is not None
    assert create(store, "fresh").id != request.id
    assert provider.execute_calls == 1
    assert len(store.list_dispatches(request.id)) == 1
    assert store.request_payload(request.id)["messages"][-1]["content"] == "Write"
    assert restarted.execute(dispatch) == recovered
    assert provider.execute_calls == 1


@pytest.mark.parametrize("crash_after_proof", [False, True])
def test_closed_execution_seals_exact_attempt_and_recovers_proof_finish_gap(
    tmp_path, monkeypatch, crash_after_proof
):
    store, request, plan, dispatch = fixture(tmp_path)
    provider = FakeDurableProvider()
    gateway = _gateway(tmp_path)
    sends = 0
    fetches = 0
    monkeypatch.setattr(
        gateway,
        "_invoke",
        lambda *_a, **_k: {
            "status": "ok",
            "response": {
                "kind": "inference",
                "dispatch": provider.dispatch,
                "exact_event_stream": EXACT,
                "event_stream": base64.b64encode(BODY).decode(),
            },
        },
    )

    def interrupted(transaction, *, selected_model):
        nonlocal sends
        sends += 1
        return gateway.fetch(transaction["dispatch"], selected_model=selected_model)

    def fetch(*_a, **_k):
        nonlocal fetches
        fetches += 1
        pytest.fail("closed local execution must not fetch native custody again")

    monkeypatch.setattr(provider, "execute", interrupted)
    monkeypatch.setattr(provider, "fetch", fetch)
    executor = GenerationExecutor(
        plan,
        provider=provider,
        evidence_writer=lambda *_a, **_k: pytest.fail("no candidate"),
        writer_lock=generation_writer_lock(plan.generation_store),
    )

    class ProcessLoss(BaseException):
        pass

    if crash_after_proof:
        monkeypatch.setattr(
            executor.attempts, "finish", lambda *_a, **_k: (_ for _ in ()).throw(ProcessLoss())
        )
        with pytest.raises(ProcessLoss):
            executor.execute(dispatch)
        assert executor.attempts.state(dispatch.attempt) is AttemptState.EXECUTING
        assert store.execution_closure(request.id) is not None
        assert ExecutorAttemptStore.unsealed_provider_dispatches(
            plan.attempt_store, provider.dispatch
        ) == [dispatch]
    else:
        original = executor.execute(dispatch)
        assert executor.attempts.state(dispatch.attempt) is AttemptState.INDETERMINATE
    before = store.get_request(request.id)
    before_dispatch = store.list_dispatches(request.id)
    restarted = GenerationExecutor(
        plan,
        provider=provider,
        evidence_writer=lambda *_a, **_k: pytest.fail("no candidate"),
        writer_lock=generation_writer_lock(plan.generation_store),
    )
    outcome = restarted.reconcile(dispatch)
    if not crash_after_proof:
        assert outcome == original
    assert outcome.outcome == "indeterminate"
    assert restarted.attempts.state(dispatch.attempt) is AttemptState.INDETERMINATE
    assert (
        ExecutorAttemptStore.unsealed_provider_dispatches(plan.attempt_store, provider.dispatch)
        == []
    )
    assert restarted.reconcile(dispatch) == restarted.execute(dispatch) == outcome
    assert sends == 1 and fetches == 0
    assert store.get_request(request.id) == before
    assert store.list_dispatches(request.id) == before_dispatch
    assert store.get_request(request.id).status is LogicalStatus.UNKNOWN
    assert create(store, "fresh-after-seal").id != request.id


def test_local_bookkeeping_lookup_never_creates_missing_journal(tmp_path):
    path = tmp_path / "never-created.sqlite"
    assert ExecutorAttemptStore.unsealed_provider_dispatches(path, PROVIDER) == []
    assert not path.exists()


def test_local_seal_refuses_absent_proof_even_with_exact_executing_attempt(tmp_path):
    store, request, plan, dispatch = fixture(tmp_path)
    provider = FakeDurableProvider()
    provider.fail_execute = True
    executor = GenerationExecutor(
        plan,
        provider=provider,
        evidence_writer=lambda *_a, **_k: pytest.fail("no candidate"),
        writer_lock=generation_writer_lock(plan.generation_store),
    )
    original = executor.execute(dispatch)
    assert ExecutorAttemptStore.unsealed_provider_dispatches(
        plan.attempt_store, provider.dispatch
    ) == [dispatch]
    with pytest.raises(ExecutorError, match="no retained verified closure"):
        executor.seal_closed_execution(dispatch)
    assert executor.attempts.state(dispatch.attempt) is AttemptState.EXECUTING
    assert original.outcome == "indeterminate"
    assert store.get_request(request.id).status is LogicalStatus.UNKNOWN


@pytest.mark.parametrize(
    "substitute", ["transaction", "marker", "dispatch_digest", "duplicate_json", "ambiguous"]
)
def test_existing_unsealed_journal_lookup_refuses_substituted_or_ambiguous_custody(
    tmp_path, substitute
):
    _store, _request, plan, dispatch = fixture(tmp_path)
    provider = FakeDurableProvider()
    provider.fail_execute = True
    executor = GenerationExecutor(
        plan,
        provider=provider,
        evidence_writer=lambda *_a, **_k: pytest.fail("no candidate"),
        writer_lock=generation_writer_lock(plan.generation_store),
    )
    executor.execute(dispatch)
    with sqlite3.connect(plan.attempt_store) as connection:
        if substitute == "transaction":
            connection.execute(
                "UPDATE executor_attempt SET provider_transaction_json=?",
                (canonical({"dispatch": digest("different")}).decode(),),
            )
        elif substitute in {"marker", "dispatch_digest"}:
            connection.execute(
                f"UPDATE executor_attempt SET {substitute}=?", (digest("different"),)
            )
        elif substitute == "duplicate_json":
            raw = connection.execute("SELECT dispatch_json FROM executor_attempt").fetchone()[0]
            connection.execute(
                "UPDATE executor_attempt SET dispatch_json=?",
                ('{"attempt":"substitution",' + raw[1:],),
            )
        else:
            columns = [row[1] for row in connection.execute("PRAGMA table_info(executor_attempt)")]
            row = list(connection.execute("SELECT * FROM executor_attempt").fetchone())
            row[columns.index("attempt")] = digest("different")
            row[columns.index("marker")] = digest("different-marker")
            connection.execute(
                "INSERT INTO executor_attempt VALUES(" + ",".join("?" for _ in row) + ")", row
            )
    with pytest.raises(ExecutorError):
        ExecutorAttemptStore.unsealed_provider_dispatches(plan.attempt_store, provider.dispatch)


@pytest.mark.parametrize(
    "receipt", ["body", "malformed_json", "missing_choices", "length", "protocol_incomplete"]
)
def test_actual_http_projection_restart_and_atomic_active_refusal(
    product_client, monkeypatch, receipt, tmp_path
):
    client, adapter = product_client
    monkeypatch.setattr(adapter, "MARGINALIA_DURABLE_GENERATION_AVAILABLE", True)
    session = client.post("/sessions/", json={"title": "Closure", "model": "fiction-model"}).json()
    body = {
        "model": "fiction-model",
        "project_id": "default",
        "session_id": session["id"],
        "client_request_id": "unknown-old",
        "messages": [{"role": "user", "content": "Exact preserved input."}],
    }
    pending = client.post("/v1/chat/completions", json=body)
    assert pending.status_code == 202
    request_id = pending.json()["request_id"]
    store = adapter._get_generation_store("default")
    dispatch = store.list_dispatches(request_id)[0]
    store.mark_executing(dispatch.id, PROVIDER)
    store.mark_unknown(dispatch.id, "opaque reason")
    next_body = {
        **body,
        "client_request_id": "fresh-new",
        "messages": [{"role": "user", "content": "New ordinary input."}],
    }
    refused = client.post("/v1/chat/completions", json=next_body)
    assert refused.status_code == 409 and refused.json()["failure_type"] == "generation_in_progress"
    assert len(store.list_requests()) == 1
    projected = client.get("/v1/generations/" + request_id).json()
    assert projected["execution_terminal"] is projected["continuation_allowed"] is False
    assert projected["submitted_content"] == "Exact preserved input."
    event = native_incomplete_event(receipt)
    store.record_execution_closure(
        dispatch.id,
        provider_dispatch=PROVIDER,
        exact_event_stream="sha256:" + hashlib.sha256(event).hexdigest(),
        event_stream=event,
    )
    # Reconstruct the application-owned store; no in-memory proof or UI cache.
    adapter._generation_stores.clear()
    projected = client.get("/v1/generations/" + request_id).json()
    assert projected["outcome"] == "unknown"
    assert projected["execution_terminal"] is projected["continuation_allowed"] is True
    assert projected["project_id"] == "default" and projected["session_id"] == session["id"]
    assert (
        projected["interrupted_at"]
        and projected["request_created_at"] == store.get_request(request_id).created_at
    )
    assert projected["interruption_reason"] == (
        "provider_response_body_incomplete" if receipt == "body" else "provider_response_incomplete"
    )
    assert "PRIVATE_PARTIAL_TEXT" not in json.dumps(projected)
    replay = client.post("/v1/chat/completions", json=body)
    assert replay.status_code == 202 and replay.json()["request_id"] == request_id
    admitted = client.post("/v1/chat/completions", json=next_body)
    assert admitted.status_code == 202 and admitted.json()["request_id"] != request_id
    projected = client.get("/v1/generations/" + request_id).json()
    assert projected["execution_terminal"] is True and projected["continuation_allowed"] is False
    listed = client.get("/v1/generations", params={"session_id": session["id"]}).json()[
        "generations"
    ]
    assert any(item["request_id"] == request_id and item["execution_terminal"] for item in listed)
    assert adapter._get_session_store("default").get(session["id"]).messages == []
    # The old UNKNOWN admission hint is a current session snapshot. Completing
    # newer work must restore the hint without settling the older occurrence.
    from gov_webui.evidence_store import create_keyring
    from test_marginalia_product import _record_durable_candidate

    keyring = tmp_path / "secrets" / "evidence.json"
    create_keyring(keyring, key_id="test", key=b"k" * 32)
    monkeypatch.setattr(adapter, "MARGINALIA_EVIDENCE_KEY_FILE", str(keyring))
    before = store.get_request(request_id)
    _record_durable_candidate(
        adapter, admitted.json()["request_id"], keyring, "New authored response."
    )
    accepted = client.get("/v1/generations/" + admitted.json()["request_id"])
    assert accepted.status_code == 200 and accepted.json()["outcome"] == "authored"
    after = client.get("/v1/generations/" + request_id)
    assert after.status_code == 200
    assert after.json() == {**projected, "continuation_allowed": True}
    assert store.get_request(request_id) == before
    durable = client.get(f"/sessions/{session['id']}").json()
    assert [message["content"] for message in durable["messages"]] == [
        "New ordinary input.",
        "New authored response.",
    ]
    assert len(store.list_requests()) == 2
    assert len(store.list_dispatches(request_id)) == 1
