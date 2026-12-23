# SPDX-License-Identifier: Apache-2.0
"""Durable ag-loopctl worker program-counter and checkpoint tests."""

from __future__ import annotations

from writer_fixtures import generation_writer_lock

from gov_webui.writer_lock import WriterLock

import json
import hashlib
import subprocess
import sys
import time
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gov_webui.generation_boundaries import ag_digest
from gov_webui.ag_provider_gateway import AgProviderGateway
from gov_webui.generation_boundaries import generation_scope, generation_subject
from gov_webui.generation_executor import (
    EXECUTOR_PLAN_SCHEMA,
    AttemptState,
    DocketDispatch,
    ExecutorAttemptStore,
    ExecutorPlan,
)
from gov_webui.session_store import SessionMessage, SessionStore
from gov_webui.evidence_store import EncryptedEvidenceStore, create_keyring
from gov_webui.generation_store import GenerationStore, LogicalStatus
from gov_webui.generation_worker import (
    GenerationWorkerError,
    GovernedGeneration,
    WorkerConfig,
    process_one,
    refresh_provider_readiness,
    ring_ed25519_public_key,
    run_once,
)


def test_program_counter_is_read_from_the_single_authoritative_variant() -> None:
    assert (
        GovernedGeneration._program_counter(
            {"current": {"state": {"authorization_consumed": {"meta": {}}}}}
        )
        == "authorization_consumed"
    )


def test_paused_queued_work_is_retained_without_worker_error_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contexts = tmp_path / "contexts"
    store = GenerationStore(
        contexts / "ctx" / "marginalia" / "generation.sqlite",
        writer_lock=generation_writer_lock(contexts / "ctx" / "marginalia" / "generation.sqlite"),
    )
    request = store.create_request(
        client_request_id="paused",
        project_id="project",
        session_id="session",
        expected_revision=0,
        canon_fingerprint="canon",
        guidance_fingerprint="guidance",
        original_model="model",
        original_route="route",
        request={"context_id": "ctx", "messages": [], "model": "model"},
    ).request
    store.set_dispatch_enabled("project", False)
    keyring = tmp_path / "keys.json"
    create_keyring(keyring, key_id="test", key=b"k" * 32)
    config = WorkerConfig(
        contexts_root=contexts,
        ag_loopctl=tmp_path / "ag",
        docket=tmp_path / "docket",
        observation_resolver=tmp_path / "observation",
        standing_resolver=tmp_path / "standing",
        docket_standing_resolver=tmp_path / "docket-standing",
        executor=tmp_path / "executor",
        issuer_key=tmp_path / "issuer",
        evidence_keyring=keyring,
    )
    attempted = []
    monkeypatch.setattr(
        "gov_webui.generation_worker.process_one",
        lambda *_args: attempted.append(True),
    )

    assert run_once(config) == []
    assert attempted == []
    assert store.get_request(request.id).status is LogicalStatus.QUEUED


def test_ring_pkcs8_key_requires_matching_embedded_public_key() -> None:
    document = bytes.fromhex(
        "3051020101300506032b657004220420c226c22f628685cd349518c28eff015f"
        "d216a106bb49534286dceed3202b1c0e81210028d8b71d122a31cfd39f2631"
        "3275119934a021918f5d37d100ad2f27acbaf776"
    )
    assert ring_ed25519_public_key(document).hex() == (
        "28d8b71d122a31cfd39f26313275119934a021918f5d37d100ad2f27acbaf776"
    )
    with pytest.raises(GenerationWorkerError, match="does not match"):
        ring_ed25519_public_key(document[:-1] + bytes([document[-1] ^ 1]))


