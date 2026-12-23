from pathlib import Path
from types import SimpleNamespace
import json
import concurrent.futures
import pytest
from gov_webui.household_mechanics import FixedHouseholdMechanics, ROLES
from gov_webui.remediation_controllers import (
    ControllerRefusal,
    canonical,
    tree_inventory,
    install,
)
from gov_webui.remediation_fence import _hash
from gov_webui.remediation_observer import _closed_stop_prefix

A = "a" * 64
H = "sha256:" + "b" * 64
REV = "c" * 40


@pytest.fixture
def fixed(tmp_path):
    helper = tmp_path / "helper"
    helper.mkdir()
    (helper / "code.py").write_text("fixed helper")
    controller = tmp_path / "controller"
    controller.mkdir()
    (controller / "code.py").write_text("fixed controller")
    state = tmp_path / "state"
    state.mkdir()
    calls = []
    admission = {
        "admission_sha256": H,
        "effect": {
            "action_id": A,
            "kind": "deploy",
            "owner_generation": 1,
            "owner_id": "owner",
            "job_id": "job",
            "policy_digest": H,
            "state": "INTENDED",
        },
    }
    target = SimpleNamespace(
        digest=H,
        state=state,
        _candidate_source_root=tmp_path / "candidate",
        data={"id": "household", "kind": "household-compose"},
        _current=lambda: None,
        inspect_household_admission=lambda **kw: admission,
        _command=lambda *args, **kw: calls.append(args) or b"fixed-ack",
    )
    (target.state / "household-cuts").mkdir(mode=0o700)
    profile = {
        "schema": "marginalia.household-fixed-mechanics/v2",
        "target_profile_digest": H,
        "runtime_correspondence_sha256": H,
        "helper_image": H,
        "helper_root": str(helper),
        "helper_inventory_sha256": _hash(tree_inventory(helper)),
        "controller_root": str(controller),
        "controller_inventory_sha256": _hash(tree_inventory(controller)),
        "cut_root": str(target.state / "household-cuts"),
        "maximum_data_bytes": 2147483648,
        "context_id": "fixture",
        "native_descriptor": {"identity": {}, "sqlite_schema_sha256": H},
        "app_volume": "marginalia_data_live",
        "native_volume": "marginalia_providerd_data_live",
        "physical_admission": {"path": str(tmp_path / "admission.json"), "sha256": H},
    }
    expected = {
        "schema": "marginalia.household-mechanism-acceptance/v1",
        "target_profile_digest": H,
        "mechanics_binding_sha256": _hash(
            {k: v for k, v in profile.items() if k != "physical_admission"}
        ),
        "maximum_data_bytes": 2147483648,
    }
    profile["physical_admission"]["sha256"] = "sha256:" + install(
        tmp_path / "admission.json", expected
    )
    # install returns bare SHA, as used by existing installed-file pointers.
    return FixedHouseholdMechanics(target, profile, _hash(profile)), calls, admission


def test_missing_physical_admission_causes_zero_effects(fixed):
    driver, calls, _ = fixed
    Path(driver.profile["physical_admission"]["path"]).unlink()
    with pytest.raises(ControllerRefusal):
        driver._current(A)
    assert calls == []


def test_installed_controller_content_mutation_refuses(fixed):
    driver, calls, _ = fixed
    (Path(driver.profile["controller_root"]) / "code.py").write_text("changed")
    with pytest.raises(ControllerRefusal, match="helper source changed"):
        driver._current(A)
    assert calls == []


def test_original_effect_intent_once_and_atomic_concurrent_claim(fixed):
    driver, calls, _ = fixed
    d = driver.target.state
    authority = driver._current(A)

    def one():
        try:
            return driver._effect(
                d,
                "stop",
                ["stop", "--timeout", "20", "d" * 64],
                action_id=A,
                authority=authority,
            )
        except ControllerRefusal:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: one(), range(2)))
    assert results.count(b"fixed-ack") == 1 and len(calls) == 1
    intent = json.loads((d / "stop-intent.json").read_text())
    assert intent["argv"] == ["stop", "--timeout", "20", "d" * 64]
    assert "--time" not in intent["argv"]


