# SPDX-License-Identifier: Apache-2.0
"""Process replacement and bounded startup ownership using synthetic state."""

from __future__ import annotations

from writer_fixtures import generation_writer_lock

from gov_webui.writer_lock import WriterLock

import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from gov_webui.context_maintenance import ContextMaintainer, SummaryModelResult
from gov_webui.context_summary import (
    ContextSummary,
    ContextSummaryStore,
    SummaryFact,
    SummaryGenerator,
    SummarySections,
    SummaryWork,
    source_for,
    utc_now,
)
from gov_webui.durable_internal_generation import accept_internal_results, generate_internal
from gov_webui.evidence_store import EncryptedEvidenceStore, create_keyring
from gov_webui.generation_store import GenerationStore, LogicalStatus
from gov_webui.session_store import SessionMessage, SessionStore
from test_context_budget import WordCounter
from test_context_maintenance import make_session, maintenance_policy, result_for
from test_marginalia_product import product_client as _product_client, _enable_test_budget

product_client = _product_client


@pytest.mark.asyncio
async def test_first_provider_wait_survives_process_death_and_rejoins_exact_custody(tmp_path):
    """Actual maintainer/service/store; provider outcomes supplied locally."""
    context = tmp_path / "context"
    sessions = SessionStore(
        context / "sessions", writer_lock=generation_writer_lock(context / "sessions", create=True)
    )
    session = sessions.create("ctx", model="claude")
    sessions.append_messages(session.id, make_session().messages)
    session = sessions.get(session.id)
    before = session.to_dict()
    generations = GenerationStore(
        context / "marginalia" / "generation.sqlite",
        writer_lock=generation_writer_lock(context / "marginalia" / "generation.sqlite"),
    )
    generations.set_dispatch_enabled("project", True)
    keyring = tmp_path / "keys.json"
    create_keyring(keyring, key_id="fixture", key=b"k" * 32)
    summaries = ContextSummaryStore(
        context / "summaries", writer_lock=generation_writer_lock(context / "summaries")
    )
    evidence = EncryptedEvidenceStore(
        context / "marginalia" / "evidence",
        keyring,
        writer_lock=generation_writer_lock(context / "marginalia" / "evidence"),
    )
    child = tmp_path / "summary-owner.py"
    child.write_text("""import asyncio,sys
from pathlib import Path
from gov_webui.context_maintenance import ContextMaintainer,SummaryModelResult
from gov_webui.context_summary import ContextSummaryStore
from gov_webui.durable_internal_generation import generate_internal
from gov_webui.evidence_store import EncryptedEvidenceStore
from gov_webui.generation_store import GenerationStore
from gov_webui.writer_lock import WriterLock
from gov_webui.session_store import SessionStore
from test_context_budget import WordCounter
from test_context_maintenance import maintenance_policy
context,keyring,session_id=Path(sys.argv[1]),Path(sys.argv[2]),sys.argv[3]
sessions=SessionStore(context/"sessions")
generations=GenerationStore(context/"marginalia"/"generation.sqlite",writer_lock=WriterLock(context.parent,create=True))
evidence=EncryptedEvidenceStore(context/"marginalia"/"evidence",keyring,writer_lock=WriterLock(context.parent,create=True))
async def generate(messages,model):
    result=await generate_internal(purpose="context-maintenance",project_id="project",context_id="ctx",context_root=context,session_id=session_id,session_store=sessions,generation_store=generations,evidence_store=evidence,messages=messages,configured_model=model,provider_id="fixture",timeout_seconds=30,poll_seconds=.01)
    return SummaryModelResult(content=result.content,usage=result.usage,receipt_id=result.candidate_id,provider_id=result.provider_id,model_id=result.model_id)
maintainer=ContextMaintainer(store=ContextSummaryStore(context/"summaries", writer_lock=__import__("writer_fixtures").generation_writer_lock(context/"summaries")),policy=maintenance_policy(),counter=WordCounter(),configured_model="claude",provider_id="fixture",model_id="claude",generate=generate,chunk_concurrency=1)
session=sessions.get(session_id)
asyncio.run(maintainer.maintain(session,session.messages))
""")
    process = subprocess.Popen(
        [sys.executable, str(child), str(context), str(keyring), session.id],
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 3
        while not generations.list_requests() or not generations.list_dispatches(
            generations.list_requests()[0].id
        ):
            assert process.poll() is None, "fixture failed before first durable reservation"
            assert time.monotonic() < deadline
            await asyncio.sleep(0.005)
        original = generations.list_requests()[0]
        original_dispatch = generations.list_dispatches(original.id)[0]
        work = summaries.load_work(session.id)
        assert work is not None and work.chunks == []
        assert work.source == source_for(session, session.messages)
        assert summaries.interrupted_sessions() == [session.id]
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=2)

        async def generate(messages, model):
            result = await generate_internal(
                purpose="context-maintenance",
                project_id="project",
                context_id="ctx",
                context_root=context,
                session_id=session.id,
                session_store=sessions,
                generation_store=generations,
                evidence_store=evidence,
                messages=messages,
                configured_model=model,
                provider_id="fixture",
                timeout_seconds=2,
                poll_seconds=0.005,
            )
            return SummaryModelResult(
                content=result.content,
                usage=result.usage,
                receipt_id=result.candidate_id,
                provider_id=result.provider_id,
                model_id=result.model_id,
            )

        maintainer = ContextMaintainer(
            store=summaries,
            policy=maintenance_policy(),
            counter=WordCounter(),
            configured_model="claude",
            provider_id="fixture",
            model_id="claude",
            generate=generate,
            chunk_concurrency=1,
        )
        pending = asyncio.create_task(maintainer.maintain(session, session.messages))
        try:
            deadline = time.monotonic() + 3
            while not pending.done():
                assert time.monotonic() < deadline, "restart did not finish within fixture bound"
                for logical in generations.list_requests((LogicalStatus.DISPATCHING,)):
                    dispatch = generations.list_dispatches(logical.id)[0]
                    generations.mark_executing(dispatch.id, "fixture-local-outcome")
                    prompt = generations.request_payload(logical.id)["messages"]
                    outcome = result_for(prompt, len(generations.list_requests()))
                    ref = evidence.write(
                        {
                            "outcome": "authored",
                            "content": outcome.content,
                            "model": "claude",
                            "usage": outcome.usage,
                            "receipt": {"receipt_id": "fixture-local"},
                        },
                        logical_request_id=logical.id,
                        dispatch_id=dispatch.id,
                        docket_attempt="fixture-local-outcome",
                    )
                    generations.record_candidate(
                        dispatch.id, response_digest=ref.response_digest, evidence_ref=ref.reference
                    )
                await asyncio.sleep(0.005)
            summary = await pending
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        accept_internal_results(
            generations,
            summary.generator.receipt_ids,
            artifact_id=f"context-summary:{session.id}:{summary.source.prefix_sha256}",
        )
        assert summary.source == source_for(session, session.messages)
        assert summaries.interrupted_sessions() == []
        assert sessions.get(session.id).to_dict() == before
        assert generations.get_by_client_id("project", original.client_request_id).id == original.id
        assert [item.id for item in generations.list_dispatches(original.id)] == [
            original_dispatch.id
        ]
        assert generations.get_request(original.id).status is LogicalStatus.ACCEPTED
        assert len(generations.list_requests()) == 5  # three leaves and two exact pairwise merges
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=2)


