"""Real report/policy/registry/enrollment tests, with native execution substituted.

No issuer credential, C1 execution, model, Docker or deployment is used. Dummy
transport files are inert fixture bytes and are never executed. Process-death
cases execute only the installed local atomic publication helper.
"""

from writer_fixtures import generation_writer_lock

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from gov_webui.incident_store import IncidentStore
from gov_webui.remediation_boundaries import RemediationRefusal, canonical, json_digest, read_json
from gov_webui.remediation_controllers import ControllerRefusal
from gov_webui.remediation_driver import RemediationActionDriver
from gov_webui.remediation_policy import RemediationPolicy, content_digest, function_span
from gov_webui.remediation_store import RemediationConflict
from gov_webui.remediation_worker import RemediationWorker
from test_incidents import _failed_request, product_client as _product_client

product_client = _product_client


H = "sha256:" + "a" * 64
BASELINE = "b" * 40


def private_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical(value) + b"\n")
    path.chmod(0o600)


@pytest.fixture
def enrolled(tmp_path, monkeypatch):
    baseline, reference = tmp_path / "baseline", tmp_path / "reference"
    for root in (baseline, reference):
        root.mkdir()
    good = b"def parse(value):\n    return value\n"
    bad = b"def parse(value):\n    return None\n"
    for root, raw in ((baseline, bad), (reference, good)):
        (root / "parser.py").write_bytes(raw)
        (root / "parser.py").chmod(0o644)
    state = tmp_path / "authority"
    policy_data = {
        "schema": "marginalia.remediation-policy/v1",
        "policy_id": "worker-unit-enrollment",
        "repository": {"path": str(baseline), "baseline_revision": BASELINE, "baseline_image": H},
        "reference": {"path": str(reference), "revision": "c" * 40},
        "source_inventory": [{"path": "parser.py", "sha256": content_digest(bad), "mode": "0644"}],
        "public_files": ["parser.py"],
        "repair": {
            "file": "parser.py",
            "symbol": "parse",
            "reference_source_sha256": content_digest(good),
            "reference_function_sha256": content_digest(function_span(good, "parse")[2]),
        },
        "controllers": {
            k: H for k in ("agent", "reproduce", "qualify", "build", "deploy", "verify", "rollback")
        },
        "target": {
            "id": "unit-target",
            "services": ["app", "worker"],
            "predecessor_image": H,
            "profile_sha256": H,
        },
        "suites": [{"id": "frozen", "runner_sha256": H, "image_digest": H}],
        "model_route": {
            "context_id": "unit-remediation",
            "session_namespace": "unit-job",
            "model_alias": "glm",
            "provider_id": "openrouter",
            "model_id": "z-ai/glm-5.3",
            "endpoint_base_url": "https://openrouter.ai/api/v1",
        },
        "budgets": dict(
            zip(
                [
                    "max_attempts",
                    "max_actions",
                    "max_model_calls",
                    "max_tokens",
                    "max_runtime_seconds",
                    "max_incident_bytes",
                    "max_event_bytes",
                    "max_source_bytes",
                    "max_patch_bytes",
                    "max_witness_bytes",
                    "max_storage_bytes",
                    "lease_seconds",
                ],
                [3, 64, 8, 16000, 5, 64000, 64000, 100000, 10000, 16384, 2000000, 60],
                strict=True,
            )
        ),
        "witness_directory": "tests/remediation_witness",
        "max_witness_files": 4,
    }
    policy = RemediationPolicy.from_bytes(canonical(policy_data))
    policy_path = tmp_path / "operator-policy.json"
    private_json(policy_path, policy_data)
    pipeline = {
        "schema": "marginalia.remediation-pipeline-profile/v1",
        "policy_path": str(policy_path),
        "jobs_root": str(state / "jobs"),
        "runner_root": str(tmp_path / "runner"),
        "suite_profiles": {},
        "provider": {},
        "build_parent_image": H,
        "target_profile_path": str(tmp_path / "target.json"),
        "target_profile_digest": H,
    }
    pipeline_path = tmp_path / "pipeline.json"
    private_json(pipeline_path, pipeline)
    transport = {}
    for name in ("ag_loopctl", "docket", "issuer_key"):
        path = tmp_path / ("inert-" + name)
        path.write_bytes(
            b"#!/bin/false\n" if name != "issuer_key" else b"inert fixture; not a credential\n"
        )
        path.chmod(0o700 if name != "issuer_key" else 0o600)
        transport[name] = str(path)
    transport["python"] = sys.executable
    context = tmp_path / "synthetic-context"
    context.mkdir(mode=0o700)
    incidents = IncidentStore(context, "project-1", writer_lock=generation_writer_lock(context))
    configuration = {
        "schema": "marginalia.remediation-worker/v1",
        "trigger_mode": "operator_discovery",  # historical discovery cases only
        "policy_path": str(policy_path),
        "policy_digest": policy.digest,
        "state_root": str(state),
        "registry": str(state / "registry.sqlite"),
        "pipeline_profile_path": str(pipeline_path),
        "pipeline_profile_digest": content_digest(pipeline_path.read_bytes()),
        "transport": transport,
        "native_budget": {"retry_limit": 1, "probe_limit": 1, "escalation_limit": 0},
        "command_timeout_seconds": 2,
        "reports": [{"path": str(incidents.root / "reports"), "project_id": "project-1"}],
        "max_reports_per_scan": 16,
        "max_jobs_per_cycle": 4,
        "poll_seconds": 1,
    }
    config = tmp_path / "worker.json"
    private_json(config, configuration)
    calls = []
    control = {"uncertain": False, "entered": None, "release": None}

    def execute(driver, kind, bindings, job_id, owner, generation):
        # Exercise the real enrollment reader and all its content bindings;
        # substitute only the native effect that would follow its validation.
        _, runtime, _, _ = driver._profile(job_id)
        calls.append((job_id, kind, copy.deepcopy(bindings)))
        if control["entered"] is not None:
            control["entered"].set()
            assert control["release"].wait(3), "bounded concurrent-worker fixture timed out"
        assert kind == "reproduce", "NOT_REPRODUCED unit fixture must never proceed to agent"
        job = driver.store.snapshot(job_id)
        aid = hashlib.sha256((job_id + kind).encode()).hexdigest()
        descriptor = {
            "plan": {
                "schema": "marginalia.remediation-action-plan/v1",
                "job_id": job_id,
                "action_id": aid,
                "action_kind": kind,
                "owner_generation": generation,
                "admission_digest": runtime.admission_digest,
                "incident_digest": job["incident_digest"],
                "policy_digest": policy.digest,
                "subject": "synthetic-unit",
                "scope": "enrolled-unit",
                "executor_profile_digest": runtime.executor_profile_digest,
                "limits_digest": runtime.limits_digest,
                "detail": {
                    "schema": "marginalia.remediation-action-detail/v1",
                    "role": kind,
                    "descriptor_digest": H,
                },
            },
            "producer": {"kind": "native-unit-substitution", "identity": aid},
        }
        driver.store.record_action_intent(job_id, owner, generation, aid, kind, descriptor)
        result = {
            "outcome": "uncertain" if control["uncertain"] else "succeeded",
            "producer": descriptor["producer"],
            "receipt_digest": H,
            "facts": {
                "execution_terminal": not control["uncertain"],
                "classification": "NOT_REPRODUCED",
                "baseline_reproduced": False,
            },
        }
        driver.store.record_action_result(job_id, owner, generation, aid, result)
        return {"action_id": aid, **result}

    monkeypatch.setattr(RemediationActionDriver, "execute_authorized_action", execute)
    monkeypatch.setattr(RemediationActionDriver, "inspect_authorized_action", lambda *args: None)
    monkeypatch.setattr(
        RemediationActionDriver,
        "inspect_current_target",
        lambda *args: pytest.fail("No deployment expected"),
    )

    def report(handle="report-1", occurrence="gen-1", build=BASELINE, note="Synthetic report only"):
        return incidents.submit(
            handle,
            {"project_id": "project-1", "session_id": "session-1", "occurrence_id": occurrence},
            note,
            {"build_sha": build, "image_digest": H},
        )

    return dict(
        config=config,
        configuration=configuration,
        policy=policy,
        policy_path=policy_path,
        pipeline_path=pipeline_path,
        pipeline=pipeline,
        state=state,
        baseline=baseline,
        incidents=incidents,
        calls=calls,
        control=control,
        report=report,
    )