def test_owner_change_after_intent_prevents_effect(fixed):
    driver, calls, admission = fixed
    authority = driver._current(A)
    admission["effect"]["owner_generation"] = 2
    with pytest.raises(ControllerRefusal, match="owner changed"):
        driver._effect(
            driver.target.state,
            "stop",
            ["stop", "--timeout", "20", "d" * 64],
            action_id=A,
            authority=authority,
        )
    assert calls == [] and (driver.target.state / "stop-intent.json").exists()


def test_lost_command_ack_never_repeats_original(fixed):
    driver, calls, _ = fixed
    authority = driver._current(A)

    def command(*args, **kw):
        calls.append(args)
        raise ControllerRefusal("substitution lost ACK")

    driver.command = command
    with pytest.raises(ControllerRefusal, match="lost ACK"):
        driver._effect(
            driver.target.state,
            "stop",
            ["stop", "--timeout", "20", "d" * 64],
            action_id=A,
            authority=authority,
        )
    with pytest.raises(ControllerRefusal, match="already intended"):
        driver._effect(
            driver.target.state,
            "stop",
            ["stop", "--timeout", "20", "d" * 64],
            action_id=A,
            authority=authority,
        )
    assert len(calls) == 1 and not (driver.target.state / "stop-ack.json").exists()


def prefix(version):
    d = {
        "schema": "marginalia.household-closed-stop-prefix/" + version,
        "action_id": A,
        "image": H,
        "source_revision": REV,
        "target_id": "household",
        "target_profile_digest": H,
        "up_intent_absent": True,
        "all_original_services_retired": True,
        "native_execution_terminal": True,
        "execution_terminal": True,
    }
    if version == "v1":
        d["replacement_proof_digest"] = H
    else:
        d.update(
            retirement_proof_digest=H,
            native_inventory_sha256=H,
            original_operation_digest=H,
            preparation_complete=False,
        )
    return d


def target_for(p):
    return SimpleNamespace(
        data={"id": "household"}, digest=H, inspect_closed_transition=lambda *args: p
    )


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_strict_prefix_types_preserve_v1_and_partial_v2(version):
    p = prefix(version)
    proof, h = _closed_stop_prefix(target_for(p), H, REV, A)
    assert proof == p and h == _hash(p)
    if version == "v2":
        assert "replacement_proof_digest" not in p and p["preparation_complete"] is False


@pytest.mark.parametrize(
    "field,value",
    [
        ("all_original_services_retired", False),
        ("up_intent_absent", False),
        ("execution_terminal", 1),
        ("native_inventory_sha256", "wrong"),
        ("preparation_complete", True),
        ("action_id", "d" * 64),
        ("target_profile_digest", "sha256:" + "d" * 64),
    ],
)
def test_partial_prefix_counterexamples_refuse(field, value):
    p = prefix("v2")
    p[field] = value
    with pytest.raises(ControllerRefusal):
        _closed_stop_prefix(target_for(p), H, REV, A)


def test_v2_cannot_invent_replacement_proof_or_hide_stale_receipt():
    p = prefix("v2")
    p["replacement_proof_digest"] = H
    with pytest.raises(ControllerRefusal):
        _closed_stop_prefix(target_for(p), H, REV, A)
    p.pop("replacement_proof_digest")
    with pytest.raises(ControllerRefusal, match="digest differs"):
        _closed_stop_prefix(target_for(p), H, REV, A, "sha256:" + "f" * 64)


