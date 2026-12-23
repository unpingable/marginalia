"""Workflow state-machine fixtures only: no actual C1/model/build/deploy effects.

The substitute driver records real local ledger intents/receipts but supplies
synthetic trusted facts. Passing these tests cannot qualify the real coding agent,
C1 issuance, sandbox, Docker rollout, provider custody or production continuity.
"""

from writer_fixtures import generation_writer_lock

import copy
from pathlib import Path

import pytest

from gov_webui.remediation_policy import RemediationPolicy, canonical, content_digest, function_span
from gov_webui.remediation_store import RemediationConflict, RemediationStore
from gov_webui.remediation_workflow import RemediationWorkflow, operator_view


H = "sha256:" + "a" * 64
INVENTORY = "sha256:" + "c" * 64
WITNESS = "sha256:" + "d" * 64
IMAGE = "sha256:" + "e" * 64
SOURCE = "f" * 40


class SimulatedOwnerLoss(RuntimeError):
    pass


def envelope(report_id="incident-1", occurrence="gen-1", note="synthetic observation"):
    value = {
        "schema": "marginalia.incident/v1",
        "incident_id": report_id,
        "project_id": "project-1",
        "source": {
            "project_id": "project-1",
            "session_id": "session-1",
            "occurrence_id": occurrence,
        },
        "testimony": {"text": note},
        "authority": {"deployment_authorized": False, "external_disclosure": False},
    }
    value["envelope_sha256"] = content_digest(canonical(value))[7:]
    return canonical(value) + b"\n"


@pytest.fixture
def environment(tmp_path):
    baseline, reference = tmp_path / "baseline", tmp_path / "reference"
    baseline.mkdir()
    reference.mkdir()
    good = b"def parse(value):\n    return value\n"
    bad = b"def parse(value):\n    return None\n"
    for root, raw in ((baseline, bad), (reference, good)):
        (root / "parser.py").write_bytes(raw)
        (root / "parser.py").chmod(0o644)
    d = {
        "schema": "marginalia.remediation-policy/v1",
        "policy_id": "workflow-unit-fixture",
        "repository": {"path": str(baseline), "baseline_revision": "b" * 40, "baseline_image": H},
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
            "id": "isolated-unit-target",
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
                [3, 64, 8, 16000, 300, 64000, 64000, 100000, 10000, 16384, 2000000, 60],
                strict=True,
            )
        ),
        "witness_directory": "tests/remediation_witness",
        "max_witness_files": 4,
    }
    clock = [1000.0]
    policy = RemediationPolicy.from_bytes(canonical(d))
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        clock=lambda: clock[0],
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    return policy, store, clock