def test_actual_report_enrollment_native_substitution_and_terminal_dedup(enrolled):
    e = enrolled
    report = e["report"]()
    raw = e["incidents"]._path(report["incident_id"]).read_bytes()
    worker = RemediationWorker(e["config"])
    result = worker.cycle()
    assert result["new_reports"] == 1 and result["results"][0]["status"] == "NOT_REPRODUCED"
    job = worker.store.jobs()[0]
    root = e["state"] / "jobs" / job["job_id"]
    assert worker.store.original_incident(report["incident_id"]) == raw
    assert worker.store.snapshot(job["job_id"])["policy_digest"] == e["policy"].digest
    for name in (
        "admission.json",
        "runtime-config.json",
        "executor-profile.json",
        "operator-job-profile.json",
    ):
        assert (root / name).stat().st_mode & 0o777 == 0o600 and (root / name).stat().st_nlink == 1
        read_json(root / name)
    for name in (
        "observation_resolver",
        "standing_resolver",
        "docket_standing_resolver",
        "executor",
    ):
        assert (root / name).stat().st_mode & 0o777 == 0o700
        assert report["testimony"]["text"].encode() not in (root / name).read_bytes()
    assert worker.cycle()["results"] == [] and len(e["calls"]) == 1


def test_exhausted_reclaimed_worker_closes_for_review_without_restarting_effects(enrolled):
    e = enrolled
    report = e["report"]()
    worker = RemediationWorker(e["config"])
    worker.discover()
    job = worker.store.jobs()[0]
    original = worker.store.original_incident(report["incident_id"])
    for number in range(worker.store.max_attempts):
        owner = "departed-owner-" + str(number)
        claimed = worker.store.claim(job["job_id"], owner, 60)
        worker.store.release(job["job_id"], owner, claimed["owner_generation"])
    result = worker.cycle()
    assert result["results"][0]["status"] == "HUMAN_REVIEW_REQUIRED"
    assert result["results"][0]["human_review_required"] is True and e["calls"] == []
    after = worker.store.snapshot(job["job_id"])
    assert after["attempts"] == worker.store.max_attempts
    assert after["owner_generation"] == worker.store.max_attempts
    assert worker.store.original_incident(report["incident_id"]) == original
    assert worker.cycle()["results"] == [] and e["calls"] == []


