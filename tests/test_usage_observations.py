"""Source-bound optional economics, durable replay and incomplete-data coverage."""

from writer_fixtures import generation_writer_lock

from pathlib import Path
from gov_webui.writer_lock import WriterLock

import base64
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import hashlib
import json
from types import SimpleNamespace

import pytest

from gov_webui.ag_provider_gateway import AgProviderGateway
from gov_webui.evidence_store import EncryptedEvidenceStore, create_keyring
from gov_webui.generation_acceptance import AcceptanceStatus, accept_candidate
from gov_webui.generation_outcome import AuthoredGeneration, classify_daemon_result
from gov_webui.generation_store import GenerationStore
from gov_webui.model_providers import ConfiguredModel
from gov_webui.project_state import canon_fingerprint, guidance_fingerprint
from gov_webui.session_store import SessionStore
from gov_webui.usage_observations import RAW_LIMIT_BYTES, accounting_basis, numeric_projection
from gov_webui.usage_observations import capture_provider_usage, validated_observation
from gov_webui.usage_summary import summarize_attempts
from test_marginalia_product import product_client as _product_client

product_client = _product_client


def model(**kwargs):
    return replace(
        ConfiguredModel(
            id="writer",
            label="Writer",
            provider_id="route",
            model_id="upstream-writer",
            protocol="openai-compatible",
            base_url="https://openrouter.ai/api/v1",
            api_key_env="FIXTURE_ONLY",
            connect_timeout_seconds=1,
            read_timeout_seconds=5,
            timeout_seconds=5,
            input_cost_per_million_usd=1,
            output_cost_per_million_usd=2,
        ),
        **kwargs,
    )


def response(selected, usage):
    body = {
        "model": selected.model_id,
        "choices": [{"message": {"content": "Ada reached the harbor."}, "finish_reason": "stop"}],
    }
    if usage is not None:
        body["usage"] = usage
    event = json.dumps(
        {
            "event": "http_response",
            "status": 200,
            "protocol_terminal": True,
            "headers": {},
            "body": base64.b64encode(json.dumps(body).encode()).decode(),
        }
    ).encode()
    gateway = AgProviderGateway.__new__(AgProviderGateway)
    gateway.catalog = SimpleNamespace(resolve=lambda _: selected)
    gateway._invoke = lambda *_a, **_k: {
        "status": "ok",
        "response": {
            "kind": "inference",
            "dispatch": "sha256:" + "d" * 64,
            "exact_event_stream": "sha256:" + hashlib.sha256(event).hexdigest(),
            "event_stream": base64.b64encode(event).decode(),
        },
    }
    return gateway.fetch("sha256:" + "d" * 64, selected_model=selected.id)


def candidate(tmp_path, payload, selected, *, project_id="project", purpose="conversation"):
    context = tmp_path / "context"
    sessions = SessionStore(
        context / "sessions", writer_lock=generation_writer_lock(context / "sessions", create=True)
    )
    session = sessions.create("ctx", model=selected.id)
    store = GenerationStore(
        context / "marginalia/generation.sqlite",
        writer_lock=generation_writer_lock(context / "marginalia/generation.sqlite"),
    )
    request = store.create_request(
        client_request_id="client",
        project_id=project_id,
        session_id=session.id,
        purpose=purpose,
        expected_revision=session.revision,
        canon_fingerprint=canon_fingerprint(context),
        guidance_fingerprint=guidance_fingerprint(context),
        original_model=selected.id,
        original_route=selected.provider_id,
        request={
            "context_id": "ctx",
            "model": selected.id,
            "messages": [{"role": "user", "content": "Continue."}],
        },
    ).request
    dispatch = store.reserve_dispatch(request.id)
    store.record_usage_basis(dispatch.id, accounting_basis(selected))
    store.mark_executing(dispatch.id, "sha256:" + "d" * 64)
    key = tmp_path / "keyring.json"
    create_keyring(key, key_id="fixture", key=b"k" * 32)
    evidence = EncryptedEvidenceStore(
        context / "evidence", key, writer_lock=generation_writer_lock(context / "evidence")
    )
    held = evidence.write(
        payload, logical_request_id=request.id, dispatch_id=dispatch.id, docket_attempt="fixture"
    )
    result = store.record_candidate(
        dispatch.id, response_digest=held.response_digest, evidence_ref=held.reference
    )
    return context, sessions, session, store, evidence, result


