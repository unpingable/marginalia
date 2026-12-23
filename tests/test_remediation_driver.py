# SPDX-License-Identifier: Apache-2.0
"""Trusted profile admission and actual journal/store custody, local transport substitution."""

import hashlib
import time
from pathlib import Path

import pytest

from gov_webui.generation_executor import AttemptState, DocketDispatch
from gov_webui.remediation_boundaries import (
    RemediationRuntimeConfig,
    RemediationRefusal,
    json_digest,
    read_json,
)
from gov_webui.remediation_driver import RemediationActionDriver, PROFILE_SCHEMA
from gov_webui.remediation_policy import RemediationPolicy
from gov_webui.remediation_executor_cli import RemediationMechanicsResult
from test_remediation_boundaries import HASH, installed, write
from test_remediation_governed import configured_executor


class LocalNativeTransport:
    """No native/model/target calls; native conformance is qualified separately."""

    heads = {}
    effects = []
    interrupted = False

    def __init__(self, config, runtime, state_root, **budget):
        self.config, self.runtime = config, runtime
        self.root = state_root / "jobs" / runtime.job_id / "c1"
        self.plan = None
        self._run = lambda *args: {"transport_substitution": True}

    def prepare(self, plan):
        self.runtime.validate_plan(plan)
        prior = self.heads.get(plan.job_id)
        if prior and prior[0] != plan.identity and prior[1] != "settled_observation_required":
            raise RemediationRefusal("prior native occurrence unsettled")
        self.plan = plan
        self.executor = configured_executor(self.runtime, plan, self.callback, self.inspector)
        self.executor_config_path = (
            self.root / "config" / "actions" / plan.action_id / "executor-config.json"
        )
        write(self.executor_config_path, self.executor.config.data)
        self._run("prepare")
        self.heads[plan.job_id] = (plan.identity, "observation_required")

    def prepare_inspection(self, plan):
        self.plan = plan
        self.runtime.validate_plan(plan, current=False)
        self.executor_config_path = (
            self.root / "config" / "actions" / plan.action_id / "executor-config.json"
        )
        if not self.executor_config_path.is_file():
            raise RemediationRefusal("missing exact native state")
        config = RemediationRuntimeConfig.from_file(self.executor_config_path)
        from gov_webui.remediation_executor_cli import RemediationExecutor

        self.executor = RemediationExecutor(
            config,
            execute_action=lambda _: pytest.fail("inspection executed"),
            inspect_action=self.inspector,
        )

    def callback(self, context):
        self.effects.append(context.plan.identity)
        if self.interrupted:
            raise RuntimeError("fixture interruption after exact intent/effect")
        return self.inspector(context)

    def inspector(self, context):
        facts = {
            "execution_terminal": True,
            "provider_executions_closed": True,
            "image": HASH,
            "source_revision": "a" * 40,
            "target_id": "local-product",
        }
        if context.plan.action_kind == "verify":
            facts["deployment_action_id"] = context.descriptor["bindings"]["deployment_action_id"]
        return RemediationMechanicsResult(
            "success", HASH, context.action["descriptor"]["producer"], facts
        )

    def drive(self):
        self._run("drive")
        d = DocketDispatch(
            json_digest({"attempt": self.plan.identity}),
            json_digest({"marker": self.plan.identity}),
            self.plan.schema,
            self.plan.identity,
            self.plan.subject,
            self.plan.scope,
        )
        self.executor.execute(d)
        self.heads[self.plan.job_id] = (self.plan.identity, "settled_observation_required")
        return "settled_observation_required"

    def recover(self):
        return self.heads.get(self.plan.job_id, (None, "reconciliation_required"))[1]