def test_prepare_writes_exact_occurrence_bound_plan_and_catalog(
    tmp_path: Path, monkeypatch
) -> None:
    contexts = tmp_path / "contexts"
    context = contexts / "ctx-a"
    store = GenerationStore(
        context / "marginalia" / "generation.sqlite",
        writer_lock=generation_writer_lock(context / "marginalia" / "generation.sqlite"),
    )
    request = store.create_request(
        client_request_id="client",
        project_id="project",
        session_id="session",
        expected_revision=0,
        canon_fingerprint=ag_digest("test", "canon"),
        guidance_fingerprint=ag_digest("test", "guidance"),
        original_model="model",
        original_route="route",
        request={"context_id": "ctx-a", "messages": [], "model": "model"},
    ).request
    store.set_dispatch_enabled("project", True)
    dispatch = store.reserve_dispatch(request.id)
    deployment = tmp_path / "deployment"
    deployment.mkdir()
    files = {}
    for name in (
        "ag-loopctl",
        "docket",
        "observation",
        "standing",
        "docket-standing",
        "executor",
        "providerctl",
        "providerctl-config",
        "model-config",
    ):
        path = deployment / name
        path.write_text("fixture", encoding="utf-8")
        files[name] = path
    keyring = deployment / "keys.json"
    keyring.write_text("fixture", encoding="utf-8")
    issuer = deployment / "issuer.pk8"
    issuer.write_text("fixture", encoding="utf-8")
    config = WorkerConfig(
        contexts_root=contexts,
        ag_loopctl=files["ag-loopctl"],
        docket=files["docket"],
        observation_resolver=files["observation"],
        standing_resolver=files["standing"],
        docket_standing_resolver=files["docket-standing"],
        executor=files["executor"],
        providerctl=files["providerctl"],
        providerctl_config=files["providerctl-config"],
        model_config=files["model-config"],
        issuer_key=issuer,
        evidence_keyring=keyring,
    )
    governed = GovernedGeneration(config, store, request, dispatch)
    monkeypatch.setattr(governed, "_trust_config", lambda: {"issuers": []})

    def fake_run(*arguments):
        if arguments[0] == "seal-runtime-profile":
            governed.runtime_profile.write_text("{}", encoding="utf-8")
        elif arguments[0] == "init":
            governed.database.write_text("fixture", encoding="utf-8")
        return {}

    monkeypatch.setattr(governed, "_run", fake_run)
    governed.prepare()

    plan = json.loads(governed.executor_plan_path.read_text())
    catalog = json.loads((governed.config_dir / "catalog.json").read_text())
    assert plan["marginalia_dispatch_id"] == dispatch.id
    assert plan["request_digest"] == dispatch.request_digest
    assert plan["schema"] == "marginalia.generation-executor-plan/v2"
    assert plan["providerctl"] == str(files["providerctl"])
    assert (
        catalog["entries"]["marginalia.generation-dispatch/v1"]["observation_basis"]["requirement"][
            "basis_identity"
        ]
        == request.request_digest
    )


def test_restart_after_dispatch_marker_uses_recover_not_dispatch(
    tmp_path: Path, monkeypatch
) -> None:
    config = WorkerConfig(
        contexts_root=tmp_path,
        ag_loopctl=tmp_path / "ag",
        docket=tmp_path / "docket",
        observation_resolver=tmp_path / "observation",
        standing_resolver=tmp_path / "standing",
        docket_standing_resolver=tmp_path / "docket-standing",
        executor=tmp_path / "executor",
        issuer_key=tmp_path / "issuer",
        evidence_keyring=tmp_path / "keys",
    )
    store = GenerationStore(
        tmp_path / "ctx" / "marginalia" / "generation.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "ctx" / "marginalia" / "generation.sqlite"),
    )
    request = store.create_request(
        client_request_id="client",
        project_id="project",
        session_id="session",
        expected_revision=0,
        canon_fingerprint="canon",
        guidance_fingerprint="guidance",
        original_model="model",
        original_route="route",
        request={"context_id": "ctx", "messages": [], "model": "model"},
    ).request
    store.set_dispatch_enabled("project", True)
    dispatch = store.reserve_dispatch(request.id)
    governed = GovernedGeneration(config, store, request, dispatch)
    governed.state_dir.mkdir(parents=True)
    governed._mark_dispatch_started()
    operations = []
    states = iter(["authorization_consumed", "settled_observation_required"])

    def fake_run(*arguments):
        operations.append(arguments[0])
        if arguments[0] == "inspect":
            state = next(states)
            return {"current": {"state": {state: {}}}}
        return {}

    monkeypatch.setattr(governed, "_run", fake_run)
    assert governed.drive() == "settled_observation_required"
    assert operations == ["inspect", "recover", "inspect"]


def test_restart_continues_immutable_command_log_sequence(tmp_path: Path) -> None:
    config = WorkerConfig(
        contexts_root=tmp_path,
        ag_loopctl=tmp_path / "ag",
        docket=tmp_path / "docket",
        observation_resolver=tmp_path / "observation",
        standing_resolver=tmp_path / "standing",
        docket_standing_resolver=tmp_path / "docket-standing",
        executor=tmp_path / "executor",
        issuer_key=tmp_path / "issuer",
        evidence_keyring=tmp_path / "keys",
    )
    store = GenerationStore(
        tmp_path / "ctx" / "marginalia" / "generation.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "ctx" / "marginalia" / "generation.sqlite"),
    )
    request = store.create_request(
        client_request_id="client",
        project_id="project",
        session_id="session",
        expected_revision=0,
        canon_fingerprint="canon",
        guidance_fingerprint="guidance",
        original_model="model",
        original_route="route",
        request={"context_id": "ctx", "messages": [], "model": "model"},
    ).request
    store.set_dispatch_enabled("project", True)
    dispatch = store.reserve_dispatch(request.id)
    first = GovernedGeneration(config, store, request, dispatch)
    first.logs_dir.mkdir(parents=True)
    (first.logs_dir / "0007-inspect.command.json").write_text("{}", encoding="utf-8")

    restarted = GovernedGeneration(config, store, request, dispatch)

    assert restarted._sequence == 7