def test_multiple_report_handles_share_one_occurrence_and_first_original(enrolled):
    first = enrolled["report"]()
    second = enrolled["report"]("report-2", note="Another observation")
    worker = RemediationWorker(enrolled["config"])
    worker.cycle()
    assert len(worker.store.jobs()) == 1 and len(enrolled["calls"]) == 1
    job = worker.store.jobs()[0]
    assert job["original_report_id"] in {first["incident_id"], second["incident_id"]}
    assert (
        worker.store.original_incident(first["incident_id"])
        == enrolled["incidents"]._path(first["incident_id"]).read_bytes()
    )
    assert (
        worker.store.original_incident(second["incident_id"])
        == enrolled["incidents"]._path(second["incident_id"]).read_bytes()
    )


@pytest.mark.parametrize("build", [None, "d" * 40])
def test_unproved_capture_source_requires_review_with_no_native_execution(enrolled, build):
    report = enrolled["report"](build=build)
    worker = RemediationWorker(enrolled["config"])
    result = worker.cycle()
    assert result["results"][0]["status"] == "HUMAN_REVIEW_REQUIRED" and enrolled["calls"] == []
    assert (
        worker.store.original_incident(report["incident_id"])
        == enrolled["incidents"]._path(report["incident_id"]).read_bytes()
    )
    assert worker.cycle()["results"] == []


@pytest.mark.parametrize(
    "variant",
    [
        "file_symlink",
        "directory_symlink",
        "parent_directory_symlink",
        "filename",
        "project",
        "hash",
        "mode",
    ],
)
def test_report_substitution_refuses_before_native_execution(enrolled, variant, tmp_path):
    report = enrolled["report"]()
    original = enrolled["incidents"]._path(report["incident_id"])
    if variant == "file_symlink":
        copy_path = tmp_path / "report-copy.json"
        copy_path.write_bytes(original.read_bytes())
        copy_path.chmod(0o600)
        original.unlink()
        original.symlink_to(copy_path)
    elif variant == "directory_symlink":
        parent = original.parent
        renamed = parent.with_name("reports-real")
        parent.rename(renamed)
        parent.symlink_to(renamed)
    elif variant == "parent_directory_symlink":
        parent = enrolled["incidents"].context_root
        renamed = parent.with_name("context-real")
        parent.rename(renamed)
        parent.symlink_to(renamed)
    elif variant == "filename":
        original.rename(original.with_name("incident-substituted.json"))
    elif variant in {"project", "hash"}:
        value = json.loads(original.read_bytes())
        value["project_id"] = "different-project"
        if variant == "project":
            value["envelope_sha256"] = content_digest(
                canonical({k: v for k, v in value.items() if k != "envelope_sha256"})
            )[7:]
        private_json(original, value)
    else:
        original.chmod(0o644)
    worker = RemediationWorker(enrolled["config"])
    with pytest.raises((ControllerRefusal, RemediationConflict, ValueError)):
        worker.cycle()
    assert enrolled["calls"] == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_reports_per_scan", True),
        ("max_jobs_per_cycle", 0),
        ("poll_seconds", 301),
        ("command_timeout_seconds", True),
        ("command_timeout_seconds", 6),
        ("native_budget", {"retry_limit": True, "probe_limit": 1, "escalation_limit": 0}),
        ("native_budget", {"retry_limit": 1, "probe_limit": 1, "escalation_limit": 65}),
        ("native_budget", {}),
        ("unknown_field", "not admitted"),
    ],
)
def test_closed_configuration_rejects_bad_budgets_before_native(enrolled, field, value):
    config = copy.deepcopy(enrolled["configuration"])
    config[field] = value
    private_json(enrolled["config"], config)
    with pytest.raises(ControllerRefusal):
        RemediationWorker(enrolled["config"])
    assert enrolled["calls"] == []