def setup(tmp_path, monkeypatch):
    runtime, store, job, config_path = installed(tmp_path)
    state_root = runtime.executor_journal.parent.parent.parent
    profile_path = runtime.executor_journal.parent / "operator-job-profile.json"
    programs = tmp_path / "programs"
    programs.mkdir()
    transports, hashes = {}, {}
    for name in [
        "ag_loopctl",
        "docket",
        "observation_resolver",
        "standing_resolver",
        "docket_standing_resolver",
        "executor",
        "issuer_key",
    ]:
        path = programs / name
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o700)
        transports[name] = str(path)
        if name != "issuer_key":
            hashes[name] = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    pipeline_path = write(
        tmp_path / "trusted" / "pipeline.json",
        {
            "schema": "marginalia.remediation-pipeline-profile/v1",
            "policy_path": str(runtime.policy),
            "jobs_root": str(state_root / "jobs"),
            "runner_root": str(tmp_path / "fixed-runners"),
            "suite_profiles": {},
            "provider": {},
            "build_parent_image": HASH,
            "target_profile_path": str(tmp_path / "fixed-target.json"),
            "target_profile_digest": runtime.target_profile_digest,
        },
    )
    write(
        profile_path,
        {
            "schema": PROFILE_SCHEMA,
            "job_id": job["job_id"],
            "runtime_config": str(config_path),
            "runtime_config_digest": json_digest(runtime.data),
            "transport": transports,
            "transport_sha256": hashes,
            "command_timeout_seconds": 10,
            "native_budget": {"retry_limit": 0, "probe_limit": 3, "escalation_limit": 1},
            "pipeline_profile_path": str(pipeline_path),
            "pipeline_profile_digest": "sha256:"
            + hashlib.sha256(pipeline_path.read_bytes()).hexdigest(),
        },
    )
    monkeypatch.setattr("gov_webui.remediation_driver.GovernedRemediation", LocalNativeTransport)
    monkeypatch.setattr(LocalNativeTransport, "heads", {})
    monkeypatch.setattr(LocalNativeTransport, "effects", [])
    monkeypatch.setattr(LocalNativeTransport, "interrupted", False)
    policy = RemediationPolicy.from_file(runtime.policy)
    driver = RemediationActionDriver(policy, store, state_root)

    def inspect_executor(governed, dispatch):
        outcome = governed.executor.reconcile(dispatch)
        if outcome.outcome != "indeterminate":
            LocalNativeTransport.heads[governed.plan.job_id] = (
                governed.plan.identity,
                "settled_observation_required",
            )
        return outcome.to_dict()

    monkeypatch.setattr(driver, "_inspect_executor", inspect_executor)
    return driver, runtime, store, job, profile_path


def execute(driver, job, kind, bindings=None):
    return driver.execute_authorized_action(
        kind, bindings or {}, job["job_id"], job["owner_id"], job["owner_generation"]
    )


def test_seven_roles_intent_before_effect_exact_producer_and_distinct_verifications(
    tmp_path, monkeypatch
):
    driver, runtime, store, job, _ = setup(tmp_path, monkeypatch)
    results = [
        execute(driver, job, kind) for kind in ["reproduce", "agent", "qualify", "build", "deploy"]
    ]
    first_verify = execute(
        driver, job, "verify", {"deployment_action_id": results[-1]["action_id"]}
    )
    rollback = execute(driver, job, "rollback", {"deployment_action_id": results[-1]["action_id"]})
    second_verify = execute(driver, job, "verify", {"deployment_action_id": rollback["action_id"]})
    assert first_verify["action_id"] != second_verify["action_id"]
    assert len(LocalNativeTransport.effects) == 8
    assert len(store.actions(job["job_id"])) == 8
    for row in store.actions(job["job_id"]):
        plan = driver._plan(row)
        descriptor = runtime.descriptor(plan)
        assert (
            row["state"] == "TERMINAL" and descriptor["producer"] == row["descriptor"]["producer"]
        )
        assert descriptor["profile_digest"] != json_digest(
            read_json(Path(descriptor["profile_path"]))
        )
    assert store.audit_chain(job["job_id"])["events"] > 8
    assert store.deployment_slot()["action_id"] == rollback["action_id"]


def test_exact_stage_replay_after_owner_transfer_returns_original_identity_no_effect(
    tmp_path, monkeypatch
):
    driver, runtime, store, job, _ = setup(tmp_path, monkeypatch)
    original = execute(driver, job, "reproduce", {"invariant": "local"})
    store.release(job["job_id"], job["owner_id"], job["owner_generation"])
    successor = store.claim(job["job_id"], "new-controller", 60)
    repeated = execute(driver, successor, "reproduce", {"invariant": "local"})
    assert repeated == original and len(LocalNativeTransport.effects) == 1
    assert store.actions(job["job_id"])[0]["owner_generation"] == 1


def test_exception_gap_owner_loss_inspects_once_never_executes_again(tmp_path, monkeypatch):
    driver, runtime, store, job, _ = setup(tmp_path, monkeypatch)
    LocalNativeTransport.interrupted = True
    with pytest.raises(RuntimeError):
        execute(driver, job, "reproduce")
    held = store.actions(job["job_id"])[0]
    assert held["state"] == "INTENDED" and len(LocalNativeTransport.effects) == 1
    store.clock = lambda: time.time() + 3600
    monkeypatch.setattr(RemediationRuntimeConfig, "store", lambda _: store)
    observed = driver.inspect_authorized_action(held)
    assert observed["outcome"] == "succeeded" and len(LocalNativeTransport.effects) == 1
    store.reconcile_action(held["action_id"], "trusted-owner-loss-reconcile", observed)
    assert store.action(held["action_id"])["state"] == "TERMINAL"
    assert len(LocalNativeTransport.effects) == 1


