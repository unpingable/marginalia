# SPDX-License-Identifier: Apache-2.0
"""Synthetic maintenance ownership, queued-source recovery and prefix promotion."""

from writer_fixtures import generation_writer_lock

from gov_webui.writer_lock import WriterLock

import asyncio
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from gov_webui.context_jobs import MaintenanceQueue, maintenance_lock
from gov_webui.context_maintenance import ContextMaintainer
from gov_webui.context_summary import ContextSummaryStore, source_for
from gov_webui.session_store import SessionMessage, SessionStore
from test_context_budget import WordCounter
from test_context_maintenance import make_session, maintenance_policy, result_for
from test_marginalia_product import product_client as _product_client, _enable_test_budget

product_client = _product_client


def test_queued_requirement_survives_new_store_and_stale_completion(tmp_path):
    session = make_session()
    source = source_for(session, session.messages)
    queue = MaintenanceQueue(
        ContextSummaryStore(tmp_path, writer_lock=generation_writer_lock(tmp_path)), session.id
    )
    first = queue.enqueue(source, None, 1)
    assert queue.enqueue(source, None, 1).id == first.id
    stronger = queue.enqueue(source, None, 3)
    assert queue.enqueue(source, None, 2).id == stronger.id
    restored = MaintenanceQueue(
        ContextSummaryStore(tmp_path, writer_lock=generation_writer_lock(tmp_path)), session.id
    )
    assert not restored.finish(first, success=True)
    assert restored.pending() == [stronger]
    assert restored.finish(stronger, success=False)
    assert restored.pending() == []  # exhausted attempts never hot-loop at startup
    assert restored.read().jobs.popitem()[1].status == "failed"


@pytest.mark.asyncio
async def test_kernel_lock_survives_paused_owner_and_releases_on_process_exit(tmp_path):
    store = ContextSummaryStore(tmp_path, writer_lock=generation_writer_lock(tmp_path))
    marker = tmp_path / "owned"
    script = """import asyncio,sys
from pathlib import Path
from gov_webui.context_summary import ContextSummaryStore
from gov_webui.context_jobs import maintenance_lock
async def main():
 async with maintenance_lock(ContextSummaryStore(Path(sys.argv[1]), writer_lock=__import__("writer_fixtures").generation_writer_lock(Path(sys.argv[1]))), 'session'):
  Path(sys.argv[2]).write_text('owned')
  await asyncio.sleep(30)
asyncio.run(main())
"""
    process = subprocess.Popen([sys.executable, "-c", script, str(tmp_path), str(marker)])
    entered = asyncio.Event()

    async def successor():
        async with maintenance_lock(store, "session"):
            entered.set()

    task = None
    try:
        async with asyncio.timeout(3):
            while not marker.exists():
                assert process.poll() is None
                await asyncio.sleep(0.01)
        os.kill(process.pid, signal.SIGSTOP)
        task = asyncio.create_task(successor())
        await asyncio.sleep(0.15)
        assert not entered.is_set()
        process.kill()
        process.wait(timeout=2)
        await asyncio.wait_for(task, 2)
        assert entered.is_set()
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=2)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_concurrent_processes_share_one_summary_and_no_extra_model_calls(tmp_path):
    session = make_session()
    (tmp_path / "session.json").write_text(json.dumps(session.to_dict()))
    script = """import asyncio,json,sys
from pathlib import Path
from gov_webui.context_summary import ContextSummaryStore
from gov_webui.context_maintenance import ContextMaintainer
from gov_webui.session_store import ChatSession
from test_context_budget import WordCounter
from test_context_maintenance import maintenance_policy,result_for
root=Path(sys.argv[1]); name=sys.argv[2]
session=ChatSession.from_dict(json.loads((root/'session.json').read_text()))
async def generate(messages,model):
 with (root/'calls').open('a') as f: f.write(name+'\\n')
 await asyncio.sleep(.08)
 return result_for(messages,1)
async def main():
 (root/('ready-'+name)).touch()
 while not (root/'go').exists(): await asyncio.sleep(.01)
 m=ContextMaintainer(store=ContextSummaryStore(root/'context', writer_lock=__import__('writer_fixtures').generation_writer_lock(root/'context')),policy=maintenance_policy(),counter=WordCounter(),configured_model='claude',provider_id='fixture',model_id='claude',generate=generate)
 summary=await m.maintain(session,session.messages)
 (root/('result-'+name)).write_text(summary.model_dump_json())
asyncio.run(main())
"""
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(tmp_path), name],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for name in ("a", "b")
    ]
    try:
        async with asyncio.timeout(4):
            while not all((tmp_path / f"ready-{name}").exists() for name in ("a", "b")):
                for process in processes:
                    assert process.poll() is None, process.communicate()
                await asyncio.sleep(0.01)
        (tmp_path / "go").touch()
        async with asyncio.timeout(5):
            while any(process.poll() is None for process in processes):
                await asyncio.sleep(0.02)
        for process in processes:
            output = process.communicate(timeout=1)
            assert process.returncode == 0, output
        calls = (tmp_path / "calls").read_text().splitlines()
        assert len(calls) == 5  # three leaves, two merges, shared by both processes
        assert len(set(calls)) == 1
        assert (tmp_path / "result-a").read_bytes() == (tmp_path / "result-b").read_bytes()
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=2)


