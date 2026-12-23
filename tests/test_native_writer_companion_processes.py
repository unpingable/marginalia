# SPDX-License-Identifier: Apache-2.0
"""Opt-in composition test against the exact qualified ag-ng/Docket CLIs."""

from __future__ import annotations

from writer_fixtures import generation_writer_lock

import json
import os
import subprocess
import sqlite3
import multiprocessing
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from gov_webui.evidence_store import create_keyring
from gov_webui.generation_boundaries import ag_digest
from gov_webui.generation_store import GenerationStore, LogicalStatus, DispatchStatus
from gov_webui.generation_worker import GovernedGeneration, WorkerConfig


AG_LOOPCTL = os.environ.get("MARGINALIA_TEST_AG_LOOPCTL")
DOCKET = os.environ.get("MARGINALIA_TEST_DOCKET")
pytestmark = pytest.mark.skipif(
    not AG_LOOPCTL or not DOCKET,
    reason="exact companion CLI paths were not supplied",
)


def _executable(path: Path, body: str) -> Path:
    source = Path.cwd() / "src"
    path.write_text(
        f"#!/usr/bin/env python3\nimport sys\nsys.path.insert(0, {str(source)!r})\n" + body,
        encoding="utf-8",
    )
    path.chmod(0o700)
    return path


