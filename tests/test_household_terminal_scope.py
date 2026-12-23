"""Actual Store/Target query; worker/profile correspondence is substituted.

No Docker or provider effect is invoked. These controls qualify the original
terminal receipt read after the deploy slot is retained/transferred, separately
from current INTENDED effect authority.
"""

from writer_fixtures import generation_writer_lock

import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from gov_webui import remediation_retirement
from gov_webui.remediation_boundaries import (
    RemediationActionPlan,
    PLAN_SCHEMA,
    DETAIL_SCHEMA,
)
from gov_webui.remediation_controllers import ControllerRefusal, canonical, install
from gov_webui.remediation_fence import _hash
from gov_webui.remediation_store import RemediationStore
from gov_webui.remediation_target import TrustedTargetAdapter
from test_remediation_store import owned, result as store_result

H = "sha256:" + "a" * 64
OLD = "d" * 64
VERIFY = "e" * 64
NEW = "f" * 64
REV = "c" * 40


def plan(job, aid, kind, digest=H):
    return RemediationActionPlan.from_dict(
        {
            "schema": PLAN_SCHEMA,
            "job_id": job["job_id"],
            "action_id": aid,
            "action_kind": kind,
            "owner_generation": job["owner_generation"],
            "incident_digest": job["incident_digest"],
            "policy_digest": job["policy_digest"],
            **{
                key: H
                for key in (
                    "admission_digest",
                    "subject",
                    "scope",
                    "executor_profile_digest",
                    "limits_digest",
                )
            },
            "detail": {
                "schema": DETAIL_SCHEMA,
                "role": kind,
                "descriptor_digest": digest,
            },
        }
    )


def action(store, job, aid, kind, digest=H):
    producer = {
        "schema": "marginalia.remediation-producer/v1",
        "job_id": job["job_id"],
        "action_id": aid,
        "kind": kind,
        "owner_generation": job["owner_generation"],
    }
    return store.record_action_intent(
        job["job_id"],
        job["owner_id"],
        job["owner_generation"],
        aid,
        kind,
        {"plan": plan(job, aid, kind, digest).data, "producer": producer},
    )


def finish(store, job, a, **facts):
    return store.record_action_result(
        job["job_id"],
        job["owner_id"],
        job["owner_generation"],
        a["action_id"],
        store_result(a, "failed", **facts),
    )


