"""Regressions for Erin's two October 20 context incidents; synthetic source only."""

from writer_fixtures import generation_writer_lock

from pathlib import Path
from gov_webui.writer_lock import WriterLock

import base64
import json
from dataclasses import replace

import pytest

from gov_webui.context_summary import ContextPolicy, source_for, utc_now
from gov_webui.generation_executor import ExecutorError
from gov_webui.generation_store import GenerationStore
from gov_webui.session_store import SessionMessage
from test_ag_provider_gateway import _gateway
from test_context_budget import summary_for, session_with_pairs
from test_marginalia_product import (
    ProductWordCounter,
    _enable_test_budget,
    _seed_long_product_session,
    product_client as _product_client,
)


@pytest.fixture
def product_client(request):
    return request.getfixturevalue("_product_client")


@pytest.mark.asyncio
@pytest.mark.parametrize("covered, expected", [(12, "admit"), (6, "admit"), (2, "maintenance")])
async def test_local_window_uses_actual_capacity_not_growth_reserve(
    product_client, monkeypatch, covered, expected
):
    from gov_webui.adapter import ChatCompletionRequest, ChatMessage
    from gov_webui.context_summary import ContextMaintenanceRequired

    client, adapter = product_client
    session = _seed_long_product_session(client, adapter)
    sessions = adapter._get_session_store("default")
    sessions.append_messages(
        session.id, [SessionMessage.create(m.role, m.content) for m in session.messages]
    )
    session = sessions.get(session.id)
    store = _enable_test_budget(adapter, monkeypatch)
    # Same route arithmetic as the report: 24,576 - 12,288 - 2,048 = 10,240.
    store.save_policy(ContextPolicy(enabled=True, updated_at=utc_now()))
    summary = summary_for(session, session.messages[:covered])
    store.save(summary)
    model = replace(
        _gateway(adapter._get_context_summary_store("default").root).catalog.models[0],
        id="local",
        provider_id="local-route",
        model_id="local",
        label="Local",
        protocol="openai-compatible",
        context_window_tokens=24_576,
        provider_overhead_tokens=2_048,
        output_reserve_tokens=12_288,
        max_output_tokens=12_288,
    )
    scheduled = []
    monkeypatch.setattr(adapter, "_schedule_context_maintenance", lambda **kw: scheduled.append(kw))
    # The prompt fits with a derived summary. Adding the 3,413-token growth
    # reserve to the 6,000-token maximum summary wrongly makes it impossible.
    prompt = "remember " * 3_600
    fixed = [{"role": "system", "content": "bible " * 400}]
    request = ChatCompletionRequest(
        model=model.id,
        project_id="default",
        session_id=session.id,
        messages=[ChatMessage(role="user", content=prompt)],
    )
    call = adapter._bounded_session_messages(
        request=request,
        target=(adapter._get_session_store("default"), session, request.messages[-1]),
        fixed_messages=fixed,
        writing_model=model,
    )
    if expected == "maintenance":
        with pytest.raises(ContextMaintenanceRequired) as caught:
            await call
        assert scheduled[0]["required_covered_messages"] >= covered
        assert "in progress" in str(caught.value)
    else:
        messages, tokens = await call
        assert tokens == ProductWordCounter().count_messages(messages) <= 10_240
        assert messages[-1]["content"] == prompt
        assert messages[0] == fixed[0]
    assert adapter._get_session_store("default").get(session.id).to_dict() == session.to_dict()