def test_raw_observation_is_stable_when_configured_rates_change():
    usage = {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "cost": 0.1,
        "completion_tokens_details": {"reasoning_tokens": 3},
        "prompt_tokens_details": {"cached_tokens": 8, "cache_write_tokens": 1},
        "cost_details": {"upstream_inference_cost": 0.07},
        "future_field": {"value": 7},
    }
    first = response(model(), usage)
    second = response(model(input_cost_per_million_usd=999), usage)
    assert first == second  # Re-fetch must not change the native ACK response digest.
    observation = first["usage_observation"]
    assert observation["raw_usage"] == usage
    facts = numeric_projection(observation, accounting_basis(model()))
    assert facts["reported_cost_usd"] == 0.1
    assert facts["upstream_inference_cost_usd"] == 0.07
    assert facts["cached_tokens"] == 8 and facts["cache_write_tokens"] == 1
    assert facts["reasoning_tokens"] == 3
    assert facts["estimated_cost_usd"] == 0.00002


def test_explicit_zero_is_not_missing_and_compatible_endpoint_does_not_imply_usd():
    zero = response(
        model(), {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost": 0}
    )
    facts = numeric_projection(zero["usage_observation"], accounting_basis(model()))
    assert facts["prompt_tokens"] == 0 and facts["reported_cost_usd"] == 0
    missing = response(model(), None)
    facts = numeric_projection(missing["usage_observation"], accounting_basis(model()))
    assert facts["prompt_tokens"] is None and facts["reported_cost_usd"] is None
    other = model(base_url="https://compatible.invalid/v1")
    facts = numeric_projection(
        response(other, {"cost": 3})["usage_observation"], accounting_basis(other)
    )
    assert facts["reported_cost"] == 3 and facts["reported_cost_usd"] is None


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, True, "0.01", 10**400])
def test_optional_invalid_money_does_not_fail_authored_generation(bad):
    payload = response(model(), {"prompt_tokens": 1, "completion_tokens": 2, "cost": bad})
    assert isinstance(classify_daemon_result(payload, "writer"), AuthoredGeneration)
    assert numeric_projection(payload["usage_observation"])["reported_cost"] is None
    json.dumps(payload, allow_nan=False)


def test_oversized_raw_metadata_is_explicitly_omitted_without_losing_numeric_observation():
    payload = response(
        model(),
        {"prompt_tokens": 1, "completion_tokens": 2, "cost": 0.1, "note": "x" * RAW_LIMIT_BYTES},
    )
    observation = payload["usage_observation"]
    assert observation["raw_status"] == "omitted_size" and observation["raw_usage"] is None
    assert observation["raw_usage_sha256"] is None
    assert numeric_projection(observation, accounting_basis(model()))["reported_cost_usd"] == 0.1


def test_candidate_custody_acceptance_and_replay_keep_original_observations_and_basis(tmp_path):
    selected = model()
    payload = response(
        selected, {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.1}
    )
    context, sessions, session, store, evidence, held = candidate(tmp_path, payload, selected)
    store.record_usage_basis(
        held.dispatch_id, accounting_basis(replace(selected, input_cost_per_million_usd=999))
    )
    assert store.usage_basis(held.dispatch_id)["input_cost_per_million_usd"] == 1
    altered = deepcopy(payload)
    altered["usage_observation"]["reported"]["cost"] = 99
    store.record_usage_observation(held.id, altered)
    assert store.usage_attempts("project")[0]["projection"] is None
    result = accept_candidate(
        generation_store=store,
        evidence_store=evidence,
        session_store=sessions,
        context_root=context,
        project_id="project",
        candidate_id=held.id,
    )
    assert result.status is AcceptanceStatus.ACCEPTED
    assistant = sessions.get(session.id).messages[-1]
    assert assistant.accounting["reported_cost_usd"] == 0.1
    assert assistant.accounting["estimated_cost_usd"] == 0.00002
    assert assistant.accounting["usage_observation"]["raw_usage"]["cost"] == 0.1
    original = assistant.to_dict()
    replay = accept_candidate(
        generation_store=store,
        evidence_store=evidence,
        session_store=sessions,
        context_root=context,
        project_id="project",
        candidate_id=held.id,
    )
    assert replay.status is AcceptanceStatus.ALREADY_ACCEPTED
    assert sessions.get(session.id).messages[-1].to_dict() == original
    summary = summarize_attempts(store.usage_attempts("project"))
    assert summary["totals"]["attempts"] == 1
    assert Decimal(summary["totals"]["reported_account_cost_usd"]["amount"]) == Decimal("0.1")
    assert store.usage_attempts("other-project") == []


