# SPDX-License-Identifier: Apache-2.0
"""Original source IDs, branch provenance, exact excerpts and admission budget."""

import json
from dataclasses import replace

import pytest

from gov_webui.context_budget import build_generation_context, maintenance_lookahead_tokens
from gov_webui.context_retrieval import augment_with_original_passages
from gov_webui.context_summary import (
    ContextPolicy,
    ContextSummary,
    SummaryGenerator,
    SummarySections,
    SummaryFact,
    source_for,
    utc_now,
    message_prefix_hash,
)
from gov_webui.library_store import ConversationLifecycle
from gov_webui.session_store import ChatSession, SessionMessage
from test_context_budget import WordCounter
from test_marginalia_product import product_client as _product_client

product_client = _product_client


def fixture():
    gold = SessionMessage.create(
        "user", "Ada hid the copper key in the upper notch of the seven-sided tidewheel."
    )
    gold.id = "original-key-passage"
    messages = [
        gold,
        *[SessionMessage.create("assistant", "weather " * 850) for _ in range(7)],
        SessionMessage.create("user", "Rin waits beside the ferry."),
    ]
    session = ChatSession(
        id="active-branch",
        context_id="fixture",
        title="Synthetic branch",
        model="writer",
        revision=3,
        created_at=utc_now(),
        updated_at=utc_now(),
        message_count=len(messages),
        messages=messages,
    )
    summary = ContextSummary(
        source=source_for(session, messages[:-1]),
        generator=SummaryGenerator(configured_model="fixture"),
        created_at=utc_now(),
        sections=SummarySections(
            narrative_recap=[
                SummaryFact(
                    text="Ada reached the coast; Rin waits for a ferry.",
                    evidence_message_ids=[gold.id],
                )
            ]
        ),
    )
    lifecycle = ConversationLifecycle(
        session_id=session.id,
        project_id="project",
        parent_session_id="parent-branch",
        forked_at_message_id=messages[-2].id,
        created_at=utc_now(),
        updated_at=utc_now(),
    )
    policy = ContextPolicy(
        enabled=True,
        target_provider_input_tokens=8000,
        provider_overhead_tokens=4000,
        output_reserve_tokens=1000,
        summary_max_tokens=1000,
        summary_chunk_tokens=2000,
        updated_at=utc_now(),
    )
    query = "Where did Ada hide the copper key?"
    fixed = [
        {
            "role": "system",
            "content": "Accepted canon and the current author instruction remain authoritative.",
        }
    ]
    counter = WordCounter()
    built = build_generation_context(
        session=session,
        summary=summary,
        pending_user=query,
        fixed_messages=fixed,
        policy=policy,
        counter=counter,
        additional_reserve_tokens=maintenance_lookahead_tokens(policy),
    )
    assert built.metrics.compacted
    args = dict(
        session=session,
        summary=summary,
        built=built,
        query=query,
        policy=policy,
        counter=counter,
        lifecycle=lifecycle,
        project_id="project",
        fixed_message_count=len(fixed),
    )
    return args, gold


def passages(result):
    blocks = [
        m for m in result.messages if m["content"].startswith("These are quoted original passages")
    ]
    assert len(blocks) == 1
    return json.loads(
        blocks[0]["content"]
        .split("\n[MARGINALIA_ORIGINAL_PASSAGES_V1]\n", 1)[1]
        .rsplit("\n[/MARGINALIA_ORIGINAL_PASSAGES_V1]", 1)[0]
    )


