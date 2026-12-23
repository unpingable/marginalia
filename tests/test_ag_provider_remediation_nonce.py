"""Remediation-only transaction identity; ordinary generation is byte-stable."""

import base64
import json

import pytest

from gov_webui.ag_provider_gateway import _canonical, _nonce
from gov_webui.generation_executor import ExecutorError
from test_ag_provider_gateway import _gateway


def capture(gateway, monkeypatch):
    calls = []

    def invoke(command, request, **kwargs):
        calls.append((command, request, kwargs))
        return {"dispatch": "sha256:" + "d" * 64}

    monkeypatch.setattr(gateway, "_invoke", invoke)
    monkeypatch.setattr("gov_webui.ag_provider_gateway.time.time", lambda: 1800000000.125)
    return calls


def prepare(
    gateway,
    *,
    durable_call_id=None,
    context="remediation:fixture",
    project="remediation:project",
    session="remediation:session",
):
    payload = {
        "context_id": context,
        "messages": [{"role": "user", "content": "Public fixture source only."}],
        "model": "writer",
    }
    return gateway.prepare(
        payload,
        project_id=project,
        session_id=session,
        docket_attempt="attempt",
        docket_marker="marker",
        actual_route="provider-route",
        durable_call_id=durable_call_id,
    )


def test_generation_default_prepare_preserves_exact_existing_protocol_bytes(tmp_path, monkeypatch):
    gateway = _gateway(tmp_path)
    calls = capture(gateway, monkeypatch)
    payload = {
        "context_id": "context",
        "messages": [{"role": "user", "content": "Write this."}],
        "model": "writer",
    }
    model, body, method = gateway._request(payload)
    gateway.prepare(
        payload,
        project_id="project",
        session_id="session",
        docket_attempt="attempt",
        docket_marker="marker",
        actual_route="provider-route",
    )
    expected = {
        "schema": "ag.providerctl.prepare-inference/v1",
        "project": "project",
        "session": "session",
        "session_nonce": _nonce("marginalia.provider-session/v1", "session"),
        "capability_nonce": _nonce("marginalia.provider-capability/v1", "attempt\0marker"),
        "not_before_unix_ms": 1799999940125,
        "expires_at_unix_ms": 1800003600125,
        "endpoint": model.provider_id,
        "model": model.model_id,
        "method": method,
        "sanitized_headers": {"content-type": "application/json"},
        "request_bytes": base64.b64encode(_canonical(body)).decode(),
    }
    assert _canonical(calls[0][1]) == _canonical(expected)
    assert calls[0][0] == "prepare" and calls[0][2] == {"timeout": 30}


def test_same_docket_distinct_durable_model_turns_are_domain_separated(tmp_path, monkeypatch):
    gateway = _gateway(tmp_path)
    calls = capture(gateway, monkeypatch)
    prepare(gateway, durable_call_id="sha256:" + "a" * 64)
    prepare(gateway, durable_call_id="sha256:" + "b" * 64)
    prepare(gateway, durable_call_id="sha256:" + "a" * 64)
    first, second, repeat = [c[1] for c in calls]
    assert first == repeat and first["capability_nonce"] != second["capability_nonce"]
    assert first["capability_nonce"] == _nonce(
        "marginalia.remediation-provider-capability/v1", "attempt\0marker\0sha256:" + "a" * 64
    )
    assert first["request_bytes"] == second["request_bytes"]
    assert first["session_nonce"] == second["session_nonce"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"durable_call_id": "abc"},
        {"durable_call_id": True},
        {"durable_call_id": "sha256:" + "a" * 64, "context": "ordinary"},
        {"durable_call_id": "sha256:" + "a" * 64, "project": "ordinary"},
        {"durable_call_id": "sha256:" + "a" * 64, "session": "ordinary"},
    ],
)
def test_durable_identity_cannot_extend_non_remediation_namespace(tmp_path, monkeypatch, kwargs):
    gateway = _gateway(tmp_path)
    calls = capture(gateway, monkeypatch)
    with pytest.raises(ExecutorError):
        prepare(gateway, **kwargs)
    assert not calls