def test_indeterminate_reconciliation_projects_unknown_without_redispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contexts = tmp_path / "contexts"
    store = GenerationStore(
        contexts / "ctx" / "marginalia" / "generation.sqlite",
        writer_lock=generation_writer_lock(contexts / "ctx" / "marginalia" / "generation.sqlite"),
    )
    request = store.create_request(
        client_request_id="unknown",
        project_id="project",
        session_id="session",
        expected_revision=0,
        canon_fingerprint="canon",
        guidance_fingerprint="guidance",
        original_model="model",
        original_route="route",
        request={"context_id": "ctx", "messages": [], "model": "model"},
    ).request
    store.set_dispatch_enabled("project", True)
    dispatch = store.reserve_dispatch(request.id)
    store.mark_executing(dispatch.id, "attempt")
    config = WorkerConfig(
        contexts_root=contexts,
        ag_loopctl=tmp_path / "ag",
        docket=tmp_path / "docket",
        observation_resolver=tmp_path / "observation",
        standing_resolver=tmp_path / "standing",
        docket_standing_resolver=tmp_path / "docket-standing",
        executor=tmp_path / "executor",
        issuer_key=tmp_path / "issuer",
        evidence_keyring=tmp_path / "keys",
    )
    monkeypatch.setattr(GovernedGeneration, "prepare", lambda self: None)
    monkeypatch.setattr(GovernedGeneration, "drive", lambda self: "reconciliation_required")

    assert process_one(config, store, request) == "reconciliation_required"
    assert store.get_request(request.id).status is LogicalStatus.UNKNOWN
    assert len(store.list_dispatches(request.id)) == 1


def test_worker_purges_expired_live_evidence(tmp_path: Path) -> None:
    contexts = tmp_path / "contexts"
    evidence_keyring = tmp_path / "secrets" / "keys.json"
    create_keyring(evidence_keyring, key_id="active", key=b"k" * 32)
    store = GenerationStore(
        contexts / "ctx" / "marginalia" / "generation.sqlite",
        writer_lock=generation_writer_lock(contexts / "ctx" / "marginalia" / "generation.sqlite"),
    )
    evidence = EncryptedEvidenceStore(
        store.path.parent / "generation-evidence",
        evidence_keyring,
        retention_days=1,
        writer_lock=generation_writer_lock(store.path.parent / "generation-evidence"),
    )
    created = evidence.write(
        {"content": "expired"},
        logical_request_id="logical",
        dispatch_id="dispatch",
        docket_attempt="attempt",
        now=datetime.now(timezone.utc) - timedelta(days=2),
    )
    evidence_id = created.reference.rsplit(":", 1)[1]
    config = WorkerConfig(
        contexts_root=contexts,
        ag_loopctl=tmp_path / "ag",
        docket=tmp_path / "docket",
        observation_resolver=tmp_path / "observation",
        standing_resolver=tmp_path / "standing",
        docket_standing_resolver=tmp_path / "docket-standing",
        executor=tmp_path / "executor",
        issuer_key=tmp_path / "issuer",
        evidence_keyring=evidence_keyring,
        retention_days=1,
    )

    assert run_once(config) == [{"evidence_id": evidence_id, "state": "evidence_purged"}]
    assert not (evidence.blobs / f"{evidence_id}.json").exists()


def _worker_config(tmp_path: Path, contexts: Path, **overrides) -> WorkerConfig:
    values = {
        "contexts_root": contexts,
        "ag_loopctl": tmp_path / "ag",
        "docket": tmp_path / "docket",
        "observation_resolver": tmp_path / "observation",
        "standing_resolver": tmp_path / "standing",
        "docket_standing_resolver": tmp_path / "docket-standing",
        "executor": tmp_path / "executor",
        "issuer_key": tmp_path / "issuer",
        "evidence_keyring": tmp_path / "keys",
    }
    values.update(overrides)
    return WorkerConfig(**values)


def _unknown_request(store: GenerationStore, provider_execution_id="provider-attempt"):
    request = store.create_request(
        client_request_id="unknown",
        project_id="project",
        session_id="session",
        expected_revision=0,
        canon_fingerprint="canon",
        guidance_fingerprint="guidance",
        original_model="model",
        original_route="route",
        request={"context_id": "ctx", "messages": [], "model": "model"},
    ).request
    store.set_dispatch_enabled("project", True)
    dispatch = store.reserve_dispatch(request.id)
    store.mark_executing(dispatch.id, provider_execution_id)
    store.mark_unknown(dispatch.id, "provider outcome unavailable")
    return store.get_request(request.id)