@pytest.mark.parametrize(
    "proof",
    [
        "normal",
        "paused_provider",
        "local_commit",
        "crash",
        "nonzero",
        "mismatch",
        "timeout",
        "expired",
    ],
)
def test_exact_companions_dispatch_once_and_reopen_settled_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    proof: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    assert AG_LOOPCTL is not None and DOCKET is not None
    from gov_webui.writer_lock import WriterLock

    root_lock = WriterLock(tmp_path, create=True)
    with root_lock.shared():
        pass
    entered = tmp_path / "provider-entered"
    resume = tmp_path / "provider-resume"
    returned = tmp_path / "provider-returned"
    monkeypatch.setenv("TASK5C_RETURNED", str(returned))
    if proof in {"paused_provider", "local_commit", "crash"}:
        monkeypatch.setenv("TASK5C_ENTERED", str(entered))
        monkeypatch.setenv("TASK5C_RESUME", str(resume))
    if proof in {"nonzero", "mismatch", "timeout", "expired"}:
        monkeypatch.setenv("TASK5C_FAILURE", proof)
    monkeypatch.setenv("MARGINALIA_DATA_ROOT", str(tmp_path))
    contexts = tmp_path / "contexts"
    monkeypatch.setenv("MARGINALIA_CONTEXTS_DIR", str(contexts))
    context = contexts / "ctx"
    store = GenerationStore(
        context / "marginalia" / "generation.sqlite",
        writer_lock=generation_writer_lock(context / "marginalia" / "generation.sqlite"),
    )
    request = store.create_request(
        client_request_id="companion-process-witness",
        project_id="project",
        session_id="session",
        expected_revision=0,
        canon_fingerprint=ag_digest("fixture", "canon"),
        guidance_fingerprint=ag_digest("fixture", "guidance"),
        original_model="fixture-model",
        original_route="fixture-route",
        request={"context_id": "ctx", "messages": [], "model": "fixture-model"},
    ).request
    store.set_dispatch_enabled("project", True)
    dispatch = store.reserve_dispatch(request.id)

    secrets = tmp_path_factory.mktemp("native-companion-secrets")
    secrets.chmod(0o700)
    issuer = secrets / "issuer.pk8"
    issuer.write_bytes(
        bytes.fromhex(
            "3051020101300506032b657004220420c226c22f628685cd349518c28eff015f"
            "d216a106bb49534286dceed3202b1c0e81210028d8b71d122a31cfd39f2631"
            "3275119934a021918f5d37d100ad2f27acbaf776"
        )
    )
    issuer.chmod(0o600)
    keyring = secrets / "evidence-keys.json"
    create_keyring(keyring, key_id="fixture-key", key=b"e" * 32)

    programs = tmp_path / "programs"
    programs.mkdir(mode=0o700)
    observation = _executable(
        programs / "observation",
        "from gov_webui.generation_boundaries import observation_main\n"
        "raise SystemExit(observation_main())\n",
    )
    standing = _executable(
        programs / "standing",
        "from gov_webui.generation_boundaries import standing_main\n"
        "raise SystemExit(standing_main())\n",
    )
    docket_standing = _executable(
        programs / "docket-standing",
        "from gov_webui.generation_boundaries import docket_standing_main\n"
        "raise SystemExit(docket_standing_main())\n",
    )
    executor = _executable(
        programs / "executor",
        "import json, sys, traceback\n"
        f"sys.excepthook = lambda *exc: traceback.print_exception(*exc, file=open({str(tmp_path / 'executor-error')!r}, 'w'))\n"
        "from pathlib import Path\n"
        "from writer_fixtures import generation_writer_lock\n"
        "from gov_webui.evidence_store import EncryptedEvidenceStore\n"
        "from gov_webui.generation_executor import ExecutorPlan, GenerationExecutor, "
        "parse_docket_dispatch\n"
        "op, config = sys.argv[1:]\n"
        "plan = ExecutorPlan.from_file(Path(config))\n"
        "if op == 'plan-id':\n"
        " print(plan.identity)\n"
        " raise SystemExit(0)\n"
        "dispatch = parse_docket_dispatch(sys.stdin.buffer.read())\n"
        "from gov_webui.native_writer import NativeHandoff, ENVIRONMENT_KEY\n"
        "import os, time\n"
        "failure = os.environ.get('TASK5C_FAILURE')\n"
        "if failure in {'mismatch', 'expired'}:\n"
        " value = json.loads(os.environ[ENVIRONMENT_KEY])\n"
        " if failure == 'mismatch': value['token'] = 'wrong'\n"
        " else: value['expires_at'] = 0\n"
        " os.environ[ENVIRONMENT_KEY] = json.dumps(value)\n"
        "handoff = NativeHandoff.from_environment(plan.identity, plan.request_digest, plan.marginalia_dispatch_id)\n"
        "if failure == 'timeout': handoff._value['expires_at'] = time.time() + .15\n"
        "evidence = EncryptedEvidenceStore(plan.evidence_root, plan.evidence_keyring, writer_lock=generation_writer_lock(plan.evidence_root))\n"
        "import os, time\n"
        "def provider(payload):\n"
        " assert ENVIRONMENT_KEY not in os.environ\n"
        " if failure == 'nonzero': os._exit(23)\n"
        " if failure == 'timeout': time.sleep(.25)\n"
        " if 'TASK5C_ENTERED' in os.environ:\n"
        "  Path(os.environ['TASK5C_ENTERED']).touch()\n"
        "  deadline = time.monotonic() + 20\n"
        "  while not Path(os.environ['TASK5C_RESUME']).exists():\n"
        "   if time.monotonic() >= deadline: raise TimeoutError('proof resume absent')\n"
        "   time.sleep(0.01)\n"
        " Path(os.environ.get('TASK5C_RETURNED', '/tmp/unused-provider-return')).touch()\n"
        " return {'content': 'qualified fixture response', 'request': payload}\n"
        "provider_dispatch = 'sha256:' + 'a' * 64\n"
        "exact = 'sha256:' + 'b' * 64\n"
        "class DurableProvider:\n"
        " def prepare(self, payload, **identity): return {'schema': 'fixture', 'dispatch': provider_dispatch}\n"
        " def execute(self, transaction, **identity):\n"
        "  provider({})\n"
        "  return self.fetch(provider_dispatch, **identity)\n"
        " def fetch(self, dispatch, **identity):\n"
        "  assert ENVIRONMENT_KEY not in os.environ\n"
        "  return {'content': 'qualified fixture response', 'outcome': 'authored', 'provider_evidence': {'dispatch': provider_dispatch, 'exact_event_stream': exact, 'event_stream': 'fixture'}}\n"
        " def acknowledge(self, *args): assert ENVIRONMENT_KEY not in os.environ\n"
        "runner = GenerationExecutor(plan, writer_lock=generation_writer_lock(plan.generation_store), native_handoff=handoff, provider=DurableProvider(), "
        "evidence_writer=evidence.write)\n"
        "outcome = runner.execute(dispatch) if op == 'execute' else runner.reconcile(dispatch)\n"
        "handoff.finish()\n"
        "print(json.dumps(outcome.to_dict(), sort_keys=True, separators=(',', ':')))\n",
    )
    providerctl = _executable(programs / "providerctl", "raise SystemExit(0)\n")
    providerctl_config = programs / "providerctl.toml"
    providerctl_config.write_text("fixture", encoding="utf-8")
    model_config = programs / "providers.json"
    model_config.write_text("{}", encoding="utf-8")
    config = WorkerConfig(
        contexts_root=contexts,
        ag_loopctl=Path(AG_LOOPCTL),
        docket=Path(DOCKET),
        observation_resolver=observation,
        standing_resolver=standing,
        docket_standing_resolver=docket_standing,
        executor=executor,
        providerctl=providerctl,
        providerctl_config=providerctl_config,
        model_config=model_config,
        issuer_key=issuer,
        evidence_keyring=keyring,
    )
    governed = GovernedGeneration(config, store, request, dispatch)

    governed.prepare()
    from gov_webui.native_writer import (
        NativeHandoffError,
        pending_native_intents,
        native_verification_ready,
        session_alive,
    )

    if proof in {"nonzero", "mismatch", "timeout", "expired", "crash"}:
        if proof == "crash":
            worker = multiprocessing.get_context("fork").Process(target=governed.drive)
            worker.start()
            try:
                deadline = time.monotonic() + 10
                while not entered.exists():
                    assert time.monotonic() < deadline
                    time.sleep(0.01)
                assert not native_verification_ready(tmp_path)
                worker.kill()
                worker.join(timeout=5)
                assert worker.exitcode == -9
            finally:
                resume.touch()
                if worker.is_alive():
                    worker.kill()
                    worker.join(timeout=5)
            deadline = time.monotonic() + 10
            while any(session_alive(i["native_session"]) for i in pending_native_intents(tmp_path)):
                assert time.monotonic() < deadline
                time.sleep(0.01)
        else:
            # Docket may absorb a nonzero executor and still return native rc=0.
            # Even then no intent can be discharged without exact closure.
            try:
                assert governed.drive() == "reconciliation_required"
            except NativeHandoffError:
                pass
        assert not native_verification_ready(tmp_path)
        assert pending_native_intents(tmp_path)
        # Real Docket may publish an indeterminate outcome after coordination
        # dies. The durable intent, not an imaginary crash-proof lock, fences it.
        with sqlite3.connect(
            (context / "marginalia/docket-state/state.sqlite").resolve().as_uri() + "?mode=ro",
            uri=True,
        ) as native:
            assert (
                native.execute("SELECT status FROM governed_loop_attempt").fetchone()[0]
                == "indeterminate"
            )
        if proof in {"nonzero", "crash"}:
            monkeypatch.delenv("TASK5C_FAILURE", raising=False)
            # Existing exact recover -> executor reconcile/fetch, never redispatch.
            reopened = GenerationStore(store.path, writer_lock=generation_writer_lock(store.path))
            recovered = GovernedGeneration(config, reopened, request, dispatch)
            result = recovered.drive()
            if result == "reconciliation_required":
                result = GovernedGeneration(
                    config,
                    GenerationStore(store.path, writer_lock=generation_writer_lock(store.path)),
                    request,
                    dispatch,
                ).drive()
            assert result == "settled_observation_required"
            assert native_verification_ready(tmp_path)
            assert len(reopened.list_dispatches(request.id)) == 1
            assert reopened.get_request(request.id).status is LogicalStatus.CANDIDATE
        return
    if proof == "normal":
        result = governed.drive()
        assert result == "settled_observation_required", (
            (tmp_path / "executor-error").read_text()
            if (tmp_path / "executor-error").exists()
            else store.get_request(request.id)
        )
    else:
        observer_entered = tmp_path / "exclusive-entered"
        observer_release = tmp_path / "exclusive-release"
        observer_code = """
import sys, time
from pathlib import Path
from gov_webui.writer_lock import WriterLock
with WriterLock(Path(sys.argv[1]), create=False, timeout_seconds=1).exclusive():
    Path(sys.argv[2]).touch()
    deadline = time.monotonic() + 20
    while not Path(sys.argv[3]).exists():
        if time.monotonic() >= deadline: raise TimeoutError('observer release absent')
        time.sleep(0.01)
"""

        def wait_file(path):
            deadline = time.monotonic() + 10
            while not path.exists():
                assert time.monotonic() < deadline, f"missing handshake: {path}"
                time.sleep(0.01)

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(governed.drive)
            observer = None
            try:
                wait_file(entered)
                observer = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        observer_code,
                        str(tmp_path),
                        str(observer_entered),
                        str(observer_release),
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                wait_file(observer_entered)
                assert not future.done(), "provider did not remain paused"
                from gov_webui.native_writer import (
                    pending_native_intents,
                    native_verification_ready,
                )

                assert pending_native_intents(tmp_path)
                assert not native_verification_ready(tmp_path)
                if proof == "paused_provider":
                    observer_release.touch()
                    assert observer.wait(timeout=3) == 0
                    resume.touch()
                    assert future.result(timeout=10) == "settled_observation_required"
                else:
                    # Executor is allowed to return while an exclusive capture owns
                    # the root. Companion outcome/campaign commits must then wait.
                    docket_database = context / "marginalia/docket-state/state.sqlite"

                    def docket_status():
                        with sqlite3.connect(
                            docket_database.resolve().as_uri() + "?mode=ro", uri=True
                        ) as db:
                            return db.execute(
                                "SELECT status FROM governed_loop_attempt"
                            ).fetchone()[0]

                    before = docket_status()
                    assert before == "accepted"
                    resume.touch()
                    completed_while_exclusive = False
                    try:
                        future.result(timeout=2)
                        completed_while_exclusive = True
                    except TimeoutError:
                        pass
                    wait_file(returned)
                    assert store.get_dispatch(dispatch.id).status is DispatchStatus.EXECUTING
                    assert not list((context / "marginalia/generation-evidence/blobs").iterdir())
                    after = docket_status()
                    assert after == "accepted"
                    print(f"Docket status under exclusive observer: {before} -> {after}")
                    assert not completed_while_exclusive, (
                        "Docket outcome and AG campaign committed while an independent "
                        "exclusive data-root observer still owned the lock"
                    )
            finally:
                resume.touch()
                observer_release.touch()
                if observer is not None:
                    stdout, stderr = observer.communicate(timeout=5)
                    assert observer.returncode == 0, stderr.decode()
                assert future.result(timeout=10) == "settled_observation_required"

    from gov_webui.native_writer import native_verification_ready

    assert native_verification_ready(tmp_path)
    assert store.get_request(request.id).status is LogicalStatus.CANDIDATE
    assert (
        GovernedGeneration(config, store, request, dispatch).drive()
        == "settled_observation_required"
    )
    assert len(store.list_dispatches(request.id)) == 1
    # IPC capability metadata never becomes durable executor/provider custody.
    from gov_webui.native_writer import ENVIRONMENT_KEY

    assert ENVIRONMENT_KEY not in store.dispatch_payload(dispatch.id)
    for path in governed.logs_dir.iterdir():
        if path.is_file():
            assert ENVIRONMENT_KEY.encode() not in path.read_bytes()
            assert b'"handoff_id"' not in path.read_bytes()
    assert len(list(governed.logs_dir.glob("*-*.command.json"))) >= 8