def test_registry_cannot_be_created_in_enrolled_source(enrolled):
    forbidden = enrolled["baseline"] / "authority.sqlite"
    config = copy.deepcopy(enrolled["configuration"])
    config["registry"] = str(forbidden)
    private_json(enrolled["config"], config)
    with pytest.raises(ControllerRefusal):
        RemediationWorker(enrolled["config"])
    assert not forbidden.exists()


@pytest.mark.parametrize("role", ["configuration", "pipeline"])
def test_operator_file_parent_symlink_refuses_before_native(enrolled, tmp_path, role):
    actual = tmp_path / "ordinary-operator"
    actual.mkdir()
    alias = tmp_path / "operator-alias"
    alias.symlink_to(actual, target_is_directory=True)
    if role == "configuration":
        private_json(actual / "worker.json", enrolled["configuration"])
        with pytest.raises((ControllerRefusal, ValueError, OSError)):
            RemediationWorker(alias / "worker.json")
        assert not enrolled["state"].exists()
    else:
        enrolled["report"]()
        private_json(actual / "pipeline.json", enrolled["pipeline"])
        configuration = copy.deepcopy(enrolled["configuration"])
        configuration["pipeline_profile_path"] = str(alias / "pipeline.json")
        configuration["pipeline_profile_digest"] = content_digest(
            (actual / "pipeline.json").read_bytes()
        )
        private_json(enrolled["config"], configuration)
        worker = RemediationWorker(enrolled["config"])
        with pytest.raises((ControllerRefusal, ValueError, OSError)):
            worker.cycle()
    assert enrolled["calls"] == []


@pytest.mark.parametrize("variant", ["wrong_hash", "unknown_field", "wrong_target"])
def test_pipeline_enrollment_refuses_wrong_identity_before_native(enrolled, variant):
    enrolled["report"]()
    if variant == "wrong_hash":
        enrolled["pipeline_path"].write_bytes(b"{}\n")
    else:
        pipeline = copy.deepcopy(enrolled["pipeline"])
        pipeline["unexpected" if variant == "unknown_field" else "target_profile_digest"] = (
            H if variant == "unknown_field" else "sha256:" + "d" * 64
        )
        private_json(enrolled["pipeline_path"], pipeline)
        config = copy.deepcopy(enrolled["configuration"])
        config["pipeline_profile_digest"] = content_digest(enrolled["pipeline_path"].read_bytes())
        private_json(enrolled["config"], config)
    worker = RemediationWorker(enrolled["config"])
    with pytest.raises(ControllerRefusal):
        worker.cycle()
    assert enrolled["calls"] == []


def test_enrollment_lost_ack_before_workflow_recovers_exact_original(enrolled, monkeypatch):
    enrolled["report"]()
    worker = RemediationWorker(enrolled["config"])
    original = worker.enroll
    lost = [False]

    def enroll(job):
        original(job)
        if not lost[0]:
            lost[0] = True
            raise RuntimeError("substitution: enrollment ack lost")

    monkeypatch.setattr(worker, "enroll", enroll)
    with pytest.raises(RuntimeError, match="ack lost"):
        worker.cycle()
    assert enrolled["calls"] == [] and len(worker.store.jobs()) == 1
    replacement = RemediationWorker(enrolled["config"])
    assert replacement.cycle()["results"][0]["status"] == "NOT_REPRODUCED"
    assert len(enrolled["calls"]) == 1