def helper_case(fixed, tmp_path):
    """Selected Docker observations only; no physical namespace proof claim."""

    driver, calls, _ = fixed
    authority = driver._current(A)
    request = driver._request("input-before", A, authority)
    d = tmp_path / "input-before"
    d.mkdir()
    (d / "receipt").mkdir()
    cid = "d" * 64
    name = "marginalia-cut-" + A + "-input-before"
    original = {
        "container_id": cid,
        "image": H,
        "name": name,
        "request_sha256": _hash(request),
    }
    install(d / "original.json", original)
    install(d / "request.json", request)
    intent = {
        "schema": "marginalia.household-original-effect/v1",
        "action_id": A,
        "authority_sha256": authority,
        "target_profile_digest": H,
        "argv": [
            "create",
            "--mount",
            "type=bind,source=" + str(d / "receipt") + ",target=/receipt",
        ],
    }
    install(d / "create-intent.json", intent)
    import hashlib

    install(
        d / "create-ack.json",
        {
            "intent_sha256": _hash(intent),
            "stdout_sha256": "sha256:" + hashlib.sha256((cid + "\n").encode()).hexdigest(),
        },
    )
    install(d / "start-intent.json", {**intent, "argv": ["start", "--attach", cid]})
    result = {
        "schema": "marginalia.household-helper-result/v1",
        "request_sha256": _hash(request),
        "action_id": A,
        "phase": "input-before",
        "target_profile_digest": H,
        "authority_sha256": authority,
        "result": {"input_custody_sha256": H},
    }
    install(d / "receipt" / "result.json", result)
    from datetime import datetime

    finished = "2026-10-04T20:00:01.000000000Z"
    event = {
        "Type": "container",
        "Action": "die",
        "Actor": {"ID": cid, "Attributes": {"exitCode": "0"}},
        "timeNano": int(datetime.fromisoformat(finished.replace("Z", "+00:00")).timestamp() * 1e9),
    }
    row = {
        "Id": cid,
        "Image": H,
        "Name": "/" + name,
        "RestartCount": 0,
        "State": {
            "Status": "exited",
            "Running": False,
            "Pid": 0,
            "ExitCode": 0,
            "Paused": False,
            "Restarting": False,
            "Dead": False,
            "StartedAt": "2026-10-04T20:00:00.000000000Z",
            "FinishedAt": finished,
        },
        "HostConfig": {
            "Memory": 268435456,
            "MemorySwap": 268435456,
            "PidsLimit": 32,
            "CapAdd": None,
            "Devices": [],
            "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
            "CapDrop": ["ALL"],
            "Tmpfs": {"/tmp": "rw,nosuid,size=32m"},
            "SecurityOpt": ["no-new-privileges"],
            "PidMode": "",
            "Privileged": False,
            "ReadonlyRootfs": True,
            "NetworkMode": "none",
        },
        "Labels": {
            "marginalia.household.action": A,
            "marginalia.household.phase": "input-before",
        },
        "User": "0:0",
        "Healthcheck": {"Test": ["NONE"]},
        "Entrypoint": ["/usr/bin/timeout"],
        "Cmd": [
            "--signal=TERM",
            "--kill-after=2s",
            "120s",
            "/usr/local/bin/python",
            "-m",
            "gov_webui.household_helper",
        ],
        "Mounts": [
            {
                "Destination": "/receipt",
                "Type": "bind",
                "Source": str(d / "receipt"),
                "RW": True,
            }
        ],
    }

    def command(*args, **kw):
        calls.append(args)
        if args[0] == "inspect":
            return canonical(row)
        if args[0] == "events":
            return canonical(event) + b"\n"
        if args[0] == "logs":
            import hashlib

            terminal = {
                "schema": "marginalia.household-helper-terminal/v1",
                "action_id": A,
                "phase": "input-before",
                "receipt_sha256": "sha256:"
                + hashlib.sha256((d / "receipt" / "result.json").read_bytes()).hexdigest(),
            }
            return json.dumps(terminal, separators=(",", ":")).encode() + b"\n"
        raise AssertionError("unexpected Docker effect " + repr(args))

    driver.command = command
    driver.inspector._runtime = lambda: None  # Explicit selected-runtime substitution.
    return driver, d, request, row, event, result, calls