def test_retrieves_exact_original_source_with_active_branch_provenance_and_budget():
    args, gold = fixture()
    before = args["session"].to_dict()
    result = augment_with_original_passages(**args)
    selected = passages(result)
    assert [x["message_id"] for x in selected] == [gold.id]
    quote = selected[0]
    assert quote["text"] == gold.content[quote["start_char"] : quote["end_char"]]
    assert quote["source_message_sha256"] == message_prefix_hash([gold])
    assert quote["session_id"] == "active-branch" and quote["parent_session_id"] == "parent-branch"
    assert quote["forked_at_message_id"] == args["lifecycle"].forked_at_message_id
    assert result.messages[0] == args["built"].messages[0]
    assert result.messages[-2:] == args["built"].messages[-2:]
    assert result.metrics.application_tokens == args["counter"].count_messages(result.messages)
    assert result.metrics.application_tokens <= args[
        "policy"
    ].application_tokens - maintenance_lookahead_tokens(args["policy"])
    assert result.metrics.component_tokens["retrieval"] <= 2000
    assert args["session"].to_dict() == before


def test_small_remaining_budget_omits_retrieval_and_keeps_admitted_context():
    args, _ = fixture()
    assert augment_with_original_passages(**args, max_tokens=1) is args["built"]
    assert augment_with_original_passages(**args, max_tokens=0) is args["built"]


@pytest.mark.parametrize("mismatch", ["session", "project", "source", "no_branch"])
def test_refuses_unbound_branch_or_changed_source(mismatch):
    args, _ = fixture()
    if mismatch == "session":
        args["lifecycle"] = args["lifecycle"].model_copy(update={"session_id": "sibling"})
    elif mismatch == "project":
        args["project_id"] = "other-project"
    elif mismatch == "source":
        args["session"].messages[0].content = "Changed source bytes"
    else:
        args["lifecycle"] = None
    assert augment_with_original_passages(**args) is args["built"]


def test_search_never_uses_recent_tail_or_a_future_parent_message():
    args, gold = fixture()
    tail = SessionMessage.create(
        "assistant", "The copper key is inside a red jar in a different ending."
    )
    args["session"].messages.append(tail)  # outside the summarized prefix
    result = augment_with_original_passages(**args)
    assert [p["message_id"] for p in passages(result)] == [gold.id]
    assert "red jar" not in str(passages(result))


def test_long_unicode_excerpt_contains_rare_query_term_and_exact_offsets():
    args, gold = fixture()
    gold.content = (
        "Ada watched the weather. "
        + ("λ snow 記録 " * 700)
        + "The copper key is inside the seven-sided tidewheel."
    )
    args["summary"] = args["summary"].model_copy(
        update={"source": source_for(args["session"], args["session"].messages[:-1])}
    )
    from gov_webui.context_summary import render_summary

    msgs = [*args["built"].messages]
    msgs[1] = render_summary(args["summary"])
    args["built"] = replace(args["built"], messages=msgs)
    quote = passages(augment_with_original_passages(**args))[0]
    assert "seven-sided tidewheel" in quote["text"]
    assert quote["text"] == gold.content[quote["start_char"] : quote["end_char"]]
    assert quote["start_char"] > 0


def test_unrelated_query_adds_no_original_passages():
    args, _ = fixture()
    args["query"] = "Describe a completely unrelated telescope."
    assert augment_with_original_passages(**args) is args["built"]


