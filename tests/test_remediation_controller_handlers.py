"""Local handler boundary fixtures only; no Docker/provider/deployment effects.

These cases exercise actual handler methods with trusted mechanics substituted.
They do not qualify constructor enrollment, C1 issuance, real images or rollout.
"""

import copy
import json
from types import SimpleNamespace

import pytest

from gov_webui import remediation_controller_handlers as handlers
from gov_webui.remediation_controllers import ControllerRefusal


H = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
INVENTORY = "sha256:" + "c" * 64
SOURCE = "d" * 40
JOB = "unit-job"


class Records:
    def __init__(self, rows):
        self.rows = rows

    def actions(self, job):
        return [copy.deepcopy(row) for row in self.rows if row["job_id"] == job]

    def action(self, action_id):
        return copy.deepcopy(next(row for row in self.rows if row["action_id"] == action_id))


def row(kind, action_id, *, outcome="succeeded", facts=None):
    return {
        "kind": kind,
        "action_id": action_id,
        "job_id": JOB,
        "state": "TERMINAL",
        "result": {
            "outcome": outcome,
            "receipt_digest": H,
            "facts": {"execution_terminal": True, **(facts or {})},
        },
    }


@pytest.fixture
def mechanics(tmp_path):
    """Bypass enrollment only; test concrete method predicates, not constructor."""
    m = object.__new__(handlers.PipelineMechanics)
    qualified = {
        "candidate_inventory_digest": INVENTORY,
        "witness_digest": H,
        "baseline_witness_failed": True,
        "new_regression_witness": True,
        "frozen_suites_passed": True,
        "regression_passed": True,
        "qualification_receipt_digest": H,
    }
    built = {
        "candidate_inventory_digest": INVENTORY,
        "image": H,
        "source_revision": SOURCE,
        "qualification_receipt_digest": H,
    }
    m.context = SimpleNamespace(
        plan=SimpleNamespace(job_id=JOB, action_id="e" * 64),
        descriptor={
            "bindings": {
                "deployment_action_id": "deployed",
                "failed_verification_receipt": H,
                "reproduction_receipt": H,
                "agent_receipt": H,
                "qualification_receipt": H,
                "build_receipt": H,
                "deployment_receipt": H,
                "rollback_receipt": H,
            }
        },
        store=Records(
            [
                row("reproduce", "reproduced", facts={"baseline_reproduced": True}),
                row("agent", "coded", facts=qualified),
                row("qualify", "qualified", facts=qualified),
                row("build", "built", facts=built),
                row("deploy", "deployed", facts={**built, "target_id": "unit-target"}),
                row(
                    "verify",
                    "failed-verify",
                    outcome="failed",
                    facts={**built, "deployment_action_id": "deployed", "target_id": "unit-target"},
                ),
            ]
        ),
    )
    m.policy = SimpleNamespace(
        data={"target": {"id": "unit-target", "profile_sha256": H, "predecessor_image": OTHER}},
        verify_candidate=lambda *args: {"inventory_digest": INVENTORY},
    )
    m._witness_identity = lambda: (tmp_path / "candidate/witness.json", H)
    m.profile = {"target_profile_path": str(tmp_path / "target.json"), "target_profile_digest": H}
    m.candidate, m.reference, m.baseline = (
        tmp_path / name for name in ("candidate", "reference", "baseline")
    )
    target = SimpleNamespace(
        data={"id": "unit-target", "predecessor": {"source_revision": SOURCE}},
        _rollback_proof=lambda: None,
    )
    m._target = lambda: target
    calls = []

    class SubstituteDeployment:
        def deploy(self, action_id, **kwargs):
            calls.append(("deploy", action_id, kwargs))
            return {"status": "DEPLOYED"}

        def verify(self, action_id, **kwargs):
            calls.append(("verify", action_id, kwargs))
            return {
                "status": "REPAIRED_AND_VERIFIED",
                "verification": {
                    k: True
                    for k in (
                        "identity_matches",
                        "ready",
                        "reproducer_passed",
                        "unrelated_project_passed",
                        "history_preserved",
                        "input_preserved",
                    )
                },
            }

        def rollback(self, action_id, **kwargs):
            calls.append(("rollback", action_id, kwargs))
            return {
                "status": "DEPLOYMENT_FAILED_ROLLED_BACK",
                "rollback_image": OTHER,
                "rollback_verified": True,
            }

    m._deployment_controller = lambda: SubstituteDeployment()
    return m, calls


def test_qualification_passed_is_terminal_unit_substitution(mechanics):
    m, _ = mechanics
    m._test = lambda *args: {"passed": True, "status": "passed", "receipt_sha256": H[7:]}
    outcome, facts = m.qualify()
    assert outcome == "success" and facts["execution_terminal"] is True