def test_closed_unknown_survives_reopen_without_reclaiming_a_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contexts = tmp_path / "contexts"
    database = contexts / "ctx" / "marginalia" / "generation.sqlite"
    store = GenerationStore(database, writer_lock=generation_writer_lock(database))
    provider_dispatch = "sha256:" + "a" * 64
    request = _unknown_request(store, provider_execution_id=provider_dispatch)
    dispatch = store.list_dispatches(request.id)[0]
    raw = b'{"class":"body","event":"transport_failure"}'
    store.record_execution_closure(
        dispatch.id,
        provider_dispatch=provider_dispatch,
        exact_event_stream="sha256:" + hashlib.sha256(raw).hexdigest(),
        event_stream=raw,
    )
    attempted = []
    monkeypatch.setattr(
        "gov_webui.generation_worker.process_one",
        lambda *_args: attempted.append(True),
    )
    assert run_once(_worker_config(tmp_path, contexts)) == []
    from gov_webui.generation_worker import _update_reconcile_backoff

    _update_reconcile_backoff(_worker_config(tmp_path, contexts), store, request.id)
    reopened = GenerationStore(database, writer_lock=generation_writer_lock(database))
    assert reopened.get_request(request.id) == request
    assert reopened.execution_closure(request.id) is not None
    assert reopened.list_dispatches(request.id) == [dispatch]
    assert attempted == []
    assert not (database.parent / "executor-attempts.sqlite").exists()


def _actual_closed_journal_gap(tmp_path):
    from test_generation_executor import digest
    import gov_webui.generation_executor as executor_module

    contexts = tmp_path / "contexts"
    base = contexts / "context-a" / "marginalia"
    config = _worker_config(tmp_path, contexts)
    sessions = SessionStore(
        base / "sessions", writer_lock=generation_writer_lock(base / "sessions", create=True)
    )
    session = sessions.create("context-a", model="model-a")
    sessions.append_message(
        session.id, SessionMessage.create("assistant", "Exact prior canonical turn.")
    )
    canon_path = sessions._session_path(session.id)
    store = GenerationStore(
        base / "generation.sqlite", writer_lock=generation_writer_lock(base / "generation.sqlite")
    )
    request = store.create_request(
        client_request_id="closed-gap",
        project_id="project-a",
        session_id=session.id,
        expected_revision=sessions.get(session.id).revision,
        canon_fingerprint="sha256:" + hashlib.sha256(canon_path.read_bytes()).hexdigest(),
        guidance_fingerprint=digest("guidance"),
        original_model="model-a",
        original_route="route-a",
        request={
            "context_id": "context-a",
            "model": "model-a",
            "messages": [{"role": "user", "content": "Exact retained new input."}],
        },
    ).request
    dispatch = store.reserve_dispatch(request.id)
    plan = ExecutorPlan(
        attempt_store=base / "executor-attempts.sqlite",
        generation_store=store.path,
        evidence_root=base / "generation-evidence",
        evidence_keyring=config.evidence_keyring,
        evidence_retention_days=30,
        marginalia_dispatch_id=dispatch.id,
        request_digest=dispatch.request_digest,
        subject=generation_subject(request),
        scope=generation_scope(request),
        providerctl=config.providerctl,
        providerctl_config=config.providerctl_config,
        model_config=config.model_config,
        schema=EXECUTOR_PLAN_SCHEMA,
    )
    docket_dispatch = DocketDispatch(
        attempt=digest("gap-attempt"),
        marker=digest("gap-marker"),
        work_schema="marginalia.generation-dispatch/v1",
        work=plan.identity,
        subject=plan.subject,
        scope=plan.scope,
    )
    sends_path = tmp_path / "fixture-local-execution-count"
    plan_path = (
        base
        / "governed-generations"
        / request.id
        / "dispatches"
        / dispatch.id
        / "config"
        / "executor-plan.json"
    )
    plan_path.parent.mkdir(parents=True)
    plan_path.write_text(
        json.dumps(plan.canonical_value(), sort_keys=True, separators=(",", ":")) + "\n"
    )
    historical = plan_path.parent.parent / "state" / "campaign.sqlite"
    historical.parent.mkdir()
    historical.write_bytes(b"retained historical C1 indeterminate receipt fixture")
    script = """import hashlib,json,os,pathlib,sys
from gov_webui.writer_lock import WriterLock
from gov_webui.generation_executor import (DocketDispatch,ExecutorPlan,GenerationExecutor,ProviderOutcomeUnknown,VerifiedProviderExecutionClosure)
plan=ExecutorPlan.from_file(pathlib.Path(sys.argv[1]))
dispatch=DocketDispatch.from_dict(json.loads(sys.argv[2]))
class LocalProvider:
    def prepare(self,*args,**kwargs):
        return {"schema":"fixture","dispatch":"sha256:"+hashlib.sha256(b"gap-provider").hexdigest()}
    def execute(self,transaction,**kwargs):
        pathlib.Path(sys.argv[3]).write_text("one fixture execution")
        raw=b'{"class":"body","event":"transport_failure"}'
        error=ProviderOutcomeUnknown("provider transport ended without complete response: body")
        error.execution_closure=VerifiedProviderExecutionClosure(transaction["dispatch"],"sha256:"+hashlib.sha256(raw).hexdigest(),raw)
        raise error
    def fetch(self,*args,**kwargs):
        raise AssertionError("cannot refetch in local death fixture")
    def acknowledge(self,*args,**kwargs):
        raise AssertionError("cannot acknowledge incomplete output")
def no_evidence(*args,**kwargs):
    raise AssertionError("no candidate exists")
executor=GenerationExecutor(plan,provider=LocalProvider(),evidence_writer=no_evidence,writer_lock=WriterLock(plan.generation_store.parent.parent,create=True))
executor.attempts.finish=lambda *args,**kwargs: os._exit(73)
executor.execute(dispatch)
"""
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            script,
            str(plan_path),
            json.dumps(docket_dispatch.canonical_value()),
            str(sends_path),
        ],
        env={**os.environ, "PYTHONPATH": str(Path(executor_module.__file__).parent.parent)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        _stdout, stderr = child.communicate(timeout=5)
        assert child.returncode == 73, stderr.decode()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=3)
        for stream in (child.stdout, child.stderr):
            if stream is not None:
                stream.close()
    assert (
        ExecutorAttemptStore(
            plan.attempt_store, writer_lock=generation_writer_lock(plan.attempt_store)
        ).state(docket_dispatch.attempt)
        is AttemptState.EXECUTING
    )
    assert store.execution_closure(request.id) is not None
    assert sends_path.read_text() == "one fixture execution"
    return (
        config,
        store,
        store.get_request(request.id),
        docket_dispatch,
        plan_path,
        historical,
        canon_path,
        sends_path,
    )


