"""Synthetic HTTP context lifecycle; no live data or model request.

Runs the production ag-ng-only HTTP reservation path. The summary provider is
a deterministic local substitution fixture; no worker/provider execution is
claimed. All source preparation, scheduling, checkpoint and session stores are
real. ProductWordCounter deliberately makes the boundary reproducible.
"""

import asyncio
import json

import httpx
import pytest

from test_marginalia_product import (
    product_client as _product_client,
    _enable_test_budget,
    _MaintenanceOnlyCatalog,
)
from gov_webui.context_maintenance import SummaryModelResult
from gov_webui.context_summary import (
    ContextSummary,
    SummaryFact,
    SummaryGenerator,
    SummarySections,
    SummaryWork,
    source_for,
    utc_now,
)
from gov_webui.session_store import SessionMessage

product_client = _product_client


async def seed(client, adapter, monkeypatch):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=adapter.app), base_url="http://fixture"
    ) as http:
        created = (
            await http.post(
                "/sessions/",
                json={
                    "title": "Synthetic 104-message lifecycle",
                    "model": "fiction-model",
                    "project_id": "default",
                },
            )
        ).json()
    store = adapter._get_session_store("default")
    messages = [
        SessionMessage.create(
            "user" if index % 2 == 0 else "assistant",
            " ".join([f"fixture{index}"] * 120),
        )
        for index in range(104)
    ]
    assert store.append_messages(created["id"], messages)
    for index in range(47):
        assert store.update_title(created["id"], f"Synthetic lifecycle {index}")
    session = store.get(created["id"])
    assert session.revision == 48 and len(session.messages) == 104
    summaries = _enable_test_budget(adapter, monkeypatch)
    summaries.save(
        ContextSummary(
            source=source_for(session, session.messages[:102]),
            generator=SummaryGenerator(configured_model="claude-context-summary"),
            created_at=utc_now(),
            sections=SummarySections(
                narrative_recap=[
                    SummaryFact(
                        text=" ".join(["s"] * 1000),
                        evidence_message_ids=[session.messages[0].id],
                    )
                ]
            ),
        )
    )
    monkeypatch.setattr(adapter, "MARGINALIA_AG_NG_ONLY", True)
    monkeypatch.setattr(adapter, "MARGINALIA_DURABLE_GENERATION_AVAILABLE", True)
    monkeypatch.setattr(adapter, "_resolve_configured_model", lambda model: (model, None))
    monkeypatch.setattr(adapter, "_configured_provider_catalog", lambda: _MaintenanceOnlyCatalog())
    return store, summaries, session


def emit(label, **values):
    print(json.dumps({"witness": label, **values}, sort_keys=True), flush=True)