def _seed_checkpoints(adapter, monkeypatch, count):
    summaries = _enable_test_budget(adapter, monkeypatch)
    sessions = adapter._get_session_store("default")
    ids = []
    for index in range(count):
        session = sessions.create(
            "fixture", title=f"Synthetic checkpoint {index}", model="fiction-model"
        )
        sessions.append_messages(session.id, [SessionMessage.create("user", "Synthetic source")])
        session = sessions.get(session.id)
        summaries.save_work(
            SummaryWork(
                source=source_for(session, session.messages),
                generator_model="claude-context-summary",
                chunks=[],
                updated_at=utc_now(),
            )
        )
        ids.append(session.id)
    return summaries, sessions, ids


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_failure", [False, True])
async def test_startup_drain_owns_fifth_checkpoint_without_exceeding_four_or_hot_looping(
    product_client, monkeypatch, terminal_failure
):
    _, adapter = product_client
    summaries, sessions, ids = _seed_checkpoints(adapter, monkeypatch, 6)
    release = asyncio.Event()
    first_four = asyncio.Event()
    calls = []
    active = maximum = 0

    async def finish(**kwargs):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        calls.append(kwargs["session_id"])
        if len(calls) == 4:
            first_four.set()
        try:
            await release.wait()
            if terminal_failure:
                return  # the existing retry owner has exhausted its bounded policy
            session = sessions.get(kwargs["session_id"])
            summaries.save(
                ContextSummary(
                    source=source_for(session, session.messages),
                    generator=SummaryGenerator(configured_model="claude-context-summary"),
                    created_at=utc_now(),
                    sections=SummarySections(
                        narrative_recap=[
                            SummaryFact(
                                text="Synthetic summary completed",
                                evidence_message_ids=[session.messages[0].id],
                            )
                        ]
                    ),
                )
            )
        finally:
            active -= 1

    monkeypatch.setattr(adapter, "_opportunistic_context_maintenance", finish)
    drain = asyncio.create_task(adapter._drain_interrupted_maintenance())
    try:
        await asyncio.wait_for(first_four.wait(), 2)
        assert len(calls) == maximum == 4
        release.set()
        await asyncio.wait_for(drain, 2)
        await asyncio.sleep(0)
        assert sorted(calls) == sorted(ids)
        assert maximum <= 4 and not adapter._context_maintenance_tasks
        assert summaries.interrupted_sessions() == (sorted(ids) if terminal_failure else [])
    finally:
        release.set()
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)
        tasks = list(adapter._context_maintenance_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        adapter._context_maintenance_tasks.clear()