@pytest.fixture
def terminal(tmp_path, monkeypatch):
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    job = owned(store)
    p = {
        "schema": "marginalia.household-closed-stop-prefix/v2",
        "action_id": OLD,
        "image": H,
        "source_revision": REV,
        "target_id": "household",
        "target_profile_digest": H,
        "up_intent_absent": True,
        "all_original_services_retired": True,
        "native_execution_terminal": True,
        "execution_terminal": True,
        "retirement_proof_digest": H,
        "native_inventory_sha256": H,
        "original_operation_digest": H,
        "preparation_complete": False,
    }
    old = action(store, job, OLD, "deploy")
    old = finish(
        store,
        job,
        old,
        deployment_completed=False,
        image=H,
        source_revision=REV,
        target_id="household",
        closed_stop_prefix=p,
        closed_stop_prefix_digest=_hash(p),
    )
    descriptor = {
        "registry_path": str(store.path),
        "worker_state_root": str(tmp_path / "worker"),
    }
    admission = {
        "schema": "marginalia.remediation-operator-admission/v1",
        "job_id": job["job_id"],
        "policy_digest": H,
        "worker_configuration_digest": H,
    }
    admission_root = Path(descriptor["worker_state_root"]) / "jobs" / job["job_id"]
    admission_root.mkdir(parents=True)
    install(admission_root / "admission.json", admission)
    path = tmp_path / "admission.json"
    install(path, descriptor)
    target = object.__new__(TrustedTargetAdapter)
    target.digest = H
    target.state = tmp_path / "target"
    target.state.mkdir()
    target._candidate_source_root = tmp_path / "candidate"
    target.data = {
        "id": "household",
        "kind": "household-compose",
        "household": {
            "admission": {
                "path": str(path),
                "sha256": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        },
    }
    target._current = lambda: None
    monkeypatch.setattr(
        remediation_retirement,
        "inspect_installed_worker",
        lambda d: {"admission_sha256": H, "policy_digest": H, "config_sha256": H},
    )
    store.audit_chain(job["job_id"])
    return SimpleNamespace(
        store=store, job=job, prefix=p, old=old, target=target, descriptor=descriptor
    )


def rollback_fixture(t):
    verify = action(t.store, t.job, VERIFY, "verify")
    verification = {
        key: False
        for key in (
            "identity_matches",
            "ready",
            "reproducer_passed",
            "unrelated_project_passed",
            "history_preserved",
            "input_preserved",
        )
    }
    verification.update(execution_terminal=True, verification_complete=True)
    verify = finish(
        t.store,
        t.job,
        verify,
        deployment_action_id=OLD,
        image=H,
        source_revision=REV,
        target_id="household",
        closed_stop_prefix=t.prefix,
        closed_stop_prefix_digest=_hash(t.prefix),
        verification=verification,
    )
    producer = {
        "schema": "marginalia.remediation-producer/v1",
        "job_id": t.job["job_id"],
        "action_id": NEW,
        "kind": "rollback",
        "owner_generation": t.job["owner_generation"],
    }
    role = {
        "schema": "marginalia.remediation-mechanics-descriptor/v1",
        "role": "rollback",
        "producer": producer,
        "profile_path": "/operator/pipeline.json",
        "profile_digest": H,
        "bindings": {
            "deployment_action_id": OLD,
            "failed_verification_receipt": verify["result"]["receipt_digest"],
        },
    }
    root = Path(t.descriptor["worker_state_root"]) / "jobs" / t.job["job_id"]
    (root / "descriptors").mkdir(parents=True)
    install(
        root / "runtime-config.json",
        {
            "job_id": t.job["job_id"],
            "registry": str(t.store.path),
            "policy_digest": H,
            "target_profile_digest": H,
            "descriptors_root": str(root / "descriptors"),
        },
    )
    path = root / "descriptors" / (_hash(role)[7:] + ".json")
    install(path, role)
    current = action(t.store, t.job, NEW, "rollback", _hash(role))
    t.store.audit_chain(t.job["job_id"])
    return current, verify, path, role


def test_actual_terminal_retained_slot_read_keeps_effect_authority_closed(terminal):
    t = terminal
    before = t.store.path.read_bytes()
    read = t.target.inspect_household_admission(inspection=True, original_action_id=OLD)
    assert read["effect"]["action_id"] == OLD and read["observed_effect"]["state"] == "TERMINAL"
    assert read["observed_terminal_prefix"] == t.prefix and t.store.path.read_bytes() == before
    with pytest.raises(ControllerRefusal):
        t.target.inspect_household_admission()
    with pytest.raises(ControllerRefusal):
        t.target.inspect_household_admission(original_action_id=OLD)


def test_actual_rollback_slot_read_keeps_current_and_observed_distinct(terminal):
    t = terminal
    current, verify, path, role = rollback_fixture(t)
    read = t.target.inspect_household_admission(inspection=True, original_action_id=OLD)
    assert read["effect"]["action_id"] == NEW and read["effect"]["state"] == "INTENDED"
    assert (
        read["observed_effect"]["action_id"] == OLD
        and read["observed_effect"]["state"] == "TERMINAL"
    )
    assert read["observed_terminal_prefix"] == t.prefix
    assert t.target.inspect_household_admission(inspection=True)["effect"]["action_id"] == NEW
    assert t.store.action(OLD)["state"] == "TERMINAL"


@pytest.mark.parametrize(
    "mutation",
    ["wrong-original", "wrong-verification", "changed-descriptor", "missing-runtime"],
)
def test_rollback_original_receipt_binding_negative_controls(terminal, mutation):
    t = terminal
    current, verify, path, role = rollback_fixture(t)
    if mutation == "changed-descriptor":
        path.write_bytes(canonical({**role, "extra": "not admitted"}))
    elif mutation == "missing-runtime":
        (path.parent.parent / "runtime-config.json").unlink()
    else:
        # Alternate durable transition history built from a fresh exact role
        # descriptor and stored plan hash, so failure is its binding, not fileSHA.
        new = copy.deepcopy(role)
        new["bindings"][
            "deployment_action_id"
            if mutation == "wrong-original"
            else "failed_verification_receipt"
        ] = "b" * 64 if mutation == "wrong-original" else "sha256:" + "b" * 64
        changed = path.parent / (_hash(new)[7:] + ".json")
        install(changed, new)
        descriptor = current["descriptor"]
        descriptor["plan"]["detail"]["descriptor_digest"] = _hash(new)
        import sqlite3

        with sqlite3.connect(t.store.path) as c:
            c.execute(
                "UPDATE actions SET descriptor=? WHERE action_id=?",
                (canonical(descriptor), NEW),
            )
        # This is explicitly a projection substitution, not an audited store history.
    with pytest.raises((ControllerRefusal, FileNotFoundError)):
        t.target.inspect_household_admission(inspection=True, original_action_id=OLD)


def test_wrong_old_job_or_missing_failed_verification_refuses(terminal):
    t = terminal
    with pytest.raises(ControllerRefusal):
        t.target.inspect_household_admission(inspection=True, original_action_id="b" * 64)
    action(t.store, t.job, NEW, "rollback")
    with pytest.raises((ControllerRefusal, FileNotFoundError)):
        t.target.inspect_household_admission(inspection=True, original_action_id=OLD)


def test_real_target_old_proof_read_never_grants_old_mechanics_effect(terminal, tmp_path):
    from gov_webui.household_mechanics import FixedHouseholdMechanics, ROLES

    t = terminal
    rollback_fixture(t)
    calls = []
    helper = tmp_path / "fixed-helper"
    helper.mkdir()
    (helper / "code.py").write_text("fixed")
    controller = tmp_path / "fixed-controller"
    controller.mkdir()
    (controller / "code.py").write_text("fixed")
    (t.target.state / "household-cuts").mkdir(mode=0o700)
    profile = {
        "schema": "marginalia.household-fixed-mechanics/v2",
        "target_profile_digest": H,
        "runtime_correspondence_sha256": H,
        "helper_image": H,
        "helper_root": str(helper),
        "helper_inventory_sha256": _hash(
            __import__(
                "gov_webui.remediation_controllers", fromlist=["tree_inventory"]
            ).tree_inventory(helper)
        ),
        "controller_root": str(controller),
        "controller_inventory_sha256": _hash(
            __import__(
                "gov_webui.remediation_controllers", fromlist=["tree_inventory"]
            ).tree_inventory(controller)
        ),
        "cut_root": str(t.target.state / "household-cuts"),
        "maximum_data_bytes": 2147483648,
        "context_id": "fixture",
        "native_descriptor": {"identity": {}, "sqlite_schema_sha256": H},
        "app_volume": "marginalia_data_live",
        "native_volume": "marginalia_providerd_data_live",
        "physical_admission": {"path": str(tmp_path / "physical.json"), "sha256": H},
    }
    admitted = {
        "schema": "marginalia.household-mechanism-acceptance/v1",
        "target_profile_digest": H,
        "mechanics_binding_sha256": _hash(
            {k: v for k, v in profile.items() if k != "physical_admission"}
        ),
        "maximum_data_bytes": 2147483648,
    }
    profile["physical_admission"]["sha256"] = "sha256:" + install(
        tmp_path / "physical.json", admitted
    )
    driver = FixedHouseholdMechanics(
        t.target,
        profile,
        _hash(profile),
        command=lambda *a, **kw: calls.append(a) or b"",
    )
    authority = driver._current(OLD, inspection=True)
    assert driver._bind_terminal_prefix(OLD, t.prefix) == t.prefix
    with pytest.raises(ControllerRefusal, match="terminal registry"):
        driver._bind_terminal_prefix(
            OLD, {**t.prefix, "native_inventory_sha256": "sha256:" + "b" * 64}
        )
    with pytest.raises(ControllerRefusal):
        driver._current(OLD)
    with pytest.raises(ControllerRefusal):
        driver.prepare(OLD, H, REV, original_execution={})
    directory = tmp_path / "forbidden-old-effect"
    directory.mkdir()
    with pytest.raises(ControllerRefusal):
        driver._effect(
            directory,
            "stop",
            ["stop", "--timeout", "20", "c" * 64],
            action_id=OLD,
            authority=authority,
        )
    assert calls == []
    assert t.target.inspect_household_admission(inspection=True)["effect"]["action_id"] == NEW


def test_real_store_current_rollback_context_is_required_for_effect(terminal):
    t = terminal
    current, verify, path, role = rollback_fixture(t)
    current_plan = RemediationActionPlan.from_dict(current["descriptor"]["plan"])
    context = SimpleNamespace(
        plan=current_plan,
        owner_id=t.job["owner_id"],
        descriptor=role,
        config=SimpleNamespace(
            registry=t.store.path,
            admission_digest=_hash(
                json.loads(
                    (
                        Path(t.descriptor["worker_state_root"])
                        / "jobs"
                        / t.job["job_id"]
                        / "admission.json"
                    ).read_bytes()
                )
            ),
            validate_plan=lambda p, current=True: t.store.validate_action(p.canonical_value()),
        ),
    )
    t.target._execution_context = context
    before = t.store.path.read_bytes()
    admitted = t.target.inspect_household_admission()
    assert admitted["effect"]["action_id"] == NEW
    assert t.store.path.read_bytes() == before
    observed = t.target.inspect_household_admission(inspection=True, original_action_id=OLD)
    assert (
        observed["effect"]["action_id"] == NEW and observed["observed_effect"]["action_id"] == OLD
    )
    context.owner_id = "different-current-owner"
    with pytest.raises(ControllerRefusal, match="authority differs"):
        t.target.inspect_household_admission()
    assert t.store.path.read_bytes() == before


def test_successful_terminal_deploy_read_binds_exact_current_verify(terminal):
    t = terminal
    # A separate real registry holds a successful deployment. No immutable
    # failed action from the fixture is modified to construct this history.
    store = RemediationStore(
        t.store.path.parent / "successful.sqlite",
        writer_lock=generation_writer_lock(t.store.path.parent / "successful.sqlite"),
    )
    job = owned(store)
    old = action(store, job, OLD, "deploy")
    old = store.record_action_result(
        job["job_id"],
        job["owner_id"],
        job["owner_generation"],
        OLD,
        store_result(old, "succeeded", image=H, source_revision=REV),
    )
    verifying = action(store, job, VERIFY, "verify")
    descriptor = {**t.descriptor, "registry_path": str(store.path)}
    path = Path(t.target.data["household"]["admission"]["path"])
    # This is a new qualification descriptor; the old failed ledger stays exact.
    alternate = path.with_name("successful-admission.json")
    install(alternate, descriptor)
    t.target.data["household"]["admission"] = {
        "path": str(alternate),
        "sha256": "sha256:" + hashlib.sha256(alternate.read_bytes()).hexdigest(),
    }
    bindings = {"deployment_action_id": OLD, "deployment_receipt": old["result"]["receipt_digest"]}
    t.target._execution_context = SimpleNamespace(
        plan=RemediationActionPlan.from_dict(verifying["descriptor"]["plan"]),
        descriptor={"bindings": bindings},
        config=SimpleNamespace(
            admission_digest=_hash(
                json.loads(
                    (
                        Path(t.descriptor["worker_state_root"])
                        / "jobs"
                        / job["job_id"]
                        / "admission.json"
                    ).read_bytes()
                )
            ),
            validate_plan=lambda p, current=True: (
                (_ for _ in ()).throw(AssertionError("read granted current authority"))
                if current
                else store.action(p.action_id)
            ),
        ),
    )
    before = store.path.read_bytes()
    observed = t.target.inspect_household_admission(inspection=True, original_action_id=OLD)
    assert observed["observed_terminal_receipt_digest"] == old["result"]["receipt_digest"]
    assert observed["observed_effect"]["state"] == "TERMINAL"
    bindings["deployment_receipt"] = "sha256:" + "0" * 64
    with pytest.raises(ControllerRefusal, match="binding differs"):
        t.target.inspect_household_admission(inspection=True, original_action_id=OLD)
    assert store.path.read_bytes() == before