def test_concurrent_workers_cannot_both_enter_native_execution(enrolled):
    enrolled["report"]()
    first = RemediationWorker(enrolled["config"])
    second = RemediationWorker(enrolled["config"])
    entered, release = threading.Event(), threading.Event()
    enrolled["control"].update(entered=entered, release=release)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(first.cycle)
        try:
            assert entered.wait(2)
            with pytest.raises(ControllerRefusal, match="worker|allocation"):
                second.cycle()
        finally:
            release.set()
        assert pending.result(timeout=3)["results"][0]["status"] == "NOT_REPRODUCED"
    assert len(enrolled["calls"]) == 1


def test_unsettled_existing_job_blocks_independent_job_after_owner_expiry(enrolled):
    enrolled["report"]()
    first = RemediationWorker(enrolled["config"])
    now = [1000.0]
    first.store.clock = lambda: now[0]
    enrolled["control"]["uncertain"] = True
    assert first.cycle()["results"][0]["status"] == "RECONCILIATION_REQUIRED"
    enrolled["report"]("report-2", "gen-2")
    second = RemediationWorker(enrolled["config"])
    second.store.clock = lambda: now[0] + 61
    assert second.cycle()["results"][0]["status"] == "RECONCILIATION_REQUIRED"
    assert len(enrolled["calls"]) == 1 and len(second.store.jobs()) == 2
    assert all(job["status"] == "OPEN" for job in second.store.jobs())


def test_scan_budget_counts_all_entries_and_refuses_before_unbounded_enrollment(enrolled):
    enrolled["report"]()
    enrolled["report"]("report-2", "gen-2")
    config = copy.deepcopy(enrolled["configuration"])
    config["max_reports_per_scan"] = 1
    private_json(enrolled["config"], config)
    worker = RemediationWorker(enrolled["config"])
    with pytest.raises(ControllerRefusal, match="scan budget"):
        worker.cycle()
    assert enrolled["calls"] == [] and worker.store.jobs() == []


@pytest.mark.parametrize("kind", ["wrapper", "json", "incident"])
def test_process_loss_immediately_after_publication_leaves_one_inode_name_and_retries(
    tmp_path, kind
):
    final = tmp_path / ("executor" if kind == "wrapper" else "fact.json")
    if kind == "incident":
        final = IncidentStore(
            tmp_path / "context",
            "project-1",
            writer_lock=generation_writer_lock(tmp_path / "context"),
        )._path("incident-" + hashlib.sha256(b"project-1\0unit-handle").hexdigest()[:32])
    # Source helper location is operator-installed, not fixture source selection.
    code = """import os,sys
from pathlib import Path
from gov_webui import remediation_controllers as c
from gov_webui import incident_store as i
from gov_webui.remediation_worker import _executable
original=i.rename_no_replace if sys.argv[2]=='incident' else c._publish_fact
def stop_after_publish(*args,**kwargs):
 original(*args,**kwargs);os._exit(73)
c._publish_fact=stop_after_publish
i.rename_no_replace=stop_after_publish
p=Path(sys.argv[1])
if sys.argv[2]=='wrapper':_executable(p,b'#!inert-unit-fixture\\n')
elif sys.argv[2]=='json':c.install(p,{'schema':'synthetic-unit/v1'})
else:i.IncidentStore(p.parents[3],'project-1',writer_lock=__import__('writer_fixtures').generation_writer_lock(p)).submit('unit-handle',{'occurrence_id':'gen-1','session_id':'session-1','project_id':'project-1'},'synthetic-note',{'build_sha':'b'*40})
"""
    p = subprocess.run(
        [sys.executable, "-c", code, str(final), kind],
        capture_output=True,
        timeout=5,
        env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
    )
    assert p.returncode == 73, p.stderr.decode()
    original = final.stat()
    assert original.st_nlink == 1
    from gov_webui.remediation_controllers import install
    from gov_webui.remediation_worker import _executable

    if kind == "wrapper":
        _executable(final, b"#!inert-unit-fixture\n")
    elif kind == "json":
        install(final, {"schema": "synthetic-unit/v1"})
        read_json(final)
    else:
        store = IncidentStore(
            tmp_path / "context",
            "project-1",
            writer_lock=generation_writer_lock(tmp_path / "context"),
        )
        prior = store.get(final.stem)
        retried = store.submit(
            "unit-handle", prior["source"], "synthetic-note", {"build_sha": BASELINE}
        )
        assert retried == prior
    assert final.stat().st_ino == original.st_ino and final.stat().st_nlink == 1
    assert not list(tmp_path.glob(".remediation-fact-*"))