def test_project_summary_has_coverage_and_does_not_add_estimates_to_reported_charges():
    def row(n, cost):
        return {
            "id": str(n),
            "provider_execution_id": "sha256:" + str(n) * 64,
            "response_digest": str(n),
            "actual_route": "route",
            "actual_model": "writer",
            "purpose": "context-maintenance",
            "logical_status": "accepted",
            "projection": {
                "raw_status": "retained",
                "reported_cost_usd": cost,
                "estimated_cost_usd": 4,
                "upstream_inference_cost_usd": 8,
                "prompt_tokens": 10,
            },
        }

    rows = [row(1, 0.1), row(2, 0.2)]
    rows.append(deepcopy(rows[0]))
    unknown = row(3, None)
    unknown["projection"] = None
    rows.append(unknown)
    result = summarize_attempts(rows)
    assert result["duplicate_execution_records_excluded"] == 1
    assert result["totals"]["attempts"] == 3
    total = result["totals"]["reported_account_cost_usd"]
    assert Decimal(total["amount"]) == Decimal("0.3") and total["records_without_value"] == 1
    assert Decimal(result["totals"]["configured_estimate_usd"]["amount"]) == Decimal(8)
    assert result["groups"][0]["purpose"] == "context-maintenance"
    conflict = deepcopy(rows[0])
    conflict["projection"]["reported_cost_usd"] = 9
    assert (
        summarize_attempts([rows[0], conflict])["totals"]["reported_account_cost_usd"]["amount"]
        is None
    )


def test_reporting_without_an_existing_store_creates_nothing(tmp_path):
    absent = tmp_path / "absent/generation.sqlite"
    assert GenerationStore.read_usage_attempts(absent, "project") == []
    assert not absent.parent.exists()


def test_usage_api_checks_session_project_binding_and_is_read_only(product_client):
    client, adapter = product_client
    workspace = client.post("/v1/workspaces", json={"name": "Usage fixture"}).json()
    project = workspace["default_project"]
    session = client.post(
        "/sessions/", json={"project_id": project["id"], "model": "writer"}
    ).json()
    store = adapter._get_generation_store(project["id"])
    before = store.settings(project["id"])
    result = client.get(
        "/v1/usage", params={"project_id": project["id"], "session_id": session["id"]}
    )
    assert result.status_code == 200 and result.json()["totals"]["attempts"] == 0
    assert store.settings(project["id"]) == before
    other = client.post(
        "/v1/projects", json={"workspace_id": workspace["id"], "name": "Other"}
    ).json()
    assert (
        client.get(
            "/v1/usage", params={"project_id": other["id"], "session_id": session["id"]}
        ).status_code
        == 404
    )


def test_tool_estimate_and_explicit_other_currency_remain_separate_from_usd_charge():
    selected = model(protocol="existing-command", command=SimpleNamespace(adapter="claude-code"))
    observed = capture_provider_usage(
        selected,
        json.dumps(
            {
                "type": "result",
                "usage": {"input_tokens": 4, "output_tokens": 2},
                "total_cost_usd": 0.03,
            }
        ),
        {},
    )
    facts = numeric_projection(validated_observation(observed), accounting_basis(selected))
    assert facts["tool_reported_estimate_usd"] == 0.03
    assert facts["reported_cost_usd"] is None
    assert observed["raw_cost_fields"] == {"total_cost_usd": 0.03}
    other_currency = response(model(), {"cost": 0.2, "currency": "EUR"})
    facts = numeric_projection(other_currency["usage_observation"], accounting_basis(model()))
    assert facts["reported_cost"] == 0.2 and facts["reported_cost_usd"] is None
    malformed = deepcopy(observed)
    malformed.update(
        protocol={}, raw_status={}, raw_cost_fields=None, raw_cost_fields_status="retained"
    )
    safe = validated_observation(malformed)
    assert safe["protocol"] == "unknown" and safe["raw_cost_fields_status"] == "missing"