@pytest.mark.asyncio
async def test_finished_prefix_promotes_while_writer_appends_tail(tmp_path):
    sessions = SessionStore(
        tmp_path / "sessions",
        writer_lock=generation_writer_lock(tmp_path / "sessions", create=True),
    )
    session = sessions.create("story", model="fiction-model")
    sessions.append_messages(session.id, make_session().messages)
    original = sessions.get(session.id)
    store = ContextSummaryStore(
        tmp_path / "context", writer_lock=generation_writer_lock(tmp_path / "context")
    )
    began, release = asyncio.Event(), asyncio.Event()

    async def generate(messages, model):
        began.set()
        await release.wait()
        return result_for(messages, 1)

    maintainer = ContextMaintainer(
        store=store,
        policy=maintenance_policy(),
        counter=WordCounter(),
        configured_model="claude",
        provider_id="fixture",
        model_id="claude",
        generate=generate,
    )
    task = asyncio.create_task(maintainer.maintain(original, original.messages))
    try:
        await asyncio.wait_for(began.wait(), 2)
        tail = [SessionMessage.create("user", "Only this new tail remains unsummarized.")]
        sessions.append_messages(session.id, tail)
        current = sessions.get(session.id)
        before = current.to_dict()
        release.set()
        summary = await asyncio.wait_for(task, 2)
        assert store.load(current) == summary
        assert summary.source.observed_revision == original.revision < current.revision
        assert summary.source.covered_message_ids == [m.id for m in original.messages]
        assert current.messages[len(summary.source.covered_message_ids) :] == tail
        assert sessions.get(session.id).to_dict() == before
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_startup_recovers_queue_before_first_checkpoint(product_client, monkeypatch):
    _, adapter = product_client
    summaries = _enable_test_budget(adapter, monkeypatch)
    sessions = adapter._get_session_store("default")
    session = sessions.create("fixture", model="fiction-model")
    sessions.append_messages(session.id, [SessionMessage.create("user", "Synthetic source")])
    session = sessions.get(session.id)
    queue = MaintenanceQueue(summaries, session.id)
    queue.enqueue(source_for(session, session.messages), None, 1)
    assert summaries.load_work(session.id) is None
    calls = []

    async def finish(**kwargs):
        calls.append(kwargs["required_covered_messages"])
        return True

    monkeypatch.setattr(adapter, "_opportunistic_context_maintenance", finish)
    await asyncio.wait_for(adapter._drain_interrupted_maintenance(), 2)
    assert calls == [1]
    assert queue.pending() == []


@pytest.mark.asyncio
async def test_recovery_refuses_changed_source_without_provider_call(product_client, monkeypatch):
    _, adapter = product_client
    summaries = _enable_test_budget(adapter, monkeypatch)
    sessions = adapter._get_session_store("default")
    session = sessions.create("fixture", model="fiction-model")
    sessions.append_messages(session.id, [SessionMessage.create("user", "Synthetic original")])
    session = sessions.get(session.id)
    queue = MaintenanceQueue(summaries, session.id)
    source = source_for(session, session.messages)
    # Same IDs with changed content is not the source the queued request owns.
    source = source.model_copy(update={"prefix_sha256": "0" * 64})
    queue.enqueue(source, None, 1)

    async def unexpected(**kwargs):
        pytest.fail("changed source must not reach a provider")

    monkeypatch.setattr(adapter, "_opportunistic_context_maintenance", unexpected)
    await asyncio.wait_for(adapter._drain_interrupted_maintenance(), 2)
    assert queue.pending() == []
    assert queue.read().jobs.popitem()[1].status == "failed"