@pytest.mark.parametrize("case", ["eligible", "wrong_source", "unchanged_function", "not_enrolled"])
def test_user_invoked_attempt_http_worker_and_status(enrolled, product_client, monkeypatch, case):
    """Real HTTP/request/worker/admission/store gates; native effects are substituted.

    This bounded trigger test does not claim a fresh real-provider deployment.
    """
    from gov_webui.remediation_intake import report_status
    from gov_webui.remediation_workflow import operator_view
    from test_remediation_workflow import UnitFixtureDriver

    e = enrolled
    client, adapter = product_client
    monkeypatch.setattr(
        adapter,
        "deployment_metadata",
        lambda: {"build_sha": "d" * 40 if case == "wrong_source" else BASELINE},
    )
    monkeypatch.setenv("MARGINALIA_USER_REPAIR_ENROLLED", "0" if case == "not_enrolled" else "1")
    session, generation, _ = _failed_request(client, adapter, monkeypatch)
    params = dict(
        project_id="default", session_id=session["id"], occurrence_id=generation["request_id"]
    )
    captured = client.post(
        "/v1/incidents", json={**params, "client_report_id": "user-attempt"}
    ).json()
    incidents = adapter._get_incident_store("default")
    raw = incidents._path(captured["incident_id"]).read_bytes()
    other = incidents.submit(
        "unrequested-report",
        {**captured["source"], "occurrence_id": "unrequested"},
        "isolated second incident",
        {"build_sha": BASELINE},
    )
    (incidents.root / "status").mkdir(mode=0o700)
    cfg = {
        **e["configuration"],
        "trigger_mode": "user_invoked",
        "reports": [{"project_id": "default", "path": str(incidents.root / "reports")}],
    }
    if case == "unchanged_function":
        good = (Path(e["policy"].data["reference"]["path"]) / "parser.py").read_bytes()
        (e["baseline"] / "parser.py").write_bytes(good)
        policy = e["policy"].data
        policy["source_inventory"][0]["sha256"] = content_digest(good)
        private_json(e["policy_path"], policy)
        cfg["policy_digest"] = RemediationPolicy.from_bytes(canonical(policy)).digest
    private_json(e["config"], cfg)
    worker = RemediationWorker(e["config"], writer_lock=adapter._get_writer_lock())
    assert worker.cycle()["results"] == [] and e["calls"] == []
    assert not worker.store.jobs()  # capture alone never enrolls a job
    url = "/v1/incidents/" + captured["incident_id"] + "/attempt-repair"
    requested = client.post(url, json=params)
    assert requested.status_code == 200, requested.text
    assert requested.json()["repair_requested"] is True
    request_path = incidents.root / "repair-requests" / (captured["incident_id"] + ".json")
    request_bytes = request_path.read_bytes()
    assert client.post(url, json=params).status_code == 200
    assert request_path.read_bytes() == request_bytes
    driver = UnitFixtureDriver(worker.policy, worker.store)
    progress = []

    def execute(kind, bindings, job_id, owner, generation):
        worker.driver._profile(job_id)  # actual installed enrollment reader
        progress.append(
            report_status(incidents.root, "default", session["id"], params["occurrence_id"])[
                "status"
            ]
        )
        return driver.execute(kind, bindings, job_id, owner, generation)

    worker.driver.execute_authorized_action = execute
    worker.workflow.inspect_current_target = lambda facts: True  # existing state-machine substitute
    result = worker.cycle()
    status = client.get("/v1/incidents/status", params=params).json()
    if case == "eligible":
        assert result["results"][0]["status"] == "REPAIRED_AND_VERIFIED"
        assert status["status"] == "fixed"
        assert progress == [
            "investigating",
            "repairing",
            "repairing",
            "repairing",
            "repairing",
            "verifying",
        ]
        view = operator_view(worker.store)["jobs"][0]
        assert len(view["user_requests"]) == 1
        assert view["user_requests"][0]["request"]["initiator"] == {
            "kind": "household_session",
            "id": session["id"],
            "channel": "household_ui",
        }
        assert view["status"] == "REPAIRED_AND_VERIFIED"
        assert worker.store.deployment_slot() is None
    else:
        assert status["status"] == "needs_review" and not driver.calls
        if case == "not_enrolled":
            assert result["results"] == [] and not worker.store.jobs()
        else:
            assert result["results"][0]["status"] == "HUMAN_REVIEW_REQUIRED"
    calls = len(driver.calls)
    worker.cycle()
    assert len(driver.calls) == calls
    assert incidents._path(captured["incident_id"]).read_bytes() == raw
    assert not (incidents.root / "repair-requests" / (other["incident_id"] + ".json")).exists()
    assert len(worker.store.jobs()) <= 1
    assert "PRIVATE" not in json.dumps(status)
    assert client.post(url, json={**params, "session_id": "another-session"}).status_code == 404
    assert (
        client.post(url, json={**params, "occurrence_id": "another-occurrence"}).status_code == 404
    )
    assert client.post(url, json={**params, "policy_path": "/arbitrary"}).status_code == 422