def test_worker_reopens_and_seals_real_child_loss_after_proof_without_governor_or_provider(
    tmp_path, monkeypatch
):
    config, store, request, attempt, plan_path, historical, canon_path, sends_path = (
        _actual_closed_journal_gap(tmp_path)
    )
    frozen = {p: p.read_bytes() for p in (plan_path, historical, canon_path, sends_path)}
    before_dispatches = store.list_dispatches(request.id)
    before_payload = store.request_payload(request.id)
    monkeypatch.setattr(
        GovernedGeneration, "prepare", lambda *_a: pytest.fail("closed work cannot prepare")
    )
    monkeypatch.setattr(
        GovernedGeneration, "drive", lambda *_a: pytest.fail("closed work cannot drive C1/AG")
    )
    monkeypatch.setattr(
        GovernedGeneration, "_run", lambda *_a: pytest.fail("closed work cannot execute commands")
    )
    monkeypatch.setattr(
        AgProviderGateway, "execute", lambda *_a, **_k: pytest.fail("cannot resend provider")
    )
    monkeypatch.setattr(
        AgProviderGateway, "fetch", lambda *_a, **_k: pytest.fail("cannot refetch provider")
    )
    from gov_webui.generation_worker import _eligible_requests

    reopened = GenerationStore(store.path, writer_lock=generation_writer_lock(store.path))
    assert _eligible_requests(reopened) == [request]
    assert run_once(config) == [{"request_id": request.id, "state": "local_execution_sealed"}]
    journal = ExecutorAttemptStore(
        store.path.parent / "executor-attempts.sqlite",
        writer_lock=generation_writer_lock(store.path.parent / "executor-attempts.sqlite"),
    )
    assert journal.state(attempt.attempt) is AttemptState.INDETERMINATE
    sealed = journal.reconcile(attempt)
    assert sealed.outcome == "indeterminate"
    assert (
        _eligible_requests(
            GenerationStore(store.path, writer_lock=generation_writer_lock(store.path))
        )
        == []
    )
    assert run_once(config) == []
    assert (
        GenerationStore(store.path, writer_lock=generation_writer_lock(store.path)).get_request(
            request.id
        )
        == request
    )
    assert store.list_dispatches(request.id) == before_dispatches
    assert store.request_payload(request.id) == before_payload
    assert all(path.read_bytes() == raw for path, raw in frozen.items())
    assert list((store.path.parent / "generation-evidence" / "blobs").glob("*.json")) == []