def test_original_helper_receipt_requires_original_start_not_ack(fixed, tmp_path):
    driver, d, request, row, event, result, calls = helper_case(fixed, tmp_path)
    assert driver._inspect_helper(d, request) == result
    assert not (d / "start-ack.json").exists()  # Lost ACK observes exact original.
    (d / "start-intent.json").unlink()
    with pytest.raises((ControllerRefusal, FileNotFoundError)):
        driver._inspect_helper(d, request)
    assert all(c[0] in {"inspect", "events", "logs"} for c in calls)


@pytest.mark.parametrize(
    "where,key,value",
    [
        ("row", "User", "1000:1000"),
        ("row", "Healthcheck", {"Test": ["CMD", "extra"]}),
        ("host", "Tmpfs", {"/tmp": "rw,nosuid,size=16m"}),
        ("host", "SecurityOpt", []),
        ("host", "CapAdd", ["CHOWN"]),
        ("host", "PidMode", "host"),
        ("host", "Memory", 67108864),
        ("host", "ReadonlyRootfs", False),
        ("host", "RestartPolicy", {"Name": "always", "MaximumRetryCount": 0}),
        ("row", "Cmd", ["different"]),
        ("row", "RestartCount", 1),
        ("mount", "RW", False),
    ],
)
def test_helper_complete_create_profile_negative_controls(fixed, tmp_path, where, key, value):
    driver, d, request, row, event, result, calls = helper_case(fixed, tmp_path)
    target = {"row": row, "host": row["HostConfig"], "mount": row["Mounts"][0]}[where]
    target[key] = value
    with pytest.raises(ControllerRefusal):
        driver._inspect_helper(d, request)
    assert all(c[0] == "inspect" for c in calls)


def test_failed_helper_is_closed_mechanics_failure_never_success(fixed, tmp_path):
    driver, d, request, row, event, result, calls = helper_case(fixed, tmp_path)
    row["State"]["ExitCode"] = 17
    event["Actor"]["Attributes"]["exitCode"] = "17"
    (d / "receipt" / "result.json").unlink()
    with pytest.raises(ControllerRefusal):
        driver._inspect_helper(d, request)
    failure = driver._inspect_helper(d, request, allow_failed_closed=True)
    assert failure["execution_terminal"] is True and failure["mechanics_succeeded"] is False
    assert all(c[0] in {"inspect", "events"} for c in calls)


@pytest.mark.parametrize(
    "field,value",
    [("Running", True), ("Pid", 12), ("Status", "running"), ("Restarting", True)],
)
def test_intended_helper_still_active_never_closed(fixed, tmp_path, field, value):
    driver, d, request, row, event, result, calls = helper_case(fixed, tmp_path)
    row["State"][field] = value
    with pytest.raises(ControllerRefusal):
        driver._inspect_helper(d, request, allow_failed_closed=True)


def test_never_started_create_checked_without_new_start(fixed, tmp_path):
    driver, d, request, row, event, result, calls = helper_case(fixed, tmp_path)
    row["State"].update(Status="created", StartedAt="0001-01-01T00:00:00Z")
    assert driver._inspect_helper(d, request, created_only=True)["profile_checked"] is True
    assert all(c[0] == "inspect" for c in calls)