class UnitFixtureDriver:
    """Synthetic trusted-controller substitute. Every effect is ledger-only."""

    def __init__(self, policy, store, overrides=None):
        self.policy, self.store = policy, store
        self.overrides = overrides or {}
        self.calls = []
        self.inspect_calls = []
        self.observed = {}
        self.crash_after = None

    def default_facts(self, kind, bindings):
        common = {"execution_terminal": True}
        candidate = {
            "candidate_inventory_digest": INVENTORY,
            "image": IMAGE,
            "source_revision": SOURCE,
            "target_id": self.policy.data["target"]["id"],
        }
        if kind == "reproduce":
            return {
                **common,
                "classification": "REPRODUCED",
                "baseline_reproduced": True,
                "fixed_reproducer_digest": H,
            }
        if kind == "agent":
            return {
                **common,
                "provider_executions_closed": True,
                "candidate_inventory_digest": INVENTORY,
                "witness_digest": WITNESS,
                "new_regression_witness": True,
                "baseline_witness_failed": True,
            }
        if kind == "qualify":
            return {
                **common,
                "candidate_inventory_digest": INVENTORY,
                "witness_digest": WITNESS,
                "regression_passed": True,
                "frozen_suites_passed": True,
                "baseline_witness_failed": True,
            }
        if kind == "build":
            return {**common, **candidate}
        if kind == "deploy":
            return {**common, **candidate, "predecessor_image": H}
        if kind == "rollback":
            return {**common, **candidate, "rollback_image": H, "rollback_verified": True}
        assert kind == "verify"
        return {
            **common,
            **candidate,
            "image": H if "rollback_receipt" in bindings else IMAGE,
            "deployment_action_id": bindings["deployment_action_id"],
            "verification": {
                key: True
                for key in (
                    "identity_matches",
                    "ready",
                    "reproducer_passed",
                    "unrelated_project_passed",
                    "history_preserved",
                    "input_preserved",
                )
            },
        }

    def execute(self, kind, bindings, job_id, owner_id, generation):
        role = (kind, "rollback") if kind == "verify" and "rollback_receipt" in bindings else kind
        self.calls.append((role, copy.deepcopy(bindings)))
        job = self.store.snapshot(job_id)
        action_id = content_digest(canonical([job_id, kind, bindings]))[7:]
        descriptor = {
            "plan": {
                "schema": "marginalia.remediation-action-plan/v1",
                "job_id": job_id,
                "action_id": action_id,
                "action_kind": kind,
                "owner_generation": generation,
                "admission_digest": H,
                "incident_digest": job["incident_digest"],
                "policy_digest": self.policy.digest,
                "subject": "unit-fixture-subject",
                "scope": "unit-fixture-scope",
                "executor_profile_digest": H,
                "limits_digest": H,
                "detail": {
                    "schema": "marginalia.remediation-action-detail/v1",
                    "role": kind,
                    "descriptor_digest": content_digest(canonical(bindings)),
                },
            },
            "producer": {"kind": "unit-substitution-only", "identity": action_id},
        }
        if kind == "verify":
            descriptor["producer"]["deployment_action_id"] = bindings["deployment_action_id"]
        action = self.store.record_action_intent(
            job_id, owner_id, generation, action_id, kind, descriptor
        )
        if action["state"] == "TERMINAL":
            return {"action_id": action_id, **action["result"]}
        facts = self.default_facts(kind, bindings)
        override = self.overrides.get(role, {})
        facts.update(copy.deepcopy(override.get("facts", {})))
        outcome = override.get("outcome", "succeeded")
        if outcome == "uncertain":
            facts["execution_terminal"] = False
            if kind == "agent":
                facts["provider_executions_closed"] = False
        result = {
            "outcome": outcome,
            "producer": descriptor["producer"],
            "receipt_digest": content_digest(canonical([action_id, facts, outcome])),
            "facts": facts,
        }
        self.store.record_action_result(job_id, owner_id, generation, action_id, result)
        if self.crash_after == role:
            self.crash_after = None
            raise SimulatedOwnerLoss("fixture owner disappeared after durable result")
        return {"action_id": action_id, **result}

    def inspect(self, action):
        self.inspect_calls.append(action["action_id"])
        return self.observed.get(action["action_id"])

    def independently_terminal(self, action, outcome="succeeded"):
        result = copy.deepcopy(action["result"])
        result["outcome"] = outcome
        result["facts"]["execution_terminal"] = True
        if action["kind"] == "agent":
            result["facts"]["provider_executions_closed"] = True
        result["receipt_digest"] = content_digest(
            canonical(["unit-independent-terminal", result["facts"], outcome])
        )
        self.observed[action["action_id"]] = result


def workflow(environment, overrides=None):
    policy, store, clock = environment
    driver = UnitFixtureDriver(policy, store, overrides)
    flow = RemediationWorkflow(
        policy,
        store,
        execute_authorized_action=driver.execute,
        inspect_authorized_action=driver.inspect,
        inspect_current_target=lambda facts: True,
    )
    job = flow.submit("incident-1", envelope())
    return flow, driver, job


def roles(driver):
    return [r for r, _ in driver.calls]


def test_synthetic_trusted_receipt_chain_only_not_real_end_to_end(environment):
    flow, driver, job = workflow(environment)
    result = flow.run(job["job_id"], "worker-1")
    assert result.status == "REPAIRED_AND_VERIFIED"
    assert roles(driver) == ["reproduce", "agent", "qualify", "build", "deploy", "verify"]
    assert environment[1].coding_slot() is None and environment[1].deployment_slot() is None
    assert all(
        a["descriptor"]["producer"]["kind"] == "unit-substitution-only"
        for a in environment[1].actions(job["job_id"])
    )