def test_frozen_source_bound_maintenance_reaches_strict_provider_gateway(tmp_path, monkeypatch):
    gateway = _gateway(tmp_path)
    gateway.catalog = replace(
        gateway.catalog,
        models=(
            *gateway.catalog.models,
            replace(gateway.catalog.models[0], id="summary", purpose="context-maintenance"),
        ),
    )
    session = session_with_pairs(1, 20)
    payload = {
        "context_id": session.context_id,
        "model": "summary",
        "messages": [{"role": "user", "content": "Synthetic summary prompt."}],
        "maintenance_source": source_for(session, session.messages).model_dump(mode="json"),
    }
    store = GenerationStore(
        tmp_path / "generation.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "generation.sqlite"),
    )
    logical = store.create_request(
        client_request_id="maintenance",
        project_id="project",
        session_id=session.id,
        purpose="context-maintenance",
        expected_revision=session.revision,
        canon_fingerprint="canon",
        guidance_fingerprint="guidance",
        original_model="summary",
        original_route="provider-route",
        request=payload,
    ).request
    store.set_dispatch_enabled("project", True)
    dispatch = store.reserve_dispatch(logical.id)
    seen = []

    def invoke(command, request, **kw):
        seen.append(request)
        return {"dispatch": "sha256:" + "a" * 64}

    monkeypatch.setattr(gateway, "_invoke", invoke)
    gateway.prepare(
        store.dispatch_payload(dispatch.id),
        project_id="project",
        session_id=session.id,
        docket_attempt="attempt",
        docket_marker="marker",
        actual_route="provider-route",
    )
    body = json.loads(base64.b64decode(seen[0]["request_bytes"]))
    assert body["messages"] == payload["messages"]
    assert "maintenance_source" not in body
    assert store.request_payload(logical.id) == payload
    assert store.get_request(logical.id).request_digest == logical.request_digest
    # No relaxed arbitrary-field contract, or cross-session source substitution.
    for bad in [
        dict(payload, extra=True),
        dict(payload, maintenance_source={}),
        dict(payload, maintenance_source=dict(payload["maintenance_source"], session_id="other")),
    ]:
        with pytest.raises(ExecutorError):
            gateway.prepare(
                bad,
                project_id="project",
                session_id=session.id,
                docket_attempt="attempt",
                docket_marker="marker",
                actual_route="provider-route",
            )
    assert len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["shape-refusal", "unknown", "executed-failure", "other-refusal"])
async def test_only_qualified_legacy_shape_refusal_gets_one_successor(tmp_path, state):
    import asyncio
    from gov_webui.durable_internal_generation import (
        generate_internal,
        InternalGenerationError,
        InternalGenerationPending,
    )
    from gov_webui.evidence_store import EncryptedEvidenceStore, create_keyring
    from gov_webui.generation_store import LogicalStatus
    from gov_webui.session_store import SessionStore

    context = tmp_path / "context"
    sessions = SessionStore(
        context / "sessions", writer_lock=generation_writer_lock(context / "sessions", create=True)
    )
    session = sessions.create("ctx", model="summary")
    sessions.append_messages(session.id, [SessionMessage.create("user", "Synthetic source.")])
    session = sessions.get(session.id)
    generations = GenerationStore(
        context / "marginalia/generation.sqlite",
        writer_lock=generation_writer_lock(context / "marginalia/generation.sqlite"),
    )
    generations.set_dispatch_enabled("project", True)
    keyring = tmp_path / "keyring.json"
    create_keyring(keyring, key_id="fixture", key=b"k" * 32)
    evidence = EncryptedEvidenceStore(
        context / "evidence", keyring, writer_lock=generation_writer_lock(context / "evidence")
    )
    kwargs = dict(
        purpose="context-maintenance",
        project_id="project",
        context_id="ctx",
        context_root=context,
        session_id=session.id,
        session_store=sessions,
        generation_store=generations,
        evidence_store=evidence,
        messages=[{"role": "user", "content": "Summarize synthetic source."}],
        configured_model="summary",
        provider_id="provider",
        maintenance_source=source_for(session, session.messages),
        timeout_seconds=2,
        poll_seconds=0.01,
    )
    initial = asyncio.create_task(generate_internal(**kwargs))
    async with asyncio.timeout(2):
        while not generations.list_requests() or not generations.list_dispatches(
            generations.list_requests()[0].id
        ):
            await asyncio.sleep(0.01)
    original = generations.list_requests()[0]
    dispatch = generations.list_dispatches(original.id)[0]
    error = "frozen provider request does not have the exact v1 shape"
    if state == "unknown":
        generations.mark_unknown(dispatch.id, error)
    else:
        if state == "executed-failure":
            generations.mark_executing(dispatch.id, "provider-execution")
        generations.mark_failed(
            dispatch.id,
            error if state != "other-refusal" else "unavailable",
            failure_type="provider_unavailable",
        )
    with pytest.raises(InternalGenerationError):
        await initial
    historical = generations.get_request(original.id)
    before = sessions.get(session.id).to_dict()
    if state != "shape-refusal":
        expected = InternalGenerationPending if state == "unknown" else InternalGenerationError
        with pytest.raises(expected):
            await generate_internal(**kwargs)
        assert len(generations.list_requests()) == 1
        assert generations.get_request(original.id) == historical
        return
    successor = asyncio.create_task(generate_internal(**kwargs))
    try:
        async with asyncio.timeout(2):
            while len(generations.list_requests()) < 2:
                await asyncio.sleep(0.01)
        logical = next(r for r in generations.list_requests() if r.id != original.id)
        dispatched = generations.list_dispatches(logical.id)[0]
        assert original.id in logical.client_request_id
        generations.mark_executing(dispatched.id, "new-exact-execution")
        reference = evidence.write(
            {
                "outcome": "authored",
                "content": "A derived summary.",
                "model": "summary",
                "usage": {},
                "receipt": {"receipt_id": "fixture"},
            },
            logical_request_id=logical.id,
            dispatch_id=dispatched.id,
            docket_attempt="attempt",
        )
        candidate = generations.record_candidate(
            dispatched.id,
            response_digest=reference.response_digest,
            evidence_ref=reference.reference,
        )
        assert (await successor).candidate_id == candidate.id
        assert (await generate_internal(**kwargs)).candidate_id == candidate.id
        assert len(generations.list_requests()) == 2
        assert len(generations.list_dispatches(logical.id)) == 1
        assert generations.get_request(original.id) == historical
        assert historical.status is LogicalStatus.FAILED
        assert sessions.get(session.id).to_dict() == before
    finally:
        successor.cancel()
        await asyncio.gather(successor, return_exceptions=True)