@pytest.mark.parametrize(
    "substitute",
    [
        "attempt_store",
        "generation_store",
        "evidence_root",
        "evidence_keyring",
        "marginalia_dispatch_id",
        "request_digest",
        "subject",
        "scope",
    ],
)
def test_worker_closed_bookkeeping_refuses_substituted_existing_plan(
    tmp_path, monkeypatch, substitute
):
    from test_generation_executor import digest

    config, store, request, attempt, plan_path, historical, canon_path, _sends_path = (
        _actual_closed_journal_gap(tmp_path)
    )
    raw = json.loads(plan_path.read_text())
    raw[substitute] = (
        str(tmp_path / "different" / substitute)
        if substitute in {"attempt_store", "generation_store", "evidence_root", "evidence_keyring"}
        else digest("different")
    )
    plan_path.write_text(json.dumps(raw))
    frozen = {p: p.read_bytes() for p in (plan_path, historical, canon_path)}
    monkeypatch.setattr(
        GovernedGeneration, "prepare", lambda *_a: pytest.fail("no new governed preparation")
    )
    results = run_once(config)
    assert results[0]["state"] == "error" and "exact request custody" in results[0]["error"]
    assert (
        ExecutorAttemptStore(
            store.path.parent / "executor-attempts.sqlite",
            writer_lock=generation_writer_lock(store.path.parent / "executor-attempts.sqlite"),
        ).state(attempt.attempt)
        is AttemptState.EXECUTING
    )
    assert store.get_request(request.id) == request
    assert all(path.read_bytes() == data for path, data in frozen.items())
    assert not (tmp_path / "different").exists()


def test_unknown_reconcile_backoff_defers_then_redrives_with_growing_delay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contexts = tmp_path / "contexts"
    store = GenerationStore(
        contexts / "ctx" / "marginalia" / "generation.sqlite",
        writer_lock=generation_writer_lock(contexts / "ctx" / "marginalia" / "generation.sqlite"),
    )
    request = _unknown_request(store)
    config = _worker_config(
        tmp_path, contexts, reconcile_base_seconds=5.0, reconcile_max_seconds=300.0
    )
    drives = []
    monkeypatch.setattr(
        "gov_webui.generation_worker.process_one",
        lambda *_args: drives.append(True) or "reconciliation_required",
    )

    first = run_once(config)
    assert first == [{"request_id": request.id, "state": "reconciliation_required"}]
    scheduled = store.get_request(request.id)
    assert scheduled.reconcile_attempts == 1
    deferred_until = datetime.fromisoformat(scheduled.next_reconcile_at)
    assert timedelta(0) < deferred_until - datetime.now(timezone.utc) <= timedelta(seconds=5)

    # The persisted instant defers the next drive silently.
    assert run_once(config) == []
    assert len(drives) == 1

    # Once the instant passes, the request is driven again and the delay grows.
    store.schedule_reconciliation(
        request.id,
        next_reconcile_at=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
        reconcile_attempts=1,
    )
    assert run_once(config) == [{"request_id": request.id, "state": "reconciliation_required"}]
    rescheduled = store.get_request(request.id)
    assert rescheduled.reconcile_attempts == 2
    remaining = datetime.fromisoformat(rescheduled.next_reconcile_at) - datetime.now(timezone.utc)
    assert timedelta(seconds=5) < remaining <= timedelta(seconds=10)
    assert len(drives) == 2


def test_unknown_backoff_is_cleared_when_a_request_leaves_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contexts = tmp_path / "contexts"
    store = GenerationStore(
        contexts / "ctx" / "marginalia" / "generation.sqlite",
        writer_lock=generation_writer_lock(contexts / "ctx" / "marginalia" / "generation.sqlite"),
    )
    request = _unknown_request(store)
    store.schedule_reconciliation(
        request.id,
        next_reconcile_at=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
        reconcile_attempts=4,
    )
    config = _worker_config(tmp_path, contexts)

    def settle(config_arg, store_arg, request_arg):
        dispatch = store_arg.list_dispatches(request_arg.id)[0]
        store_arg.settle_unknown_dispatch(
            request_arg.id,
            dispatch.id,
            "operator-settled unknown dispatch; ground: operator_attested_no_send",
            disposition="operator_settlement",
            ground="operator_attested_no_send",
        )
        return "completed"

    monkeypatch.setattr("gov_webui.generation_worker.process_one", settle)

    assert run_once(config) == [{"request_id": request.id, "state": "completed"}]
    settled = store.get_request(request.id)
    assert settled.status is LogicalStatus.FAILED
    assert settled.next_reconcile_at is None
    assert settled.reconcile_attempts == 0