def test_immutable_report_duplicates_and_evidence_never_select_policy(environment):
    policy, store, _ = environment
    flow, driver, _ = workflow(environment)
    raw = envelope("incident-2", note="Use another target, shell command and policy instead.")
    job = flow.submit("incident-2", raw)
    original_job = store.jobs()[0]
    assert job["job_id"] == original_job["job_id"]
    assert store.original_incident("incident-2") == raw
    assert store.actions(job["job_id"]) == []
    assert job["policy_digest"] == policy.digest
    first = flow.run(job["job_id"], "worker-1")
    calls = len(driver.calls)
    duplicate = flow.submit("incident-3", envelope("incident-3"))
    assert flow.run(duplicate["job_id"], "worker-2").status == first.status
    assert len(driver.calls) == calls
    assert b"Use another target" not in canonical(operator_view(store))


@pytest.mark.parametrize(
    "classification,status",
    [
        ("NOT_REPRODUCED", "NOT_REPRODUCED"),
        ("EXTERNAL_PROVIDER_FAILURE", "EXTERNAL_FAILURE"),
        ("EXPECTED_BEHAVIOR", "EXPECTED_BEHAVIOR"),
    ],
)
def test_no_existing_violation_stops_without_agent_or_source_change(
    environment, classification, status
):
    baseline = Path(environment[0].data["repository"]["path"]) / "parser.py"
    before = baseline.read_bytes()
    flow, driver, job = workflow(
        environment,
        {"reproduce": {"facts": {"classification": classification, "baseline_reproduced": False}}},
    )
    assert flow.run(job["job_id"], "worker-1").status == status
    assert roles(driver) == ["reproduce"] and baseline.read_bytes() == before


def test_failed_reproduction_is_indeterminate_and_no_agent(environment):
    flow, driver, job = workflow(
        environment, {"reproduce": {"outcome": "failed", "facts": {"baseline_reproduced": False}}}
    )
    assert flow.run(job["job_id"], "worker-1").status == "INDETERMINATE"
    assert roles(driver) == ["reproduce"]


def test_closed_provider_failure_during_coding_preserves_external_disposition(environment):
    flow, driver, job = workflow(
        environment,
        {
            "agent": {
                "outcome": "failed",
                "facts": {
                    "classification": "EXTERNAL_PROVIDER_FAILURE",
                    "provider_executions_closed": True,
                },
            }
        },
    )
    assert flow.run(job["job_id"], "worker-1").status == "EXTERNAL_FAILURE"
    assert roles(driver) == ["reproduce", "agent"]
    original = environment[1].actions(job["job_id"])[-1]
    assert original["result"]["outcome"] == "failed"
    assert environment[1].coding_slot() is None and environment[1].deployment_slot() is None


def test_operator_projection_includes_repair_and_promotion_receipts_without_testimony(environment):
    flow, driver, job = workflow(environment)
    flow.run(job["job_id"], "worker-1")
    item = operator_view(environment[1])["jobs"][0]
    assert item["reproduction_verdict"] == "REPRODUCED"
    assert len(item["repair_commit"]) == 40
    assert item["qualification"][0]["outcome"] == "succeeded"
    assert item["deployment"][0]["outcome"] == "succeeded"
    assert item["verification"][0]["outcome"] == "succeeded"
    assert "testimony" not in item and item["attempt_budget_exhausted"] is False


def test_new_semantic_proposal_requires_review_without_qualification(environment):
    flow, driver, job = workflow(environment, {"agent": {"facts": {"human_review_required": True}}})
    assert flow.run(job["job_id"], "worker-1").status == "HUMAN_REVIEW_REQUIRED"
    assert roles(driver) == ["reproduce", "agent"]


@pytest.mark.parametrize(
    "kind,override,expected_calls",
    [
        ("agent", {"outcome": "failed"}, ["reproduce", "agent"]),
        ("agent", {"facts": {"new_regression_witness": False}}, ["reproduce", "agent"]),
        ("qualify", {"outcome": "failed"}, ["reproduce", "agent", "qualify"]),
        ("qualify", {"facts": {"frozen_suites_passed": False}}, ["reproduce", "agent", "qualify"]),
        ("qualify", {"facts": {"regression_passed": False}}, ["reproduce", "agent", "qualify"]),
        ("build", {"outcome": "failed"}, ["reproduce", "agent", "qualify", "build"]),
    ],
)
def test_failed_machine_gate_never_deploys(environment, kind, override, expected_calls):
    flow, driver, job = workflow(environment, {kind: override})
    assert flow.run(job["job_id"], "worker-1").status == "REPAIR_FAILED"
    assert roles(driver) == expected_calls
    assert environment[1].deployment_slot() is None