def test_indeterminate_qualification_never_inherits_previous_stage_terminality(mechanics):
    m, _ = mechanics
    m._test = lambda *args: {"passed": False, "status": "indeterminate", "receipt_sha256": H[7:]}
    outcome, facts = m.qualify()
    assert facts["execution_terminal"] is False
    assert outcome == "indeterminate"


def test_candidate_inventory_change_refuses_qualification_before_runner(mechanics):
    m, calls = mechanics
    m.policy.verify_candidate = lambda *args: {"inventory_digest": OTHER}
    m._test = lambda *args: pytest.fail("Unqualified candidate must not start another runner")
    with pytest.raises(ControllerRefusal, match="candidate changed"):
        m.qualify()
    assert calls == []


def test_target_profile_digest_must_equal_operator_policy_binding(mechanics, monkeypatch):
    m, calls = mechanics
    m.profile["target_profile_digest"] = OTHER
    monkeypatch.setattr(
        handlers.TrustedTargetAdapter,
        "from_profile",
        lambda *args: SimpleNamespace(data={"id": "unit-target"}),
    )
    with pytest.raises(ControllerRefusal):
        handlers.PipelineMechanics._target(m)
    assert calls == []


def test_matching_target_profile_identity_is_admitted_unit_substitution(mechanics, monkeypatch):
    m, _ = mechanics
    jobs = m.candidate.parent / "jobs"
    m.profile["jobs_root"] = str(jobs)
    calls = []
    target = SimpleNamespace(
        data={"id": "unit-target"},
        bind_candidate_source=lambda candidate, **bindings: calls.append((candidate, bindings)),
    )
    monkeypatch.setattr(handlers.TrustedTargetAdapter, "from_profile", lambda *args: target)
    for job_id in (JOB, "next-job"):
        m.context.plan.job_id = job_id
        m.candidate = jobs / job_id / "candidate"
        assert handlers.PipelineMechanics._target(m) is target
    assert calls == [
        (jobs / job / "candidate", {"jobs_root": str(jobs), "job_id": job})
        for job in (JOB, "next-job")
    ]


@pytest.mark.parametrize("substitution", ["receipt", "deployment", "verified-deployment"])
def test_rollback_uses_exact_authorized_failed_verification_chain(mechanics, substitution):
    m, calls = mechanics
    if substitution == "receipt":
        m.context.descriptor["bindings"]["failed_verification_receipt"] = OTHER
    elif substitution == "deployment":
        m.context.descriptor["bindings"]["deployment_action_id"] = "another-deployment"
    else:
        m.context.store.rows[-1]["result"]["facts"]["deployment_action_id"] = "another-deployment"
    with pytest.raises(ControllerRefusal):
        m.rollback()
    assert calls == []


def test_rollback_preserves_independent_verified_predecessor_fact(mechanics):
    m, calls = mechanics
    outcome, facts = m.rollback()
    assert outcome == "success" and calls[0][0] == "rollback"
    assert facts.get("rollback_verified") is True
    assert facts["rollback_image"] == OTHER


def test_indeterminate_verification_does_not_claim_local_execution_closed(mechanics):
    m, calls = mechanics

    class UnsettledVerifier:
        def verify(self, action_id, **kwargs):
            calls.append(("verify", action_id, kwargs))
            return {
                "status": "INDETERMINATE",
                "diagnostic_code": "verification_requires_reconciliation",
            }

    m._deployment_controller = lambda: UnsettledVerifier()
    outcome, facts = m.verify()
    assert outcome == "indeterminate" and facts["execution_terminal"] is False


def test_incomplete_deployment_retains_uncertainty(mechanics):
    m, calls = mechanics

    class UnsettledDeployment:
        def deploy(self, action_id, **kwargs):
            calls.append(("deploy", action_id, kwargs))
            return {"status": "INDETERMINATE"}

    m._deployment_controller = lambda: UnsettledDeployment()
    outcome, facts = m.deploy()
    assert outcome == "indeterminate" and facts["execution_terminal"] is False


def test_closed_partial_verification_cannot_close_repair(mechanics):
    m, _ = mechanics
    controller = m._deployment_controller()
    original = controller.verify

    def incomplete(action_id, **kwargs):
        result = original(action_id, **kwargs)
        result["verification"].update(execution_terminal=True, verification_complete=False)
        return result

    controller.verify = incomplete
    m._deployment_controller = lambda: controller
    outcome, facts = m.verify()
    assert outcome == "failure" and facts["execution_terminal"] is True
    assert facts["verification"]["verification_complete"] is False


def test_verify_cross_project_action_refuses_before_target_probe(mechanics):
    m, calls = mechanics
    m.context.store.rows[-2]["job_id"] = "another-job"
    with pytest.raises(ControllerRefusal, match="exact terminal deployment"):
        m.verify()
    assert calls == []