def test_user_request_duplicate_concurrency_uses_existing_exclusion(enrolled):
    e = enrolled
    cfg = {**e["configuration"], "trigger_mode": "user_invoked"}
    private_json(e["config"], cfg)
    report = e["report"]()
    (e["incidents"].root / "status").mkdir(mode=0o700)
    e["incidents"].request_repair(report["incident_id"], "session-1", "gen-1", enrolled=True)
    first, second = RemediationWorker(e["config"]), RemediationWorker(e["config"])
    entered, release = threading.Event(), threading.Event()
    e["control"].update(entered=entered, release=release)
    with ThreadPoolExecutor(max_workers=1) as pool:
        active = pool.submit(first.cycle)
        try:
            assert entered.wait(3)
            with pytest.raises(ControllerRefusal, match="another enrolled worker"):
                second.cycle()
        finally:
            release.set()
        assert active.result(timeout=3)["results"][0]["status"] == "NOT_REPRODUCED"
    assert second.cycle()["results"] == [] and len(e["calls"]) == 1


@pytest.mark.parametrize("mutation", ["missing", "changed"])
def test_user_request_loss_preserves_inspection_only_recovery(enrolled, monkeypatch, mutation):
    e = enrolled
    private_json(e["config"], {**e["configuration"], "trigger_mode": "user_invoked"})
    report = e["report"]()
    (e["incidents"].root / "status").mkdir(mode=0o700)
    e["incidents"].request_repair(report["incident_id"], "session-1", "gen-1", enrolled=True)
    e["control"]["uncertain"] = True
    worker = RemediationWorker(e["config"])
    assert worker.cycle()["results"][0]["status"] == "RECONCILIATION_REQUIRED"
    path = e["incidents"].root / "repair-requests" / (report["incident_id"] + ".json")
    if mutation == "missing":
        path.unlink()
    else:
        request = json.loads(path.read_bytes())
        request["report_sha256"] = "a" * 64
        private_json(path, request)
    inspections = []
    monkeypatch.setattr(
        worker.driver, "inspect_authorized_action", lambda a: inspections.append(a["action_id"])
    )
    assert worker.cycle()["results"][0]["status"] == "RECONCILIATION_REQUIRED"
    assert len(inspections) == 1 and len(e["calls"]) == 1


