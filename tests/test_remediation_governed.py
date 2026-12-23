# SPDX-License-Identifier: Apache-2.0
"""Real journal/registry fences and substituted native command transport."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from gov_webui.generation_executor import AttemptState, DocketDispatch
from gov_webui.generation_worker import WorkerConfig
from gov_webui.remediation_boundaries import (
    RemediationRefusal,
    RemediationRuntimeConfig,
    read_json,
)
from gov_webui.remediation_executor_cli import (
    RemediationExecutor,
    RemediationMechanicsResult,
    parse_dispatch,
)
from gov_webui.remediation_governed import GovernedRemediation
from test_remediation_boundaries import HASH, action, installed, write


def dispatch(plan, *, attempt=HASH, marker=HASH):
    return DocketDispatch(attempt, marker, plan.schema, plan.identity, plan.subject, plan.scope)


def configured_executor(config, plan, callback, inspector=None):
    plan_path = write(config.executor_journal.parent / (plan.action_id + "-plan.json"), plan.data)
    config_path = write(
        config.executor_journal.parent / (plan.action_id + "-config.json"),
        {**config.data, "action_plan": str(plan_path)},
    )
    configured = RemediationRuntimeConfig.from_file(config_path)
    return RemediationExecutor(
        configured, execute_action=callback, inspect_action=inspector or callback
    )


def mechanics(context, outcome="success"):
    return RemediationMechanicsResult(
        outcome,
        HASH,
        context.action["descriptor"]["producer"],
        {
            "execution_terminal": outcome != "indeterminate",
            "provider_executions_closed": outcome != "indeterminate",
        },
    )


def test_execute_terminal_replay_returns_same_four_fields_no_new_effect(tmp_path):
    config, store, job, _ = installed(tmp_path)
    plan = action(config, store, job)
    calls = []

    def callback(context):
        calls.append(context.plan.identity)
        assert context.store.action(plan.action_id)["state"] == "INTENDED"
        assert executor.journal.state(HASH) == AttemptState.EXECUTING
        return mechanics(context)

    executor = configured_executor(config, plan, callback)
    first = executor.execute(dispatch(plan))
    assert set(first.to_dict()) == {"attempt", "marker", "receipt", "outcome"}
    assert first.outcome == "success" and calls == [plan.identity]
    reopened = configured_executor(config, plan, lambda _: pytest.fail("terminal replay executed"))
    assert reopened.execute(dispatch(plan)) == reopened.reconcile(dispatch(plan)) == first
    assert store.action(plan.action_id)["state"] == "TERMINAL"
    assert store.audit_chain(job["job_id"])["events"] >= 4


def test_two_independent_executors_exact_intent_has_one_effect(tmp_path):
    config, store, job, _ = installed(tmp_path)
    plan = action(config, store, job)
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def callback(context):
        calls.append(context.plan.identity)
        entered.set()
        assert release.wait(5)
        return mechanics(context)

    first = configured_executor(config, plan, callback)
    second = configured_executor(config, plan, lambda _: pytest.fail("duplicate effect"))
    with ThreadPoolExecutor(max_workers=1) as pool:
        active = pool.submit(first.execute, dispatch(plan))
        try:
            assert entered.wait(5)
            other = second.execute(dispatch(plan))
            assert other.outcome == "indeterminate"
            with pytest.raises(RemediationRefusal, match="different exact dispatch"):
                second.execute(dispatch(plan, attempt="sha256:" + "d" * 64))
            assert calls == [plan.identity]
        finally:
            release.set()
        completed = active.result(timeout=5)
    assert second.execute(dispatch(plan)) == completed


def test_mechanics_exception_after_intent_never_resubmits_inspection_only(tmp_path, monkeypatch):
    config, store, job, _ = installed(tmp_path)
    plan = action(config, store, job)
    calls = []
    observations = []

    def interrupted(context):
        calls.append("effect")
        raise RuntimeError("local fixture interrupted after effect")

    def inspect(context):
        observations.append("inspect-original-producer")
        return mechanics(context, "failure")

    executor = configured_executor(config, plan, interrupted, inspect)
    with pytest.raises(RuntimeError):
        executor.execute(dispatch(plan))
    reopened = configured_executor(config, plan, lambda _: pytest.fail("replayed"), inspect)
    assert reopened.execute(dispatch(plan)).outcome == "indeterminate"
    assert reopened.journal.state(HASH) == AttemptState.EXECUTING
    store.clock = lambda: time.time() + 3600
    monkeypatch.setattr(RemediationRuntimeConfig, "store", lambda _: store)
    assert reopened.reconcile(dispatch(plan)).outcome == "failure"
    assert reopened.reconcile(dispatch(plan)).outcome == "failure"
    assert calls == ["effect"] and observations == ["inspect-original-producer"]
    assert store.action(plan.action_id)["state"] == "INTENDED"
    # Independent trusted controller, not Docket, accepts exact retained facts.
    store.reconcile_action(
        plan.action_id,
        "independent-controller",
        {
            "outcome": "failed",
            "producer": store.action(plan.action_id)["descriptor"]["producer"],
            "receipt_digest": HASH,
            "facts": {"execution_terminal": True, "provider_executions_closed": True},
        },
    )
    assert store.action(plan.action_id)["state"] == "TERMINAL"


def test_owner_expiry_during_effect_retains_terminal_receipt_not_registry_acceptance(
    tmp_path, monkeypatch
):
    config, store, job, _ = installed(tmp_path)
    plan = action(config, store, job)
    monkeypatch.setattr(RemediationRuntimeConfig, "store", lambda _: store)

    def callback(context):
        store.clock = lambda: time.time() + 3600
        return mechanics(context)

    executor = configured_executor(config, plan, callback)
    result = executor.execute(dispatch(plan))
    assert result.outcome == "success"
    assert store.action(plan.action_id)["state"] == "INTENDED"
    receipts = [read_json(path) for path in executor.receipts.glob("*.json")]
    assert any(row["schema"].endswith("acceptance-refused/v1") for row in receipts)
    assert executor.execute(dispatch(plan)) == result


def test_unproved_inspection_and_foreign_dispatch_never_invoke_handlers(tmp_path):
    config, store, job, _ = installed(tmp_path)
    plan = action(config, store, job)
    executor = configured_executor(config, plan, lambda _: pytest.fail("not admitted"))
    with pytest.raises(RemediationRefusal, match="existing exact dispatch"):
        executor.reconcile(dispatch(plan))
    other = DocketDispatch(HASH, HASH, plan.schema, HASH, plan.subject, plan.scope)
    with pytest.raises(RemediationRefusal, match="substituted"):
        executor.execute(other)
    with pytest.raises(RemediationRefusal):
        parse_dispatch(b'{"attempt":"classic"}')


def transport(tmp_path):
    paths = []
    for name in (
        "ag-loopctl",
        "docket",
        "observation",
        "standing",
        "docket-standing",
        "executor",
        "issuer",
        "evidence",
    ):
        path = tmp_path / "installed" / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"operator-installed-local-fixture")
        paths.append(path)
    return WorkerConfig(tmp_path / "unused-household-root", *paths)


class NativeFixture:
    """Fixed command substitution, not qualification of native binaries."""

    def __init__(self, governed):
        self.governed = governed
        self.calls = []
        self.meta = None
        self.counter = None
        self.has_prior = False

    def run(self, *argv):
        self.calls.append(argv)
        op = argv[0]
        if op == "seal-runtime-profile":
            self.governed.runtime_profile.write_text('{"fixture":"sealed"}')
        elif op == "verify-runtime-profile":
            pass
        elif op == "init":
            self.governed.database.touch()
            self.set_action(self.governed.plan)
        elif op == "inspect":
            return {"current": {"state": {self.counter: {"meta": self.meta}}}}
        elif op == "continue":
            value = read_json(Path(argv[argv.index("--input") + 1]))
            assert set(value) == {"occurrence", "expected_ag_work"}
            self.set_action(self.governed.plan)
            self.has_prior = True
        else:
            if op == "record-proposal":
                proposal = read_json(Path(argv[argv.index("--input") + 1]))
                expected = "successor" if self.has_prior else "initial"
                assert proposal["class"] == expected, "native continuation proposal class"
            self.counter = {
                "record-proposal": "proposal_recorded",
                "require-standing": "standing_required",
                "decide": "admissible_pending_authorization",
                "authorize": "authorization_consumed",
                "dispatch": "dispatched",
                "poll": "settled_observation_required",
                "recover": "settled_observation_required",
            }[op]
        return {}

    def set_action(self, plan):
        self.meta = {
            "key": {"campaign": plan.campaign, "occurrence": plan.occurrence},
            "program": plan.program,
            "expected_work": plan.identity,
        }
        self.counter = "observation_required"


def governed_fixture(tmp_path, monkeypatch):
    config, store, job, _ = installed(tmp_path)
    transport_config = transport(tmp_path)
    root = config.executor_journal.parent.parent.parent
    governed = GovernedRemediation(transport_config, config, root)
    native = NativeFixture(governed)
    monkeypatch.setattr(governed, "_run", native.run)
    monkeypatch.setattr(
        governed, "_trust_config", lambda: {"issuers": [{"fixture": "existing enrollment"}]}
    )
    return config, store, job, governed, native


def test_native_continuation_retains_job_profile_and_genesis_bytes(tmp_path, monkeypatch):
    config, store, job, governed, native = governed_fixture(tmp_path, monkeypatch)
    first = action(config, store, job)
    governed.prepare(first)
    assert read_json(governed.proposal_path)["class"] == "initial"
    assert governed.drive() == "settled_observation_required"
    static = [
        governed.config_dir / name
        for name in (
            "catalog.json",
            "runtime-profile-enrollment.json",
            "docket-trust.json",
            "genesis.json",
        )
    ]
    pinned = [path.read_bytes() for path in static]
    store.record_action_result(
        job["job_id"],
        job["owner_id"],
        1,
        first.action_id,
        {
            "outcome": "succeeded",
            "producer": store.action(first.action_id)["descriptor"]["producer"],
            "receipt_digest": HASH,
            "facts": {"execution_terminal": True, "provider_executions_closed": True},
        },
    )
    second = action(config, store, job, action_id="action-2", kind="qualify")
    governed.prepare(second)
    assert read_json(governed.proposal_path)["class"] == "successor"
    assert [path.read_bytes() for path in static] == pinned
    assert len([c for c in native.calls if c[0] == "continue"]) == 1
    governed.prepare(second)
    assert len([c for c in native.calls if c[0] == "continue"]) == 1
    assert governed.drive() == "settled_observation_required"
    assert len([c for c in native.calls if c[0] == "seal-runtime-profile"]) == 1
    assert len([c for c in native.calls if c[0] == "dispatch"]) == 2
    assert "generation-worker" not in str(governed._docket_arguments())
    assert str(governed.config.contexts_root) not in str(native.calls)


def test_native_open_unsettled_occurrence_refuses_and_dispatch_gap_recovers(tmp_path, monkeypatch):
    config, store, job, governed, native = governed_fixture(tmp_path, monkeypatch)
    first = action(config, store, job)
    governed.prepare(first)
    second = action(config, store, job, action_id="action-2", kind="qualify")
    with pytest.raises(RemediationRefusal, match="not settled"):
        governed.prepare(second)
    assert not any(c[0] == "continue" for c in native.calls)
    governed.prepare(first)
    native.counter = "authorization_consumed"
    governed._mark_dispatch_started()
    assert governed.drive() == "settled_observation_required"
    assert any(c[0] == "recover" for c in native.calls)
    assert not any(c[0] == "dispatch" for c in native.calls)


def test_native_inspection_ambiguous_coordinates_refuse():
    with pytest.raises(RemediationRefusal, match="ambiguous"):
        GovernedRemediation._meta(
            {
                "current": {
                    "state": {"proposal_recorded": {"left": {"meta": {}}, "right": {"meta": {}}}}
                }
            }
        )


def test_agent_process_terminal_without_provider_closure_keeps_intent(tmp_path):
    config, store, job, _ = installed(tmp_path)
    plan = action(config, store, job)

    def callback(context):
        return RemediationMechanicsResult(
            "success",
            HASH,
            context.action["descriptor"]["producer"],
            {"execution_terminal": True, "provider_executions_closed": False},
        )

    def inspect(context):
        return RemediationMechanicsResult(
            "indeterminate",
            HASH,
            context.action["descriptor"]["producer"],
            {"execution_terminal": False, "provider_executions_closed": False},
        )

    executor = configured_executor(config, plan, callback, inspect)
    with pytest.raises(RemediationRefusal, match="provider execution closure"):
        executor.execute(dispatch(plan))
    assert executor.journal.state(HASH) == AttemptState.EXECUTING
    assert store.action(plan.action_id)["state"] == "INTENDED"
    assert store.coding_slot()["action_id"] == plan.action_id
    assert executor.execute(dispatch(plan)).outcome == "indeterminate"
    assert executor.reconcile(dispatch(plan)).outcome == "indeterminate"
    assert store.coding_slot()["action_id"] == plan.action_id


def test_owner_loss_native_recovery_reads_exact_custody_without_authorization(
    tmp_path, monkeypatch
):
    config, store, job, governed, native = governed_fixture(tmp_path, monkeypatch)
    plan = action(config, store, job)
    governed.prepare(plan)
    native.counter = "dispatched"
    store.clock = lambda: time.time() + 3600
    monkeypatch.setattr(RemediationRuntimeConfig, "store", lambda _: store)
    with pytest.raises(Exception):
        governed.prepare(plan)
    before = len(native.calls)
    governed.prepare_inspection(plan)
    assert governed.recover() == "settled_observation_required"
    assert {c[0] for c in native.calls[before:]} <= {"verify-runtime-profile", "inspect", "recover"}
    with pytest.raises(RemediationRefusal, match="effect authority"):
        governed.drive()
    assert store.action(plan.action_id)["state"] == "INTENDED"
    assert not any(c[0] in {"dispatch", "authorize", "continue"} for c in native.calls[before:])


def test_inspection_missing_native_state_does_not_initialize(tmp_path, monkeypatch):
    config, store, job, governed, native = governed_fixture(tmp_path, monkeypatch)
    plan = action(config, store, job)
    with pytest.raises(RemediationRefusal):
        governed.prepare_inspection(plan)
    assert native.calls == []
    assert not governed.database.exists()


def test_fixed_controller_bytes_not_configurable_module_name(tmp_path, monkeypatch):
    import sys
    import types
    import gov_webui
    from gov_webui.remediation_executor_cli import _installed_handlers

    config, store, job, _ = installed(tmp_path)
    path = tmp_path / "shipped-controller.py"
    path.write_text("# exact shipped local module\n")
    module = types.ModuleType("gov_webui.remediation_controller_handlers")
    module.__file__ = str(path)
    module.execute_action = lambda _: pytest.fail("hash check executed mechanics")
    module.inspect_action = module.execute_action
    monkeypatch.setitem(sys.modules, "gov_webui.remediation_controller_handlers", module)
    monkeypatch.setattr(gov_webui, "remediation_controller_handlers", module, raising=False)
    with pytest.raises(RemediationRefusal, match="installed profile"):
        _installed_handlers(config)