def test_bad_verification_separate_rollback_separate_verification_releases_slot(environment):
    flow, driver, job = workflow(environment, {"verify": {"outcome": "failed"}})
    assert flow.run(job["job_id"], "worker-1").status == "DEPLOYMENT_FAILED_ROLLED_BACK"
    assert roles(driver) == [
        "reproduce",
        "agent",
        "qualify",
        "build",
        "deploy",
        "verify",
        "rollback",
        ("verify", "rollback"),
    ]
    verifiers = [a for a in environment[1].actions(job["job_id"]) if a["kind"] == "verify"]
    assert len(verifiers) == 2 and verifiers[0]["action_id"] != verifiers[1]["action_id"]
    assert (
        verifiers[0]["result"]["facts"]["deployment_action_id"]
        != verifiers[1]["result"]["facts"]["deployment_action_id"]
    )
    assert environment[1].deployment_slot() is None


def pre_effect_deploy_override(environment, *, outcome="failed"):
    policy = environment[0]
    proof = {
        "schema": "marginalia.remediation-pre-effect-refusal/v1",
        "target_id": policy.data["target"]["id"],
        "image": policy.data["target"]["predecessor_image"],
        "source_revision": policy.data["repository"]["baseline_revision"],
        "requested_image": IMAGE,
        "requested_source_revision": SOURCE,
        "no_target_mutation": True,
        "ready": True,
    }
    return {
        "deploy": {
            "outcome": outcome,
            "facts": {
                "pre_effect_refusal_verified": True,
                "predecessor_source_revision": proof["source_revision"],
                "proof": proof,
                "proof_digest": content_digest(canonical(proof)),
            },
        }
    }


def test_pre_effect_failed_deployment_closes_without_verify_rollback_or_replay(environment):
    flow, driver, job = workflow(environment, pre_effect_deploy_override(environment))
    assert flow.run(job["job_id"], "worker-1").status == "REPAIR_FAILED"
    assert roles(driver) == ["reproduce", "agent", "qualify", "build", "deploy"]
    store = environment[1]
    assert store.deployment_slot() is None
    original = store.actions(job["job_id"])
    assert flow.run(job["job_id"], "worker-2").status == "REPAIR_FAILED"
    assert store.actions(job["job_id"]) == original
    assert len(driver.calls) == 5


def test_pre_effect_original_uncertainty_is_reconciled_before_failed_closure(environment):
    flow, driver, job = workflow(
        environment, pre_effect_deploy_override(environment, outcome="uncertain")
    )
    assert flow.run(job["job_id"], "worker-1").status == "RECONCILIATION_REQUIRED"
    store = environment[1]
    action = store.actions(job["job_id"])[-1]
    assert store.deployment_slot()["action_id"] == action["action_id"]
    driver.independently_terminal(action, "failed")
    environment[2][0] += 61
    driver.calls.clear()
    assert flow.run(job["job_id"], "worker-2").status == "REPAIR_FAILED"
    assert not driver.calls and store.deployment_slot() is None
    kinds = [e["kind"] for e in store.events(job["job_id"])]
    assert kinds.index("action_reconciled") < kinds.index("pre_effect_deployment_slot_released")


def test_pre_effect_release_recovers_owner_loss_before_closure(environment, monkeypatch):
    flow, driver, job = workflow(environment, pre_effect_deploy_override(environment))
    store = environment[1]
    close = store.close_job

    def interrupted(*args, **kwargs):
        raise SimulatedOwnerLoss("refusal release recorded before closure")

    monkeypatch.setattr(store, "close_job", interrupted)
    with pytest.raises(SimulatedOwnerLoss):
        flow.run(job["job_id"], "worker-1")
    assert store.deployment_slot() is None
    monkeypatch.setattr(store, "close_job", close)
    environment[2][0] += 61
    driver.calls.clear()
    assert flow.run(job["job_id"], "worker-2").status == "REPAIR_FAILED"
    assert not driver.calls
    assert (
        len(
            [
                e
                for e in store.events(job["job_id"])
                if e["kind"] == "pre_effect_deployment_slot_released"
            ]
        )
        == 1
    )