def execution_owner(tmp_path):
    import subprocess
    import sys
    import time
    from gov_webui.remediation_boundaries import (
        RemediationActionPlan,
        PLAN_SCHEMA,
        DETAIL_SCHEMA,
    )

    plan = RemediationActionPlan.from_dict(
        {
            "schema": PLAN_SCHEMA,
            "job_id": "job",
            "action_id": A,
            "action_kind": "deploy",
            "owner_generation": 1,
            **{
                k: H
                for k in (
                    "admission_digest",
                    "incident_digest",
                    "policy_digest",
                    "subject",
                    "scope",
                    "executor_profile_digest",
                    "limits_digest",
                )
            },
            "detail": {
                "schema": DETAIL_SCHEMA,
                "role": "deploy",
                "descriptor_digest": H,
            },
        }
    )
    dispatch = {
        "attempt": H,
        "marker": H,
        "work_schema": PLAN_SCHEMA,
        "work": plan.identity,
        "subject": H,
        "scope": H,
    }
    output = tmp_path / "actual-original-owner.json"
    script = "import json,sys;from pathlib import Path;from gov_webui.remediation_process import capture_execution;Path(sys.argv[3]).write_text(json.dumps(capture_execution(sys.argv[1],json.loads(sys.argv[2]))));sys.stdin.readline();raise SystemExit(17)"
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            script,
            plan.identity,
            json.dumps(dispatch),
            str(output),
        ],
        stdin=subprocess.PIPE,
        start_new_session=True,
        env={
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        },
    )
    deadline = time.monotonic() + 3
    while not output.exists() and time.monotonic() < deadline:
        time.sleep(0.005)
    if not output.exists():
        child.kill()
        child.wait(timeout=3)
        raise AssertionError("fixture owner failed to capture")
    return child, {
        "plan": plan.data,
        "dispatch": dispatch,
        "record": json.loads(output.read_text()),
    }


def staged_preparation(fixed, tmp_path, monkeypatch, *, interrupt=None):
    """Process custody real; Docker retirement/copy/query observations substituted."""
    from dataclasses import asdict
    from gov_webui.remediation_fence import StoppedContainer, NativeInventoryProof

    driver, calls, _ = fixed
    driver.target.data["roles"] = {
        "web": "marginalia",
        "generation": "marginalia-generation",
        "provider": "marginalia-provider",
    }
    driver.target.data["household"] = {
        "service_profiles": {
            s: H
            for s in (
                "marginalia",
                "marginalia-generation",
                "marginalia-provider",
                "marginalia-synthetic",
                "marginalia-backup",
            )
        }
    }
    driver.target.data["household"]["predecessor_artifacts"] = {
        service: {"image": H, "source_revision": REV}
        for service in driver.target.data["household"]["service_profiles"]
    }
    driver.target.data["predecessor"] = {"image": H, "source_revision": REV}
    monkeypatch.setattr(
        driver,
        "_capture_current_artifacts",
        lambda image, source: {
            role: {"container_id": format(index + 1, "064x"), "image": H, "source_revision": REV}
            for index, role in enumerate(ROLES)
        },
    )  # Explicit role-observation substitution; not actual Docker.
    events = []
    inputs = ["existing"]
    results = {}
    monkeypatch.setattr(
        driver.inspector,
        "capture_original",
        lambda **kw: {k: kw[k] for k in ("role", "container_id", "image", "source_revision")},
    )

    def effect(d, name, args, **kw):
        events.append(name)
        if name == "stop-web":
            inputs.append("accepted just before ingress STOP")
        return b"fixture ACK"

    monkeypatch.setattr(driver, "_effect", effect)

    def stopped(d, role, capture, authority):
        return StoppedContainer(role, capture["container_id"], H, False, 0, True, (), True, H)

    monkeypatch.setattr(driver, "_reinspect_stop", stopped)

    def helper(d, phase, image, request, **kw):
        events.append(phase)
        p = d / phase
        p.mkdir()
        install(p / "request.json", request)
        install(p / "original.json", {"image": image})
        if phase == interrupt:
            raise ControllerRefusal("fixture original interrupted at " + phase)
        if phase.startswith("input-"):
            value = {"input_custody_sha256": _hash(inputs)}
        elif phase == "native-inventory":
            from gov_webui.remediation_fence import StoppedProducers

            p = request["producers"]
            producers = StoppedProducers(
                **{
                    **p,
                    **{
                        r: StoppedContainer(**{**p[r], "owned_pids": tuple(p[r]["owned_pids"])})
                        for r in ("web", "synthetic", "generation")
                    },
                }
            )
            proof = NativeInventoryProof(
                producers.digest,
                producers.original_provider_container_id,
                H,
                1,
                2,
                H,
                0,
                H,
                0,
                0,
                0,
                0,
                H,
                0,
            )
            value = {
                "schema": "marginalia.household-native-snapshot-proof/v1",
                "source_fileset": {
                    "schema": "marginalia.sqlite-whole-fileset/v1",
                    "file_hashes": {"providerd.db": "e" * 64},
                    "source_file_count": 1,
                    "copied_bytes": 4096,
                    "source_database_dev": 9,
                    "source_database_inode": 10,
                    "original_identity_sha256": H,
                    "source_bytes_unchanged": True,
                },
                "snapshot_inventory": asdict(proof),
                "source_descriptor_sha256": _hash(driver.profile["native_descriptor"]),
                "producer_fence_sha256": producers.digest,
                "source_bytes_unchanged": True,
            }
        elif phase == "capture-cut":
            value = {
                "complete_durable_correspondence": True,
                "app": {
                    "tree_sha256": H,
                    "sqlite_schema_sha256": H,
                    "layout_sha256": H,
                },
            }
        else:
            value = {
                "no_durable_change": True,
                "before": {
                    "tree_sha256": H,
                    "sqlite_schema_sha256": H,
                    "layout_sha256": H,
                },
                "after": {
                    "tree_sha256": H,
                    "sqlite_schema_sha256": H,
                    "layout_sha256": H,
                },
            }
        result = {"result": value}
        results[phase] = result
        results[str(d / phase)] = result
        return result

    def inspect(d, request, **kw):
        if d.name == interrupt:
            if kw.get("allow_failed_closed"):
                return {"execution_terminal": True, "mechanics_succeeded": False}
            raise ControllerRefusal("fixture helper failed closed")
        return results[str(d)]

    monkeypatch.setattr(driver, "_helper", helper)
    monkeypatch.setattr(driver, "_inspect_helper", inspect)
    child, binding = execution_owner(tmp_path)
    return driver, events, inputs, results, child, binding