@pytest.mark.asyncio
async def test_durable_fork_request_freezes_only_its_original_passage(product_client, monkeypatch):
    import httpx
    from unittest.mock import AsyncMock

    args, gold = fixture()
    client, adapter = product_client
    parent = client.post(
        "/sessions/",
        json={"title": "Synthetic parent", "model": "fiction-model", "project_id": "default"},
    ).json()
    store = adapter._get_session_store("default")
    store.append_messages(parent["id"], args["session"].messages[:-1])
    point = args["session"].messages[-2].id
    forked = client.post(
        "/sessions/" + parent["id"] + "/fork",
        json={"title": "Synthetic active branch", "message_id": point},
    ).json()
    future = SessionMessage.create(
        "assistant", "Ada hid the copper key inside a red jar in another ending."
    )
    store.append_messages(parent["id"], [future])
    store.append_messages(forked["id"], [args["session"].messages[-1]])
    session = store.get(forked["id"])
    original = session.to_dict()
    parent_before = store.get(parent["id"]).to_dict()
    from test_marginalia_product import _enable_test_budget

    summaries = _enable_test_budget(adapter, monkeypatch)
    summaries.save(
        args["summary"].model_copy(update={"source": source_for(session, session.messages[:-1])})
    )
    monkeypatch.setattr(adapter, "MARGINALIA_AG_NG_ONLY", True)
    monkeypatch.setattr(adapter, "MARGINALIA_DURABLE_GENERATION_AVAILABLE", True)
    monkeypatch.setattr(adapter, "_resolve_configured_model", lambda model: (model, None))
    generated = AsyncMock(
        side_effect=AssertionError("No maintenance call is needed for this qualified prefix")
    )
    monkeypatch.setattr(adapter, "_generate_context_summary", generated)
    body = {
        "model": "fiction-model",
        "project_id": "default",
        "session_id": session.id,
        "client_request_id": "synthetic-original-callback",
        "messages": [
            *[{"role": m.role, "content": m.content} for m in session.messages],
            {"role": "user", "content": args["query"]},
        ],
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=adapter.app), base_url="http://fixture"
    ) as http:
        response = await http.post("/v1/chat/completions", json=body)
        assert response.status_code == 202, response.text
        replay = await http.post("/v1/chat/completions", json=body)
        assert (
            replay.status_code == 202
            and replay.json()["request_id"] == response.json()["request_id"]
        )
    generations = adapter._get_generation_store("default")
    request = generations.get_by_client_id("default", body["client_request_id"])
    frozen = generations.request_payload(request.id)["messages"]
    from types import SimpleNamespace

    selected = passages(SimpleNamespace(messages=frozen))
    assert [p["message_id"] for p in selected] == [gold.id]
    assert (
        selected[0]["session_id"] == session.id and selected[0]["parent_session_id"] == parent["id"]
    )
    assert selected[0]["forked_at_message_id"] == point
    assert future.id not in str(selected) and "red jar" not in str(selected)
    assert len(generations.list_dispatches(request.id)) == 1
    assert store.get(session.id).to_dict() == original
    assert store.get(parent["id"]).to_dict() == parent_before
    tasks = list(adapter._context_maintenance_tasks.values())
    if tasks:
        await __import__("asyncio").wait_for(__import__("asyncio").gather(*tasks), 2)
    generated.assert_not_awaited()


def test_search_has_an_explicit_bounded_history_scope(monkeypatch):
    import gov_webui.context_retrieval as retrieval

    args, _ = fixture()
    monkeypatch.setattr(retrieval, "MAX_SCAN_MESSAGES", 2)
    assert augment_with_original_passages(**args) is args["built"]


def test_fully_present_history_is_not_quoted_twice():
    args, _ = fixture()
    args["built"] = replace(args["built"], metrics=replace(args["built"].metrics, compacted=False))
    assert augment_with_original_passages(**args) is args["built"]


def test_rendered_provenance_fits_the_real_bpe_budget():
    from gov_webui.context_budget import TiktokenCounter

    args, _ = fixture()
    counter = TiktokenCounter("o200k_base", 1.2)
    args["counter"] = counter
    fixed = [args["built"].messages[0]]
    args["built"] = build_generation_context(
        session=args["session"],
        summary=args["summary"],
        pending_user=args["query"],
        fixed_messages=fixed,
        policy=args["policy"],
        counter=counter,
        additional_reserve_tokens=maintenance_lookahead_tokens(args["policy"]),
    )
    result = augment_with_original_passages(**args)
    assert passages(result)
    assert result.metrics.component_tokens["retrieval"] <= 2000
    assert counter.count_messages(result.messages) <= args[
        "policy"
    ].application_tokens - maintenance_lookahead_tokens(args["policy"])
    assert (
        result.metrics.predicted_provider_tokens
        == counter.count_messages(result.messages) + args["policy"].provider_overhead_tokens
    )