@pytest.mark.parametrize("mutation", ["unknown", "runtime", "pipeline", "executable"])
def test_operator_profile_substitution_refuses_before_intent(tmp_path, monkeypatch, mutation):
    driver, runtime, store, job, profile_path = setup(tmp_path, monkeypatch)
    profile = read_json(profile_path)
    if mutation == "unknown":
        write(profile_path, {**profile, "model_chosen_executor": "other"})
    elif mutation == "runtime":
        write(profile_path, {**profile, "runtime_config_digest": HASH})
    elif mutation == "pipeline":
        Path(profile["pipeline_profile_path"]).write_text("{}\n")
    else:
        Path(profile["transport"]["executor"]).write_text("changed\n")
    with pytest.raises(RemediationRefusal):
        execute(driver, job, "reproduce")
    assert store.actions(job["job_id"]) == [] and LocalNativeTransport.effects == []


def test_unresolved_prior_native_work_refuses_competing_intent(tmp_path, monkeypatch):
    driver, runtime, store, job, _ = setup(tmp_path, monkeypatch)
    LocalNativeTransport.interrupted = True
    with pytest.raises(RuntimeError):
        execute(driver, job, "reproduce")
    with pytest.raises(RemediationRefusal, match="owed prior"):
        execute(driver, job, "qualify")
    assert len(store.actions(job["job_id"])) == len(LocalNativeTransport.effects) == 1


def test_policy_short_lease_refuses_without_silent_extension(tmp_path, monkeypatch):
    driver, runtime, store, job, _ = setup(tmp_path, monkeypatch)
    value = driver.policy.data
    value["budgets"]["lease_seconds"] = 59
    from gov_webui.remediation_policy import canonical

    policy = RemediationPolicy.from_bytes(canonical(value))
    with pytest.raises(RemediationRefusal, match="lease"):
        RemediationActionDriver(policy, store, driver.state_root)


def test_entire_action_deadline_clips_native_command_and_refuses_further_steps(
    tmp_path, monkeypatch
):
    driver, runtime, store, job, _ = setup(tmp_path, monkeypatch)
    clock = iter([100, 161])
    from types import SimpleNamespace

    monkeypatch.setattr(
        "gov_webui.remediation_driver.time", SimpleNamespace(monotonic=lambda: next(clock))
    )
    with pytest.raises(RemediationRefusal, match="deadline"):
        execute(driver, job, "reproduce")
    assert len(store.actions(job["job_id"])) == 1 and LocalNativeTransport.effects == []


@pytest.mark.parametrize(
    "image,source,ready,expected",
    [
        (HASH, "a" * 40, True, True),
        (HASH, "b" * 40, True, False),
        ("sha256:" + "c" * 64, "a" * 40, True, False),
        (HASH, "a" * 40, False, False),
    ],
)
def test_current_target_inspection_is_fixed_readonly_and_exact(
    tmp_path, monkeypatch, image, source, ready, expected
):
    driver, runtime, store, job, _ = setup(tmp_path, monkeypatch)
    deployed = execute(driver, job, "deploy")
    calls = []

    class Target:
        data = {"id": "local-product"}

        def inspect(self):
            calls.append("inspect")
            return {"image": image, "source_revision": source, "ready": ready}

    monkeypatch.setattr(
        "gov_webui.remediation_target.TrustedTargetAdapter.from_profile", lambda *args: Target()
    )
    facts = {**deployed["facts"], "deployment_action_id": deployed["action_id"]}
    assert driver.inspect_current_target(facts) is expected
    assert calls == ["inspect"] and len(LocalNativeTransport.effects) == 1


def test_missing_dispatch_after_intent_never_initializes_or_repeats_execution(
    tmp_path, monkeypatch
):
    driver, runtime, store, job, _ = setup(tmp_path, monkeypatch)
    original_prepare = LocalNativeTransport.prepare

    def stop_before_native(self, plan):
        raise RuntimeError("fixture death after registry intent before native prepare")

    monkeypatch.setattr(LocalNativeTransport, "prepare", stop_before_native)
    with pytest.raises(RuntimeError):
        execute(driver, job, "reproduce")
    row = store.actions(job["job_id"])[0]
    assert not runtime.executor_journal.exists()
    assert driver.inspect_authorized_action(row) is None
    monkeypatch.setattr(LocalNativeTransport, "prepare", original_prepare)
    with pytest.raises(RemediationRefusal, match="no second execution"):
        execute(driver, job, "reproduce")
    assert not runtime.executor_journal.exists() and LocalNativeTransport.effects == []