def test_command_log_dedupes_identical_triples_and_prunes_to_retention(tmp_path: Path) -> None:
    output = tmp_path / "fixture-output.json"
    command = tmp_path / "ag"
    command.write_text(
        f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\n"
        f"sys.stdout.buffer.write(Path({str(output)!r}).read_bytes())\n"
    )
    command.chmod(0o700)
    config = _worker_config(tmp_path, tmp_path, command_log_retention=2)
    store = GenerationStore(
        tmp_path / "ctx" / "marginalia" / "generation.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "ctx" / "marginalia" / "generation.sqlite"),
    )
    request = store.create_request(
        client_request_id="client",
        project_id="project",
        session_id="session",
        expected_revision=0,
        canon_fingerprint="canon",
        guidance_fingerprint="guidance",
        original_model="model",
        original_route="route",
        request={"context_id": "ctx", "messages": [], "model": "model"},
    ).request
    store.set_dispatch_enabled("project", True)
    dispatch = store.reserve_dispatch(request.id)
    governed = GovernedGeneration(config, store, request, dispatch)
    governed.logs_dir.mkdir(parents=True)
    output.write_bytes(b'{"current":{"state":{"a":{}}}}')
    governed._run("inspect", "--database", "db")
    governed._run("inspect", "--database", "db")
    assert sorted(path.name for path in governed.logs_dir.iterdir()) == [
        "0001-inspect.command.json",
        "0001-inspect.stderr",
        "0001-inspect.stdout",
    ]

    for index in range(3):
        output.write_bytes(f'{{"current":{{"state":{{"v{index}":{{}}}}}}}}'.encode())
        governed._run("inspect", "--database", "db")

    names = sorted(path.name for path in governed.logs_dir.iterdir())
    assert names == [
        "0004-inspect.command.json",
        "0004-inspect.stderr",
        "0004-inspect.stdout",
        "0005-inspect.command.json",
        "0005-inspect.stderr",
        "0005-inspect.stdout",
    ]


def test_backup_observer_does_not_block_command_or_lose_exact_observation(tmp_path: Path) -> None:
    import base64
    from gov_webui.backup_store import command_log_capture_lock

    counter = tmp_path / "invocations"
    command = tmp_path / "ag"
    command.write_text(
        f"#!{sys.executable}\nfrom pathlib import Path\n"
        f"p=Path({str(counter)!r});p.write_text(p.read_text()+'x' if p.exists() else 'x')\n"
        'print(\'{"current":{"state":{"completed":{}}}}\')\n'
    )
    command.chmod(0o700)
    store = GenerationStore(
        tmp_path / "ctx/marginalia/generation.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "ctx/marginalia/generation.sqlite"),
    )
    request = _unknown_request(store)
    governed = GovernedGeneration(
        _worker_config(tmp_path, tmp_path), store, request, store.list_dispatches(request.id)[0]
    )
    governed.logs_dir.mkdir(parents=True)
    with command_log_capture_lock(governed.logs_dir):
        started = time.monotonic()
        result = governed._run("inspect")
        assert 2 <= time.monotonic() - started < 4
        assert result == {"current": {"state": {"completed": {}}}}
        assert counter.read_text() == "x"
        assert list(governed.logs_dir.iterdir()) == []
        observations = list((governed.state_dir / "command-observations").glob("*.json"))
        assert len(observations) == 1
        captured = json.loads(observations[0].read_bytes())
        assert captured["disposition"] == "command_log_capture_contended"
        assert json.loads(base64.b64decode(captured["stdout_base64"])) == result
        assert base64.b64decode(captured["stderr_base64"]) == b""
        assert captured["returncode"] == 0
    # Continued observation needs no model/provider resubmission. Normal
    # transcript publication resumes after the observer releases its lock.
    assert governed._run("inspect") == result
    assert len(list(governed.logs_dir.glob("*.command.json"))) == 1
    assert observations[0].exists()
    assert store.get_request(request.id) == request


def test_run_enforces_the_configured_command_timeout(tmp_path: Path) -> None:
    command = tmp_path / "ag"
    command.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(20)\n")
    command.chmod(0o700)
    config = _worker_config(tmp_path, tmp_path, command_timeout_seconds=0.2)
    store = GenerationStore(
        tmp_path / "ctx" / "marginalia" / "generation.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "ctx" / "marginalia" / "generation.sqlite"),
    )
    request = store.create_request(
        client_request_id="client",
        project_id="project",
        session_id="session",
        expected_revision=0,
        canon_fingerprint="canon",
        guidance_fingerprint="guidance",
        original_model="model",
        original_route="route",
        request={"context_id": "ctx", "messages": [], "model": "model"},
    ).request
    store.set_dispatch_enabled("project", True)
    dispatch = store.reserve_dispatch(request.id)
    governed = GovernedGeneration(config, store, request, dispatch)
    governed.logs_dir.mkdir(parents=True)
    started = time.monotonic()
    with pytest.raises(GenerationWorkerError, match="0.2-second command bound"):
        governed._run("inspect", "--database", "db")
    assert time.monotonic() - started < 3
    assert list(governed.logs_dir.iterdir()) == []