@pytest.mark.asyncio
async def test_other_process_stronger_request_is_drained_by_current_owner(
    product_client, monkeypatch
):
    _, adapter = product_client
    summaries = _enable_test_budget(adapter, monkeypatch)
    sessions = adapter._get_session_store("default")
    session = sessions.create("fixture", model="fiction-model")
    sessions.append_messages(session.id, make_session().messages)
    session = sessions.get(session.id)
    began, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def finish(**kwargs):
        calls.append(kwargs["required_covered_messages"])
        began.set()
        await release.wait()
        return True

    monkeypatch.setattr(adapter, "_opportunistic_context_maintenance", finish)
    adapter._schedule_context_maintenance(
        project_id="default", session_id=session.id, writing_model=None, required_covered_messages=1
    )
    tasks = list(adapter._context_maintenance_tasks.values())
    try:
        await asyncio.wait_for(began.wait(), 2)
        script = """import sys
from pathlib import Path
from gov_webui.context_summary import ContextSummaryStore,SummarySource
from gov_webui.context_jobs import MaintenanceQueue
store=ContextSummaryStore(Path(sys.argv[1]), writer_lock=__import__("writer_fixtures").generation_writer_lock(Path(sys.argv[1]))); source=SummarySource.model_validate_json(sys.argv[3])
MaintenanceQueue(store,sys.argv[2]).enqueue(source,None,3)
"""
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                script,
                str(summaries.root.parent.parent),
                session.id,
                source_for(session, session.messages).model_dump_json(),
            ],
            capture_output=True,
            text=True,
            timeout=3,
        )
        assert result.returncode == 0, result.stderr
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 2)
        assert calls == [1, 3]
        assert MaintenanceQueue(summaries, session.id).pending() == []
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancellation_leaves_job_pending_for_next_startup(product_client, monkeypatch):
    _, adapter = product_client
    summaries = _enable_test_budget(adapter, monkeypatch)
    sessions = adapter._get_session_store("default")
    session = sessions.create("fixture", model="fiction-model")
    sessions.append_messages(session.id, make_session().messages)
    began = asyncio.Event()

    async def interrupted(**kwargs):
        began.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(adapter, "_opportunistic_context_maintenance", interrupted)
    adapter._schedule_context_maintenance(
        project_id="default", session_id=session.id, writing_model=None, required_covered_messages=3
    )
    await asyncio.wait_for(began.wait(), 2)
    tasks = list(adapter._context_maintenance_tasks.values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await asyncio.sleep(0)
    assert MaintenanceQueue(summaries, session.id).pending()[0].required_covered_messages == 3
    calls = []

    async def resumed(**kwargs):
        calls.append(kwargs["required_covered_messages"])
        return True

    monkeypatch.setattr(adapter, "_opportunistic_context_maintenance", resumed)
    await asyncio.wait_for(adapter._drain_interrupted_maintenance(), 2)
    assert calls == [3]
    assert MaintenanceQueue(summaries, session.id).pending() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    json.loads((Path(__file__).parent / "fixtures/context_scheduler_corpus.json").read_text()),
    ids=lambda c: c["name"],
)
async def test_frozen_synthetic_corpus_preserves_source_scope_and_confidence(tmp_path, case):
    """Substituted model results test scheduler preservation, not model quality."""
    from gov_webui.context_summary import SummaryFact, SummarySections

    session = make_session()
    session.messages = [SessionMessage.create("user", case["source"])]
    session.message_count = 1
    before = session.to_dict()
    sections = SummarySections(
        **{
            case["section"]: [
                SummaryFact(
                    text=case["text"],
                    confidence=case["confidence"],
                    evidence_message_ids=[session.messages[0].id],
                )
            ]
        }
    )
    calls = []

    async def generate(messages, model):
        from gov_webui.context_maintenance import SummaryModelResult

        assert json.loads(messages[-1]["content"])[0]["content"] == case["source"]
        calls.append(model)
        return SummaryModelResult(
            content=sections.model_dump_json(), usage={}, receipt_id="fixture"
        )

    maintainer = ContextMaintainer(
        store=ContextSummaryStore(tmp_path, writer_lock=generation_writer_lock(tmp_path)),
        policy=maintenance_policy(),
        counter=WordCounter(),
        configured_model="claude",
        provider_id="fixture",
        model_id="claude",
        generate=generate,
    )
    result = await maintainer.maintain(session, session.messages)
    repeated = await maintainer.maintain(session, session.messages)
    assert result.sections == repeated.sections == sections
    assert result.source == repeated.source == source_for(session, session.messages)
    assert calls == ["claude"]
    assert session.to_dict() == before