def finish_owner(child):
    if child.poll() is None:
        child.communicate(b"exit\n", timeout=3)
    assert child.returncode == 17


@pytest.mark.parametrize("phase", ["capture-cut", "candidate-init", "predecessor-init", None])
def test_real_executor_loss_readonly_prefix_before_cut_during_cut_after_init(
    fixed, tmp_path, monkeypatch, phase
):
    driver, events, inputs, results, child, binding = staged_preparation(
        fixed, tmp_path, monkeypatch, interrupt=phase
    )
    try:
        if phase:
            with pytest.raises(ControllerRefusal, match="original interrupted"):
                driver.prepare(A, H, REV, original_execution=binding)
        else:
            driver.prepare(A, H, REV, original_execution=binding)
        with pytest.raises(ControllerRefusal, match="not proven closed"):
            driver.inspect(A)
        finish_owner(child)
        before = list(events)
        proof = driver.inspect(A)
        assert events == before  # Inspection cannot STOP/CREATE/START/copy/init.
        assert proof["schema"].endswith("/v2" if phase else "/v1")
        assert proof["up_intent_absent"] is True and proof["all_original_services_retired"] is True
        if phase:
            assert (
                proof["preparation_complete"] is False and "replacement_proof_digest" not in proof
            )
        assert (
            events.index("stop-web")
            < events.index("input-before")
            < events.index("stop-synthetic")
            < events.index("stop-generation")
            < events.index("input-after")
        )
        assert results["input-before"]["result"]["input_custody_sha256"] == _hash(inputs)
        assert _hash(["existing"]) != _hash(
            inputs
        )  # The old pre-STOP baseline loses this admitted input.
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=3)