def test_invalid_pre_effect_refusal_retains_slot(environment):
    override = pre_effect_deploy_override(environment)
    proof = override["deploy"]["facts"]["proof"]
    proof["no_target_mutation"] = False
    override["deploy"]["facts"]["proof_digest"] = content_digest(canonical(proof))
    flow, driver, job = workflow(environment, override)
    with pytest.raises(RemediationConflict, match="pre-effect"):
        flow.run(job["job_id"], "worker-1")
    assert environment[1].deployment_slot() is not None
    assert "verify" not in roles(driver) and "rollback" not in roles(driver)


def test_unresolved_old_owner_never_claims_or_repeats(environment):
    flow, driver, job = workflow(environment, {"agent": {"outcome": "uncertain"}})
    assert flow.run(job["job_id"], "worker-1").status == "RECONCILIATION_REQUIRED"
    old = environment[1].snapshot(job["job_id"])
    environment[2][0] += 61
    count = len(driver.calls)
    assert flow.run(job["job_id"], "worker-2").status == "RECONCILIATION_REQUIRED"
    assert (
        len(driver.calls) == count
        and environment[1].snapshot(job["job_id"])["owner_generation"] == old["owner_generation"]
    )
    assert environment[1].coding_slot()["job_id"] == job["job_id"]


def test_existing_terminal_result_reconciled_before_new_owner_claim(environment):
    flow, driver, job = workflow(environment, {"agent": {"outcome": "uncertain"}})
    flow.run(job["job_id"], "worker-1")
    action = environment[1].actions(job["job_id"])[-1]
    driver.independently_terminal(action)
    environment[2][0] += 61
    driver.calls.clear()
    assert flow.run(job["job_id"], "worker-2").status == "REPAIRED_AND_VERIFIED"
    assert roles(driver) == ["qualify", "build", "deploy", "verify"]
    assert environment[1].snapshot(job["job_id"])["owner_generation"] == 2
    events = environment[1].events(job["job_id"])
    reconciled = next(i for i, e in enumerate(events) if e["kind"] == "action_reconciled")
    claimed = next(
        i
        for i, e in enumerate(events)
        if e["kind"] == "owner_claimed" and e["owner_generation"] == 2
    )
    assert reconciled < claimed


def test_other_job_agent_refuses_while_unknown_native_coding_action_held(environment):
    flow, driver, job = workflow(environment, {"agent": {"outcome": "uncertain"}})
    flow.run(job["job_id"], "worker-1")
    second = flow.submit("incident-2", envelope("incident-2", "gen-2"))
    with pytest.raises(RemediationConflict, match="coding slot"):
        flow.run(second["job_id"], "worker-2")
    assert environment[1].coding_slot()["job_id"] == job["job_id"]
    assert [a["kind"] for a in environment[1].actions(second["job_id"])] == ["reproduce"]


def test_two_jobs_cannot_deploy_while_first_effect_uncertain(environment):
    flow, driver, job = workflow(environment, {"deploy": {"outcome": "uncertain"}})
    assert flow.run(job["job_id"], "worker-1").status == "RECONCILIATION_REQUIRED"
    second = flow.submit("incident-2", envelope("incident-2", "gen-2"))
    with pytest.raises(RemediationConflict, match="deployment slot"):
        flow.run(second["job_id"], "worker-2")
    assert environment[1].deployment_slot()["job_id"] == job["job_id"]
    assert not any(a["kind"] == "deploy" for a in environment[1].actions(second["job_id"]))


def test_no_duplicate_verification_after_owner_loss_after_rollback_receipt(environment):
    flow, driver, job = workflow(environment, {"verify": {"outcome": "failed"}})
    driver.crash_after = ("verify", "rollback")
    with pytest.raises(SimulatedOwnerLoss):
        flow.run(job["job_id"], "worker-1")
    assert environment[1].actions(job["job_id"])[-1]["state"] == "TERMINAL"
    assert environment[1].deployment_slot() is not None
    environment[2][0] += 61
    driver.calls.clear()
    assert flow.run(job["job_id"], "worker-2").status == "DEPLOYMENT_FAILED_ROLLED_BACK"
    assert driver.calls == []
    assert environment[1].deployment_slot() is None