@pytest.mark.asyncio
async def test_terminal_job_prevents_old_checkpoint_startup_retry(product_client, monkeypatch):
    from gov_webui.context_summary import SummaryWork, utc_now

    _, adapter = product_client
    summaries = _enable_test_budget(adapter, monkeypatch)
    sessions = adapter._get_session_store("default")
    session = sessions.create("fixture", model="fiction-model")
    sessions.append_messages(session.id, make_session().messages)
    session = sessions.get(session.id)
    source = source_for(session, session.messages)
    summaries.save_work(SummaryWork(source=source, generator_model="claude", updated_at=utc_now()))
    queue = MaintenanceQueue(summaries, session.id)
    job = queue.enqueue(source, None, 3)
    queue.finish(job, success=False)

    async def unexpected(**kwargs):
        pytest.fail("terminal failure needs a new request, not another startup loop")

    monkeypatch.setattr(adapter, "_opportunistic_context_maintenance", unexpected)
    await asyncio.wait_for(adapter._drain_interrupted_maintenance(), 2)
    assert queue.pending() == []


@pytest.mark.asyncio
async def test_five_durable_deliveries_admit_fitting_snapshot_while_maintenance_runs(
    product_client, monkeypatch
):
    import httpx
    from test_marginalia_product import _seed_long_product_session
    from gov_webui.context_summary import (
        ContextSummary,
        SummaryGenerator,
        SummarySections,
        SummaryFact,
        utc_now,
    )

    client, adapter = product_client
    session = _seed_long_product_session(client, adapter)
    summaries = _enable_test_budget(adapter, monkeypatch)
    prefix = session.messages[:4]
    summaries.save(
        ContextSummary(
            source=source_for(session, prefix),
            generator=SummaryGenerator(configured_model="claude"),
            created_at=utc_now(),
            sections=SummarySections(
                narrative_recap=[
                    SummaryFact(text="Synthetic prior events.", evidence_message_ids=[prefix[0].id])
                ]
            ),
        )
    )
    monkeypatch.setattr(adapter, "MARGINALIA_AG_NG_ONLY", True)
    monkeypatch.setattr(adapter, "MARGINALIA_DURABLE_GENERATION_AVAILABLE", True)
    monkeypatch.setattr(adapter, "_resolve_configured_model", lambda model: (model, None))
    began, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def finish(**kwargs):
        calls.append(kwargs["session_id"])
        began.set()
        await release.wait()
        return True

    monkeypatch.setattr(adapter, "_opportunistic_context_maintenance", finish)
    body = dict(
        model="fiction-model",
        project_id="default",
        session_id=session.id,
        client_request_id="five-synthetic-deliveries",
        messages=[
            *[{"role": m.role, "content": m.content} for m in session.messages],
            {"role": "user", "content": "Continue."},
        ],
    )
    tasks = []
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=adapter.app), base_url="http://fixture"
        ) as http:
            first = await http.post("/v1/chat/completions", json=body)
            assert first.status_code == 202, first.text
            await asyncio.wait_for(began.wait(), 2)
            replies = [await http.post("/v1/chat/completions", json=body) for _ in range(4)]
            assert [first.status_code, *[reply.status_code for reply in replies]] == [202] * 5
            assert len({reply.json()["request_id"] for reply in [first, *replies]}) == 1
            assert calls == [session.id]
            assert (
                adapter._get_session_store("default").get(session.id).to_dict() == session.to_dict()
            )
    finally:
        release.set()
        tasks = list(adapter._context_maintenance_tasks.values())
        await asyncio.wait_for(asyncio.gather(*tasks), 2)


def test_invalid_policy_key_is_refused_instead_of_repeated_forever(tmp_path):
    queue = MaintenanceQueue(
        ContextSummaryStore(tmp_path, writer_lock=generation_writer_lock(tmp_path)), "s"
    )
    session = make_session()
    job = queue.enqueue(source_for(session, session.messages), None, 1)
    data = json.loads(queue.path.read_text())
    data["jobs"] = {"different-key": job.model_dump(mode="json")}
    queue.path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="key differs"):
        queue.pending()