@pytest.mark.parametrize("phase", ["capture-cut", "candidate-init", "predecessor-init"])
def test_completed_preparation_requires_every_original_phase(fixed, tmp_path, monkeypatch, phase):
    driver, events, inputs, results, child, binding = staged_preparation(
        fixed, tmp_path, monkeypatch
    )
    try:
        driver.prepare(A, H, REV, original_execution=binding)
        finish_owner(child)
        directory = driver.target.state / ("household-" + A) / phase
        if phase == "predecessor-init":
            directory = directory.parent / "predecessor-0" / phase
        (directory / "request.json").unlink()
        (directory / "original.json").unlink()
        directory.rmdir()
        with pytest.raises((ControllerRefusal, FileNotFoundError)):
            driver.inspect(A)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=3)


def test_completed_preparation_retained_receipt_mismatch_refuses(fixed, tmp_path, monkeypatch):
    driver, events, inputs, results, child, binding = staged_preparation(
        fixed, tmp_path, monkeypatch
    )
    try:
        driver.prepare(A, H, REV, original_execution=binding)
        finish_owner(child)
        results["candidate-init"]["extra"] = "unbound substitute"
        with pytest.raises(ControllerRefusal, match="receipt differs"):
            driver.inspect(A)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=3)


def test_each_admitted_action_has_distinct_protected_cut(fixed):
    driver, calls, admission = fixed
    first = A
    second = "d" * 64
    for action_id in (first, second):
        admission["effect"]["action_id"] = action_id
        driver._current(action_id)
        (driver.target.state / ("household-" + action_id)).mkdir(mode=0o700)
        driver._create_cut()
        assert driver.root == driver.base / action_id
        assert (driver.root / "states").is_dir()
    assert (driver.base / first).stat().st_ino != (driver.base / second).stat().st_ino
    assert calls == []
    admission["effect"]["action_id"] = first
    driver._current(first)
    with pytest.raises(FileExistsError):
        driver._create_cut()


def test_protected_base_and_occurrence_path_replacement_refuse(fixed):
    driver, calls, _ = fixed
    driver._current(A)
    (driver.target.state / ("household-" + A)).mkdir(mode=0o700)
    driver._create_cut()
    driver.root.rename(driver.base / "original-cut")
    driver.root.mkdir(mode=0o700)
    with pytest.raises(ControllerRefusal, match="binding changed"):
        driver._current(A)
    driver.base.rename(driver.target.state / "original-base")
    driver.base.mkdir(mode=0o700)
    with pytest.raises(ControllerRefusal, match="pathname replaced"):
        driver._current(A)
    assert calls == []


def test_census_wait_observes_original_twice_then_allows_zero(fixed, monkeypatch):
    driver, calls, _ = fixed
    d = driver.target.state
    observed = []
    counts = iter((1, 1, 0))
    monkeypatch.setattr(driver, "_request", lambda *args, **kwargs: {})
    monkeypatch.setattr("gov_webui.household_mechanics.asdict", lambda value: {})

    def helper(parent, phase, image, request, **kwargs):
        observed.append((parent.name, phase))
        return {"result": {"reserved": next(counts)}}

    monkeypatch.setattr(driver, "_helper", helper)
    monkeypatch.setattr(
        driver,
        "_native_proof",
        lambda result, producers: SimpleNamespace(complete=True, reserved_count=result["reserved"]),
    )
    monkeypatch.setattr("gov_webui.household_mechanics.time.sleep", lambda seconds: None)
    native = driver._wait_native(d, A, driver._current(A), SimpleNamespace())
    assert native["result"]["reserved"] == 0
    assert observed == [("native-observation-" + str(i), "native-inventory") for i in range(3)]
    assert calls == []
    assert (
        json.loads((d / "native-observation.json").read_text())["directory"]
        == "native-observation-2"
    )


def test_census_deadline_never_stops_or_dispatches_provider(fixed, monkeypatch):
    driver, calls, _ = fixed
    clock = iter((0, 51))
    monkeypatch.setattr("gov_webui.household_mechanics.time.monotonic", lambda: next(clock))
    with pytest.raises(ControllerRefusal, match="quiescence budget"):
        driver._wait_native(driver.target.state, A, driver._current(A), SimpleNamespace())
    assert calls == []
    assert not list(driver.target.state.glob("native-observation-*"))