def test_preparation_headroom_falls_back_without_changing_the_safety_budget():
    from gov_webui.context_budget import choose_maintenance_prefix, choose_summary_prefix
    from gov_webui.context_summary import ContextTooLarge
    from test_context_budget import WordCounter

    session = session_with_pairs(3)
    policy = ContextPolicy(
        enabled=True,
        updated_at=utc_now(),
        target_provider_input_tokens=8_000,
        provider_overhead_tokens=4_000,
        summary_max_tokens=1_000,
    )
    fixed = [{"role": "system", "content": "bible " * 2_000}]
    prefix = choose_maintenance_prefix(session, fixed, policy, WordCounter())
    assert prefix == choose_summary_prefix(
        session, fixed, "Continue the story.", policy, WordCounter()
    )
    with pytest.raises(ContextTooLarge):
        choose_maintenance_prefix(
            session, [{"role": "system", "content": "bible " * 4_000}], policy, WordCounter()
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("maintenance_input", [32_000, 4_000])
async def test_preparation_uses_its_own_route_window(tmp_path, maintenance_input):
    from gov_webui.context_maintenance import ContextMaintainer
    from gov_webui.context_summary import ContextSummaryStore, ContextTooLarge
    from test_context_budget import WordCounter
    from test_context_maintenance import result_for

    session = session_with_pairs(1, 5_500)
    writing = ContextPolicy(
        enabled=True,
        target_provider_input_tokens=12_288,
        provider_overhead_tokens=2_048,
        output_reserve_tokens=12_288,
        updated_at=utc_now(),
    )
    maintenance = writing.model_copy(
        update={
            "target_provider_input_tokens": maintenance_input + 4_000,
            "provider_overhead_tokens": 4_000,
        }
    )
    calls = []

    async def generate(messages, _model):
        calls.append(messages)
        return result_for(messages, len(calls))

    maintainer = ContextMaintainer(
        store=ContextSummaryStore(tmp_path, writer_lock=generation_writer_lock(tmp_path)),
        policy=writing,
        counter=WordCounter(),
        configured_model="summary",
        provider_id="provider",
        model_id="summary",
        generate=generate,
        generation_policy=maintenance,
        generation_counter=WordCounter(),
    )
    if maintenance_input == 4_000:
        with pytest.raises(ContextTooLarge, match="source prompt"):
            await maintainer.maintain(session, session.messages)
        assert calls == []
    else:
        summary = await maintainer.maintain(session, session.messages)
        assert len(summary.source.covered_message_ids) == 2
        assert len(calls) == 1
        assert WordCounter().count_messages(calls[0]) > writing.application_tokens
        assert WordCounter().count_messages(calls[0]) < maintenance_input