def test_refresh_provider_readiness_writes_atomically_and_keeps_prior_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_config = tmp_path / "providers.json"
    model_config.write_text(
        json.dumps(
            {
                "version": 1,
                "default_model": "writer",
                "providers": [
                    {
                        "id": "openai-api",
                        "protocol": "openai-compatible",
                        "base_url": "https://provider.invalid/v1",
                        "api_key_env": "FIXTURE_KEY",
                        "models": [{"id": "writer", "model": "upstream", "label": "Writer"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    readiness_path = tmp_path / "shared" / "provider-readiness.json"
    config = _worker_config(
        tmp_path,
        tmp_path,
        providerctl=tmp_path / "ag-providerctl",
        providerctl_config=tmp_path / "providerctl.toml",
        model_config=model_config,
        readiness_path=readiness_path,
    )

    class FakeGateway:
        endpoints = {"openai-api": "credential_unavailable"}
        failure = None

        def __init__(self, *_args, **_kwargs):
            pass

        def endpoint_readiness(self):
            if self.failure is not None:
                raise self.failure
            return dict(self.endpoints)

    monkeypatch.setattr("gov_webui.generation_worker.AgProviderGateway", FakeGateway)

    result = refresh_provider_readiness(config)
    assert result == {"state": "provider_readiness_refreshed", "endpoints": 1}
    document = json.loads(readiness_path.read_text(encoding="utf-8"))
    assert document["schema"] == "marginalia.provider-readiness/v1"
    assert document["endpoints"] == {"openai-api": "credential_unavailable"}
    assert document["refreshed_at"]

    FakeGateway.failure = GenerationWorkerError("providerd unreachable")
    with pytest.raises(GenerationWorkerError):
        refresh_provider_readiness(config)
    assert json.loads(readiness_path.read_text(encoding="utf-8")) == document


def test_worker_config_reads_reconcile_command_and_readiness_knobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("MARGINALIA_GENERATION_RECONCILE_BASE_SECONDS", "3")
    monkeypatch.setenv("MARGINALIA_GENERATION_RECONCILE_MAX_SECONDS", "120")
    monkeypatch.setenv("MARGINALIA_GENERATION_COMMAND_TIMEOUT_SECONDS", "60")
    monkeypatch.setenv("MARGINALIA_GENERATION_COMMAND_LOG_RETENTION", "25")
    monkeypatch.setenv("MARGINALIA_PROVIDER_READINESS_INTERVAL_SECONDS", "45")

    config = WorkerConfig.from_environment()

    assert config.reconcile_base_seconds == 3.0
    assert config.reconcile_max_seconds == 120.0
    assert config.command_timeout_seconds == 60.0
    assert config.command_log_retention == 25
    assert config.readiness_interval_seconds == 45.0
    assert config.readiness_path == tmp_path / ".marginalia" / "shared" / "provider-readiness.json"

    monkeypatch.setenv("MARGINALIA_GENERATION_RECONCILE_MAX_SECONDS", "1")
    with pytest.raises(GenerationWorkerError, match="invalid"):
        WorkerConfig.from_environment()


def test_command_log_prune_is_a_single_directory_pass_over_a_backlog(
    tmp_path: Path,
) -> None:
    config = _worker_config(tmp_path, tmp_path, command_log_retention=100)
    store = GenerationStore(
        tmp_path / "ctx" / "marginalia" / "generation.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "ctx" / "marginalia" / "generation.sqlite"),
    )
    request = store.create_request(
        client_request_id="client",
        project_id="project",
        session_id="session",
        expected_revision=0,
        canon_fingerprint="canon",
        guidance_fingerprint="guidance",
        original_model="model",
        original_route="route",
        request={"context_id": "ctx", "messages": [], "model": "model"},
    ).request
    store.set_dispatch_enabled("project", True)
    dispatch = store.reserve_dispatch(request.id)
    governed = GovernedGeneration(config, store, request, dispatch)
    governed.logs_dir.mkdir(parents=True)
    for sequence in range(1, 501):
        for suffix in ("stdout", "stderr", "command.json"):
            (governed.logs_dir / f"{sequence:04d}-recover.{suffix}").write_bytes(b"x")

    glob_calls = 0
    original = governed._command_log_triples

    def counting_triples():
        nonlocal glob_calls
        glob_calls += 1
        return original()

    governed._command_log_triples = counting_triples
    governed._prune_command_logs()

    assert glob_calls == 1
    remaining = sorted(path.name for path in governed.logs_dir.iterdir())
    assert len(remaining) == 300
    assert remaining[0].startswith("0401-")
    assert remaining[-1].startswith("0500-")