def test_native_timeout_shrinks_with_whole_sequence_deadline(tmp_path, monkeypatch):
    driver, runtime, store, job, _ = setup(tmp_path, monkeypatch)
    clock = iter([100, 101, 158])
    from types import SimpleNamespace

    monkeypatch.setattr(
        "gov_webui.remediation_driver.time", SimpleNamespace(monotonic=lambda: next(clock))
    )
    observed = []
    original_init = LocalNativeTransport.__init__

    def initialized(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self._run = lambda *args: observed.append(self.config.command_timeout_seconds)

    monkeypatch.setattr(LocalNativeTransport, "__init__", initialized)
    result = execute(driver, job, "reproduce")
    assert observed == [10, 2] and result["outcome"] == "succeeded"


@pytest.mark.parametrize("change", ["receipt", "provider_closed"])
def test_retained_physical_receipt_requires_exact_outcome_and_coding_closure(
    tmp_path, monkeypatch, change
):
    driver, runtime, store, job, _ = setup(tmp_path, monkeypatch)
    result = execute(driver, job, "agent")
    action = store.action(result["action_id"])
    governed = driver._governed(job["job_id"])
    governed.prepare_inspection(driver._plan(action))
    dispatch = driver._dispatch(runtime, governed.plan)
    outcome = governed.executor.journal.reconcile(dispatch).to_dict()
    receipts = governed.root.parent / "executor-receipts"
    for path in receipts.glob("*.json"):
        evidence = read_json(path)
        if change == "receipt":
            evidence["mechanics"]["receipt_digest"] = "sha256:" + "c" * 64
        else:
            evidence["mechanics"]["facts"]["provider_executions_closed"] = False
        write(path, evidence)
    with pytest.raises(RemediationRefusal):
        driver._physical_receipt(governed, action, dispatch, outcome)
    assert len(LocalNativeTransport.effects) == 1


def test_action_identity_matches_existing_controller_boundary(tmp_path, monkeypatch):
    driver, runtime, store, job, _ = setup(tmp_path, monkeypatch)
    result = execute(driver, job, "deploy")
    import re

    assert re.fullmatch(r"[0-9a-f]{64}", result["action_id"])
    assert driver._plan(store.action(result["action_id"])).action_id == result["action_id"]


def test_two_process_different_roles_share_one_job_owner_and_owner_death_releases(
    tmp_path, monkeypatch
):
    import multiprocessing

    context = multiprocessing.get_context("fork")
    driver, runtime, store, job, _ = setup(tmp_path, monkeypatch)
    held = context.Event()

    def owner():
        with driver._job_owner(job["job_id"]):
            held.set()
            # This wait has no shared semaphore requiring a dead child to wake.
            time.sleep(5)

    child = context.Process(target=owner)
    child.start()
    try:
        assert held.wait(3)
        independent = RemediationActionDriver(driver.policy, store, driver.state_root)
        with pytest.raises(RemediationRefusal, match="another controller"):
            execute(independent, job, "qualify")
        assert store.actions(job["job_id"]) == [] and not runtime.executor_journal.exists()
        child.terminate()
        child.join(3)
        assert not child.is_alive()
        result = execute(independent, job, "reproduce")
        assert result["outcome"] == "succeeded" and len(LocalNativeTransport.effects) == 1
    finally:
        if child.is_alive():
            child.terminate()
        child.join(3)


def test_nested_same_job_inspection_uses_one_kernel_owner(tmp_path, monkeypatch):
    driver, runtime, store, job, _ = setup(tmp_path, monkeypatch)
    with driver._job_owner(job["job_id"]):
        result = execute(driver, job, "reproduce")
        action = store.action(result["action_id"])
        assert driver.inspect_authorized_action(action) == action["result"]
    assert len(LocalNativeTransport.effects) == 1


def test_active_action_blocks_second_process_role_before_second_intent(tmp_path, monkeypatch):
    import multiprocessing

    context = multiprocessing.get_context("fork")
    driver, runtime, store, job, _ = setup(tmp_path, monkeypatch)
    held, release = context.Event(), context.Event()

    def active():
        original = LocalNativeTransport.__init__

        def initialized(self, *args, **kwargs):
            original(self, *args, **kwargs)

            def run(stage):
                if stage == "drive":
                    held.set()
                    assert release.wait(5)

            self._run = run

        LocalNativeTransport.__init__ = initialized
        execute(driver, job, "reproduce")

    child = context.Process(target=active)
    child.start()
    try:
        assert held.wait(3)
        rows = store.actions(job["job_id"])
        assert len(rows) == 1 and rows[0]["state"] == "INTENDED"
        independent = RemediationActionDriver(driver.policy, store, driver.state_root)
        with pytest.raises(RemediationRefusal, match="another controller"):
            execute(independent, job, "qualify")
        assert store.actions(job["job_id"]) == rows
        release.set()
        child.join(3)
        assert child.exitcode == 0
        final = store.actions(job["job_id"])
        assert len(final) == 1 and final[0]["state"] == "TERMINAL"
        assert final[0]["result"]["outcome"] == "succeeded"
    finally:
        release.set()
        if child.is_alive():
            child.terminate()
        child.join(3)