@pytest.mark.asyncio
async def test_required_context_idle_is_recoverable_on_demand(product_client, monkeypatch):
    client, adapter = product_client
    store, summaries, session = await seed(client, adapter, monkeypatch)
    original = session.to_dict()
    began, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def local_summary(**kwargs):
        payload = json.loads(kwargs["messages"][-1]["content"])
        first = payload[0]
        evidence_id = first.get("id") or first["source_message_ids"][0]
        calls.append(len(payload))
        began.set()
        await release.wait()
        return SummaryModelResult(
            content=SummarySections(
                narrative_recap=[
                    SummaryFact(
                        text="Synthetic history remains available.",
                        evidence_message_ids=[evidence_id],
                    )
                ]
            ).model_dump_json(),
            usage={},
            receipt_id="synthetic-summary",
        )

    monkeypatch.setattr(adapter, "_generate_context_summary", local_summary)
    assert not adapter._context_maintenance_tasks
    # Equal checkpoint/summary coverage is complete historical work, not an
    # interrupted attempt at the stronger requirement that has not occurred.
    summaries.save_work(
        SummaryWork(
            source=source_for(session, session.messages[:102]),
            generator_model="claude-context-summary",
            chunks=[],
            updated_at=utc_now(),
        )
    )
    assert adapter._reconcile_interrupted_maintenance() == []
    # Overflow the actual 4,000-token input budget, including the real
    # summary. A growth-reserve-only shortfall must remain usable now.
    prompt = " ".join(["next"] * 2800)
    body = {
        "model": "fiction-model",
        "project_id": "default",
        "session_id": session.id,
        "client_request_id": "synthetic-context-104",
        "messages": [
            *[{"role": m.role, "content": m.content} for m in session.messages],
            {"role": "user", "content": prompt},
        ],
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=adapter.app), base_url="http://fixture"
    ) as http:
        first = await http.post("/v1/chat/completions", json=body)
        assert first.status_code == 503, first.text
        assert first.json()["failure_type"] == "context_maintenance"
        await asyncio.wait_for(began.wait(), timeout=5)
        assert len(adapter._context_maintenance_tasks) == 1
        assert store.get(session.id).to_dict() == original
        second = await http.post("/v1/chat/completions", json=body)
        assert second.status_code == 503
        assert second.json()["failure_type"] == "context_maintenance"
        assert len(adapter._context_maintenance_tasks) == 1
        release.set()
        await asyncio.wait_for(asyncio.gather(*adapter._context_maintenance_tasks.values()), 5)
        await asyncio.sleep(0)
        assert not adapter._context_maintenance_tasks
        qualified = summaries.load(store.get(session.id))
        assert len(qualified.source.covered_message_ids) == 104
        third = await http.post("/v1/chat/completions", json=body)
        assert third.status_code == 202, third.text
        assert third.json()["outcome"] == "pending"
        # HTTP custody succeeds; a deterministic provider output was never
        # passed through the ordinary generation worker or accepted as prose.
        assert store.get(session.id).to_dict() == original
        request = adapter._get_generation_store("default").get_by_client_id(
            "default", body["client_request_id"]
        )
        assert request is not None
        assert (
            adapter._get_generation_store("default").request_payload(request.id)["messages"][-1][
                "content"
            ]
            == prompt
        )
        emit(
            "idle_on_demand",
            revision=48,
            messages=104,
            covered_before=102,
            required=104,
            http=[first.status_code, second.status_code, third.status_code],
            covered_after=104,
            local_summary_calls=len(calls),
            input_in_durable_custody=True,
            narrative_mutations=0,
            provider_execution_qualified=False,
        )


@pytest.mark.asyncio
async def test_restart_preserves_source_valid_required_coverage(product_client, monkeypatch):
    client, adapter = product_client
    store, summaries, session = await seed(client, adapter, monkeypatch)
    original = session.to_dict()
    summaries.save_work(
        SummaryWork(
            source=source_for(session, session.messages[:104]),
            generator_model="claude-context-summary",
            chunks=[],
            updated_at=utc_now(),
        )
    )
    calls = []

    async def local_summary(**kwargs):
        payload = json.loads(kwargs["messages"][-1]["content"])
        first = payload[0]
        evidence_id = first.get("id") or first["source_message_ids"][0]
        calls.append(len(payload))
        return SummaryModelResult(
            content=SummarySections(
                narrative_recap=[
                    SummaryFact(
                        text="Synthetic history remains available.",
                        evidence_message_ids=[evidence_id],
                    )
                ]
            ).model_dump_json(),
            usage={},
            receipt_id="synthetic-summary",
        )

    monkeypatch.setattr(adapter, "_generate_context_summary", local_summary)
    assert adapter._reconcile_interrupted_maintenance() == [session.id]
    await asyncio.wait_for(asyncio.gather(*adapter._context_maintenance_tasks.values()), 5)
    await asyncio.sleep(0)
    assert not adapter._context_maintenance_tasks and calls
    assert len(summaries.load(store.get(session.id)).source.covered_message_ids) == 104
    assert store.get(session.id).to_dict() == original
    emit(
        "restart_required_coverage_recovered",
        revision=48,
        messages=104,
        covered_before=102,
        covered_after=104,
        local_summary_calls=len(calls),
        narrative_mutations=0,
        active_tasks_after=0,
    )


@pytest.mark.asyncio
async def test_restart_refuses_checkpoint_for_changed_source(product_client, monkeypatch):
    client, adapter = product_client
    store, summaries, session = await seed(client, adapter, monkeypatch)
    invalid = source_for(session, session.messages[:104]).model_copy(
        update={"prefix_sha256": "0" * 64}
    )
    summaries.save_work(
        SummaryWork(
            source=invalid,
            generator_model="claude-context-summary",
            chunks=[],
            updated_at=utc_now(),
        )
    )
    scheduled = []
    monkeypatch.setattr(
        adapter, "_schedule_context_maintenance", lambda **kwargs: scheduled.append(kwargs)
    )
    assert adapter._reconcile_interrupted_maintenance() == []
    assert scheduled == []
    assert len(summaries.load(session).source.covered_message_ids) == 102