def test_same_execution_missing_observation_merges_without_an_extra_charge():
    known = {
        "id": "one",
        "provider_execution_id": "sha256:" + "a" * 64,
        "response_digest": "response",
        "projection": {"reported_cost_usd": 0.1},
        "actual_route": "route",
        "actual_model": "model",
        "purpose": "conversation",
        "logical_status": "accepted",
    }
    missing = {**known, "id": "two", "response_digest": None, "projection": None}
    for rows in ([known, missing], [missing, known]):
        result = summarize_attempts(rows)
        assert result["conflicting_execution_records"] == 0
        assert result["totals"]["attempts"] == 1
        assert result["totals"]["reported_account_cost_usd"]["amount"] == "0.1"


def test_read_only_reporting_handles_pre_index_store_without_migration(tmp_path):
    import sqlite3

    payload = response(model(), {"prompt_tokens": 1, "completion_tokens": 2})
    _, _, _, store, _, _ = candidate(tmp_path, payload, model())
    with sqlite3.connect(store.path) as connection:
        connection.execute("DROP TABLE generation_usage")
    before = store.path.read_bytes()
    rows = GenerationStore.read_usage_attempts(store.path, "project")
    assert len(rows) == 1 and rows[0]["projection"] is None
    assert store.path.read_bytes() == before


def test_optional_index_failure_does_not_fail_execute_ack_or_recovery(tmp_path, monkeypatch):
    from test_generation_executor import FakeDurableProvider, _durable_executor

    provider = FakeDurableProvider()
    provider.fail_execute = True
    seen = []
    provider.accounting_basis = lambda selected: seen.append(selected) or {}
    store, request, dispatch, executor = _durable_executor(tmp_path, provider)

    def unavailable(*args):
        raise OSError("fixture unavailable")

    monkeypatch.setattr(executor.generations, "record_usage_basis", unavailable)
    monkeypatch.setattr(executor.generations, "record_usage_observation", unavailable)
    assert executor.execute(dispatch).outcome == "indeterminate"
    assert executor.reconcile(dispatch).outcome == "success"
    assert (provider.execute_calls, provider.fetch_calls, provider.ack_calls) == (1, 1, 1)
    assert seen == ["model-a"]  # Recovery never re-prices the same execution.


def test_fork_preserves_message_observation_but_does_not_charge_inherited_copy(product_client):
    from gov_webui.session_store import SessionMessage

    client, adapter = product_client
    parent = client.post(
        "/sessions/", json={"title": "Usage parent", "model": "writer", "project_id": "default"}
    ).json()
    sessions = adapter._get_session_store("default")
    store = adapter._get_generation_store("default")
    payload = response(
        model(),
        {
            "prompt_tokens": 4,
            "completion_tokens": 2,
            "cost": 0.1,
            "private": "private-raw-sentinel",
        },
    )
    message = SessionMessage.create(
        "assistant",
        "A synthetic passage.",
        usage=payload["usage"],
        usage_observation=payload["usage_observation"],
        usage_basis=accounting_basis(model()),
    )
    sessions.append_messages(parent["id"], [message])
    logical = store.create_request(
        client_request_id="fork-fixture",
        project_id="default",
        session_id=parent["id"],
        purpose="conversation",
        expected_revision=1,
        canon_fingerprint="fixture",
        guidance_fingerprint="fixture",
        original_model="writer",
        original_route="route",
        request={},
    ).request
    dispatch = store.reserve_dispatch(logical.id)
    store.record_usage_basis(dispatch.id, accounting_basis(model()))
    store.mark_executing(dispatch.id, "sha256:" + "f" * 64)
    held = store.record_candidate(
        dispatch.id,
        response_digest="sha256:"
        + hashlib.sha256(
            json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
            ).encode()
        ).hexdigest(),
        evidence_ref="fixture",
    )
    store.record_usage_observation(held.id, payload)
    fork = client.post(
        f"/sessions/{parent['id']}/fork", json={"title": "Usage child", "message_id": message.id}
    ).json()
    assert sessions.get(fork["id"]).messages[0].accounting == message.accounting
    total = client.get("/v1/usage", params={"project_id": "default"}).json()
    child = client.get(
        "/v1/usage", params={"project_id": "default", "session_id": fork["id"]}
    ).json()
    assert total["totals"]["attempts"] == 1
    assert total["totals"]["reported_account_cost_usd"]["amount"] == "0.1"
    assert child["totals"]["attempts"] == 0
    assert b"private-raw-sentinel" not in store.path.read_bytes()