@pytest.mark.parametrize(
    "kind,binding",
    [
        ("agent", "reproduction_receipt"),
        ("qualify", "agent_receipt"),
        ("build", "qualification_receipt"),
        ("deploy", "build_receipt"),
        ("deploy", "qualification_receipt"),
        ("verify", "deployment_receipt"),
        ("verify", "rollback_receipt"),
    ],
)
def test_handler_consumes_only_exact_declared_predecessor_receipt(mechanics, kind, binding):
    m, calls = mechanics
    if binding == "rollback_receipt":
        m.context.store.rows.append(
            row(
                "rollback",
                "rollback-parent",
                facts={
                    "image": H,
                    "rollback_image": OTHER,
                    "source_revision": SOURCE,
                    "target_id": "unit-target",
                },
            )
        )
        m.context.descriptor["bindings"]["deployment_action_id"] = "rollback-parent"
    m.context.descriptor["bindings"][binding] = OTHER
    m._test = lambda *args: pytest.fail("Wrong predecessor receipt must not invoke a test")
    with pytest.raises(ControllerRefusal, match="binding|receipt"):
        getattr(m, kind)()
    assert calls == []


def test_agent_runner_adapter_matches_actual_coding_agent_keyword_contract(
    mechanics, tmp_path, monkeypatch
):
    m, calls = mechanics
    m.candidate.mkdir()
    m.root, m.action_root = tmp_path / "job", tmp_path / "job" / "action"
    m.root.mkdir()
    m.profile["provider"] = {
        k: str(tmp_path / k) for k in ("providerctl", "providerctl_config", "model_config")
    }
    m.context.dispatch = SimpleNamespace(attempt=H, marker=H)
    m.context.store.snapshot = lambda job: {"original_report_id": "synthetic-report"}
    m.context.store.original_incident = lambda report: json.dumps(
        {"schema": "synthetic-unit-envelope"}
    ).encode()
    reproduced = m.context.store.rows[0]["result"]["facts"]
    reproduced.update(source_sha256=H[7:], receipt_sha256=H[7:])

    # Preserve the installed method's actual named signature. The synthetic
    # agent invokes the exact keyword API used in CodingAgent._run_tests.
    def runner(source, witness, suite_id):
        calls.append(("test", source, witness, suite_id))
        return {"status": "failed", "passed": False}

    m._test = runner
    monkeypatch.setattr(handlers, "AgProviderGateway", lambda *args: object())

    class SubstituteCodingAgent:
        def __init__(self, *args, test_runner, **kwargs):
            self.test_runner = test_runner

        def run(self, attempt, marker):
            result = self.test_runner(
                candidate_root=m.candidate, witness_path=None, suite_id="witness"
            )
            assert result["status"] == "failed"
            return {
                "provider_executions_closed": True,
                "outcome": "HUMAN_REVIEW_REQUIRED",
                "classification": "HUMAN_REVIEW_REQUIRED",
            }

    monkeypatch.setattr(handlers, "CodingAgent", SubstituteCodingAgent)
    outcome, facts = m.agent()
    assert outcome == "failure" and facts["human_review_required"] is True
    assert calls == [("test", m.candidate, None, "witness")]


def test_fresh_handler_creates_state_before_actual_coding_agent_constructor(
    mechanics, tmp_path, monkeypatch
):
    m, _ = mechanics
    m.candidate.mkdir()
    m.reference.mkdir()
    m.root, m.action_root = tmp_path / "job", tmp_path / "job" / "action"
    m.root.mkdir()
    m.profile["provider"] = {
        k: str(tmp_path / k) for k in ("providerctl", "providerctl_config", "model_config")
    }
    m.context.dispatch = SimpleNamespace(attempt=H, marker=H)
    m.context.store.snapshot = lambda job: {"original_report_id": "synthetic-report"}
    m.context.store.original_incident = lambda report: json.dumps(
        {"schema": "synthetic-unit-envelope"}
    ).encode()
    m.context.store.rows[0]["result"]["facts"].update(source_sha256=H[7:], receipt_sha256=H[7:])
    m.policy.data.update(budgets={}, source_inventory=[])
    m.policy.safe_projection = lambda envelope: {}
    monkeypatch.setattr(handlers, "AgProviderGateway", lambda *args: object())
    # Real constructor and inode validation; only run is substituted, before
    # any model/provider action. The missing fresh state path is the witness.
    monkeypatch.setattr(
        handlers.CodingAgent,
        "run",
        lambda *args: {
            "provider_executions_closed": True,
            "outcome": "HUMAN_REVIEW_REQUIRED",
            "classification": "HUMAN_REVIEW_REQUIRED",
        },
    )
    outcome, facts = m.agent()
    assert outcome == "failure" and facts["human_review_required"] is True
    assert (m.root / "coding-agent").is_dir()
    assert (m.root / "coding-agent").stat().st_mode & 0o777 == 0o700