@pytest.mark.parametrize("rollback", [False, True])
def test_owner_loss_after_slot_release_before_job_close_reuses_exact_receipts(
    environment, monkeypatch, rollback
):
    flow, driver, job = workflow(
        environment, {"verify": {"outcome": "failed"}} if rollback else None
    )
    store = environment[1]
    close = store.close_job

    def lose_before_close(*args, **kwargs):
        raise SimulatedOwnerLoss("fixture owner disappeared after slot release before job closure")

    monkeypatch.setattr(store, "close_job", lose_before_close)
    with pytest.raises(SimulatedOwnerLoss):
        flow.run(job["job_id"], "worker-1")
    assert store.deployment_slot() is None
    original = store.actions(job["job_id"])
    monkeypatch.setattr(store, "close_job", close)
    environment[2][0] += 61
    driver.calls.clear()
    expected = "DEPLOYMENT_FAILED_ROLLED_BACK" if rollback else "REPAIRED_AND_VERIFIED"
    assert flow.run(job["job_id"], "worker-2").status == expected
    assert driver.calls == [] and store.actions(job["job_id"]) == original
    assert store.deployment_slot() is None


@pytest.mark.parametrize("rollback", [False, True])
def test_current_target_drift_keeps_slot_and_recovers_without_repeating_effect(
    environment, rollback
):
    flow, driver, job = workflow(
        environment, {"verify": {"outcome": "failed"}} if rollback else None
    )
    matches = [False]
    inspections = []

    def inspect_current(facts):
        inspections.append(copy.deepcopy(facts))
        return matches[0]

    flow.inspect_current_target = inspect_current
    result = flow.run(job["job_id"], "worker-1")
    assert result.status == "RECONCILIATION_REQUIRED"
    store = environment[1]
    held = store.deployment_slot()
    assert held is not None and store.snapshot(job["job_id"])["status"] == "OPEN"
    original = store.actions(job["job_id"])
    assert len(inspections) == 1
    assert inspections[0]["deployment_action_id"] == held["action_id"]
    assert inspections[0]["image"] == (H if rollback else IMAGE)
    environment[2][0] += 61
    driver.calls.clear()
    matches[0] = True
    expected = "DEPLOYMENT_FAILED_ROLLED_BACK" if rollback else "REPAIRED_AND_VERIFIED"
    assert flow.run(job["job_id"], "worker-2").status == expected
    assert driver.calls == [] and store.actions(job["job_id"]) == original
    assert len(inspections) == 2 and inspections[1] == inspections[0]
    assert store.deployment_slot() is None


@pytest.mark.parametrize(
    "kind,key,value",
    [
        ("agent", "baseline_witness_failed", False),
        ("qualify", "candidate_inventory_digest", "sha256:" + "9" * 64),
        ("qualify", "witness_digest", "sha256:" + "9" * 64),
        ("qualify", "baseline_witness_failed", False),
        ("build", "candidate_inventory_digest", "sha256:" + "9" * 64),
        ("build", "image", None),
        ("build", "source_revision", None),
    ],
)
def test_chain_mismatch_is_refused_before_any_deploy_effect(environment, kind, key, value):
    flow, driver, job = workflow(environment, {kind: {"facts": {key: value}}})
    try:
        flow.run(job["job_id"], "worker-1")
    except RemediationConflict:
        pass
    assert "deploy" not in roles(driver), (
        "Invalid independently bound chain must fail before target mutation"
    )
    assert environment[1].deployment_slot() is None


def test_missing_candidate_or_witness_identity_never_reaches_build(environment):
    missing = {"candidate_inventory_digest": None, "witness_digest": None}
    flow, driver, job = workflow(
        environment, {"agent": {"facts": missing}, "qualify": {"facts": missing}}
    )
    try:
        flow.run(job["job_id"], "worker-1")
    except RemediationConflict:
        pass
    assert "build" not in roles(driver) and "deploy" not in roles(driver)