@pytest.mark.parametrize(
    "classification",
    ["already_canonical", "upstream_candidate", "local_exception", "reverted", "lost_ack"],
)
def test_verified_user_repair_records_canonical_source_without_promotion(
    enrolled, monkeypatch, classification
):
    from gov_webui.remediation_workflow import operator_view
    from test_remediation_workflow import UnitFixtureDriver

    e = enrolled
    report = e["report"]()
    (e["incidents"].root / "status").mkdir(mode=0o700)
    e["incidents"].request_repair(report["incident_id"], "session-1", "gen-1", enrolled=True)
    canonical = e["state"].parent / "canonical"
    canonical.mkdir()

    def git(root, *args):
        return subprocess.check_output(
            ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-C", str(root), *args],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()

    git(canonical, "init", "-b", "main")
    git(canonical, "config", "user.name", "Isolated qualification")
    git(canonical, "config", "user.email", "qualification@example.invalid")
    (canonical / "parser.py").write_bytes((e["baseline"] / "parser.py").read_bytes())
    git(canonical, "add", "parser.py")
    git(canonical, "commit", "-m", "Isolated baseline")
    cfg = {**e["configuration"], "trigger_mode": "user_invoked"}
    if classification != "local_exception":
        cfg["canonical_source"] = {"repository": str(canonical), "ref": "refs/heads/main"}
    private_json(e["config"], cfg)
    worker = RemediationWorker(e["config"])
    worker.discover()
    job = worker.store.jobs()[0]
    candidate = e["state"] / "jobs" / job["job_id"] / "candidate"
    git(canonical, "worktree", "add", "-b", "remediation/isolated", str(candidate))
    (candidate / "parser.py").write_bytes(
        (Path(e["policy"].data["reference"]["path"]) / "parser.py").read_bytes()
    )
    witness_dir = candidate / "tests" / "remediation_witness"
    witness_dir.mkdir(parents=True)
    witness = b'{"schema":"isolated-witness","expected":"restored"}\n'
    (witness_dir / "restoration.json").write_bytes(witness)
    git(candidate, "add", "parser.py", "tests/remediation_witness/restoration.json")
    git(candidate, "commit", "-m", "Qualified isolated restoration")
    source = git(candidate, "rev-parse", "HEAD")
    if classification == "already_canonical":
        # This prepares the qualification premise only; production never moves main.
        git(canonical, "update-ref", "refs/heads/main", source)
    if classification == "reverted":
        git(canonical, "reset", "--hard", source)
        git(canonical, "revert", "--no-edit", source)
    original_main = git(canonical, "rev-parse", "refs/heads/main")
    driver = UnitFixtureDriver(
        worker.policy,
        worker.store,
        overrides={
            "agent": {"facts": {"witness_digest": content_digest(witness)}},
            "qualify": {"facts": {"witness_digest": content_digest(witness)}},
            "build": {"facts": {"source_revision": source}},
            "deploy": {"facts": {"source_revision": source}},
            "verify": {"facts": {"source_revision": source}},
        },
    )
    worker.driver.execute_authorized_action = driver.execute
    worker.workflow.inspect_current_target = lambda facts: True
    if classification == "lost_ack":
        original = worker.store.record_source_reconciliation
        monkeypatch.setattr(
            worker.store,
            "record_source_reconciliation",
            lambda *args: (_ for _ in ()).throw(RuntimeError("lost preparation acknowledgment")),
        )
        with pytest.raises(RuntimeError, match="lost preparation acknowledgment"):
            worker.cycle()
        preparation = candidate.parent / "canonical-integration-candidate.json"
        original_snapshot = preparation.read_bytes()
        (canonical / "other.txt").write_text("Independent canonical advancement\n")
        git(canonical, "add", "other.txt")
        git(canonical, "commit", "-m", "Advance canonical after original preparation")
        original_main = git(canonical, "rev-parse", "refs/heads/main")
        monkeypatch.setattr(worker.store, "record_source_reconciliation", original)
        assert not any(
            e["kind"] == "source_reconciliation_prepared"
            for e in worker.store.events(job["job_id"])
        )
    result = worker.cycle()
    assert result["results"][0]["status"] == "REPAIRED_AND_VERIFIED"
    record = operator_view(worker.store)["jobs"][0]["upstream_reconciliation"][0]
    expected = (
        "upstream_candidate" if classification in {"reverted", "lost_ack"} else classification
    )
    assert record["classification"] == expected and record["repair_verified"] is True
    assert record["deployed_source"] == source and record["incident_id"] == report["incident_id"]
    assert record["witness_digest"] == content_digest(witness)
    assert record["automatic_promotion"] is False
    assert git(canonical, "rev-parse", "refs/heads/main") == original_main
    assert git(candidate, "rev-parse", "HEAD") == source
    events = worker.store.events(job["job_id"])
    assert next(
        e["sequence"] for e in events if e["kind"] == "source_reconciliation_prepared"
    ) < next(
        e["sequence"]
        for e in events
        if e["kind"] == "action_intended" and e["facts"]["kind"] == "deploy"
    )
    if expected == "upstream_candidate":
        patch = Path(record["review_patch"]["path"])
        assert (
            patch.exists()
            and content_digest(patch.read_bytes()) == record["review_patch"]["sha256"]
        )
        assert "restoration.json" in patch.read_text()
        exact = subprocess.check_output(
            [
                "/usr/bin/git",
                "-C",
                str(candidate),
                "format-patch",
                "-1",
                "--stdout",
                "--no-signature",
                source,
            ]
        )
        assert patch.read_bytes() == exact
    if classification == "lost_ack":
        assert preparation.read_bytes() == original_snapshot
        assert record["canonical_head"] != original_main
    if classification == "local_exception":
        assert record["reason"] == "canonical_source_not_enrolled"
    assert worker.cycle()["results"] == []
