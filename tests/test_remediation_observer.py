"""Pure composer cases; closure/native producers are trusted unit substitutions.

Actual source bytes and private lower intent JSON are read locally. These tests
do not prove process closure, provider closure, Docker artifacts or C1 authority.
Those facts are supplied by separately qualified installed helpers.
"""

import copy
import json
from types import MethodType, SimpleNamespace
from pathlib import Path

import pytest

from gov_webui.remediation_agent import CodingAgent
from gov_webui.remediation_controllers import canonical, sha
from gov_webui.remediation_observer import inspect_pipeline
from gov_webui.remediation_controller_handlers import PipelineMechanics


H = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
SOURCE = "c" * 40
OLD_SOURCE = "d" * 40
ROLES = ("reproduce", "agent", "qualify", "build", "deploy", "verify", "rollback")


def private_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))
    path.chmod(0o600)


@pytest.fixture
def mechanics(tmp_path):
    root = tmp_path / "job"
    root.mkdir()
    baseline, candidate, reference = (root / p for p in ("baseline", "candidate", "reference"))
    for p in (baseline, candidate, reference):
        p.mkdir()
        (p / "parser.py").write_bytes(b"public fixture source")
    witness = candidate / "witness.json"
    witness.write_bytes(b"public fixture vector")
    witness_digest = "sha256:" + sha(witness.read_bytes())
    coded = {
        "execution_terminal": True,
        "provider_executions_closed": True,
        "baseline_witness_failed": True,
        "new_regression_witness": True,
        "candidate_inventory_digest": H,
        "witness_digest": witness_digest,
        "witness_path": "witness.json",
    }
    qualified = {**coded, "frozen_suites_passed": True, "qualification_receipt_digest": H}
    built = {**qualified, "source_revision": SOURCE, "image": H}
    rows = {
        kind: {
            "job_id": "job-1",
            "action_id": kind + "-1",
            "kind": kind,
            "state": "TERMINAL",
            "result": {"outcome": "succeeded", "receipt_digest": H, "facts": facts},
        }
        for kind, facts in [
            ("reproduce", {"baseline_reproduced": True}),
            ("agent", coded),
            ("qualify", qualified),
            ("build", built),
            ("deploy", built),
        ]
    }
    rows["verify"] = {
        "job_id": "job-1",
        "action_id": "verify-1",
        "kind": "verify",
        "state": "TERMINAL",
        "result": {
            "outcome": "failed",
            "receipt_digest": H,
            "facts": {**built, "deployment_action_id": "deploy-1"},
        },
    }
    state = {
        "closed": True,
        "provider_closed": True,
        "tests_closed": True,
        "coding_receipts_valid": True,
        "test_status": {},
        "candidate_digest": H,
        "build_outcome": "success",
    }
    calls = []
    bindings = {
        key: H
        for key in (
            "reproduction_receipt",
            "agent_receipt",
            "qualification_receipt",
            "build_receipt",
            "deployment_receipt",
            "rollback_receipt",
            "failed_verification_receipt",
        )
    }
    bindings["deployment_action_id"] = "deploy-1"
    context = SimpleNamespace(
        plan=SimpleNamespace(job_id="job-1", action_id="e" * 64, action_kind="reproduce"),
        dispatch=SimpleNamespace(attempt=H, marker=OTHER),
        descriptor={"bindings": bindings},
        store=SimpleNamespace(
            action=lambda aid: copy.deepcopy(
                next(x for x in rows.values() if x["action_id"] == aid)
            ),
            actions=lambda job: copy.deepcopy(list(rows.values())),
        ),
    )
    manifest = {
        "inventory_digest": H,
        "witnesses": [{"path": "witness.json", "sha256": witness_digest, "mode": "0644"}],
    }
    policy = SimpleNamespace(
        digest=H,
        data={"repair": {"file": "parser.py"}, "target": {"predecessor_image": OTHER}},
        verify_candidate=lambda *args: {**manifest, "inventory_digest": state["candidate_digest"]},
    )
    identity = CodingAgent._action_identity(H, H, OTHER)
    agent_result = {
        "action_identity": identity,
        "policy_digest": H,
        "outcome": "CANDIDATE_PROPOSED",
        "provider_executions_closed": True,
        "candidate": manifest,
        "witnesses": [
            {
                "witness_sha256": witness_digest[7:],
                "baseline_receipt_sha256": "1" * 64,
                "candidate_receipt_sha256": "2" * 64,
            }
        ],
    }
    agent_observation = {"action_identity": identity, "policy_digest": H, "result": agent_result}

    def test(source, vector, suite, *, inspect_only):
        assert inspect_only is True
        calls.append(("test-inspection", source, vector, suite))
        status = state["test_status"].get(
            (source.name, suite), "failed" if source == baseline else "passed"
        )
        return {
            "status": status,
            "passed": status == "passed",
            "source_sha256": sha((source / "parser.py").read_bytes()),
            "receipt_sha256": ("1" if source == baseline else "2") * 64,
        }

    def chain(kind, binding_key=None):
        row = rows[kind]
        assert row["state"] == "TERMINAL" and row["result"]["outcome"] == "succeeded"
        if binding_key and bindings.get(binding_key) != row["result"]["receipt_digest"]:
            raise ValueError("exact predecessor binding differs")
        return copy.deepcopy(row["result"]["facts"])

    def coding(*, inspect_only):
        assert inspect_only is True

        def inspect(attempt, marker):
            assert (attempt, marker) == (H, OTHER)
            calls.append(("coding-inspection", attempt, marker))
            return copy.deepcopy(agent_observation)

        return SimpleNamespace(
            inspect=inspect, run=lambda *a: pytest.fail("Inspection cannot run agent")
        )

    target_data = {
        "kind": "isolated-docker",
        "id": "target-1",
        "predecessor": {"source_revision": OLD_SOURCE},
    }
    target_current = {"image": H, "source_revision": SOURCE, "ready": True}
    verification = {
        "image": H,
        "source_revision": SOURCE,
        "target_id": "target-1",
        "execution_terminal": True,
        "verification_complete": True,
        **{
            k: True
            for k in (
                "identity_matches",
                "ready",
                "unrelated_project_passed",
                "history_preserved",
                "input_preserved",
                "reproducer_passed",
            )
        },
    }

    def inspect_verification(image, source):
        calls.append(("verification-inspection", image, source))
        return copy.deepcopy(verification)

    target = SimpleNamespace(
        data=target_data,
        inspect=lambda: copy.deepcopy(target_current),
        inspect_verification=inspect_verification,
    )
    for role in ROLES:
        setattr(target, role, lambda *a, **kw: pytest.fail("No target effect from inspection"))

    def inspect_build():
        calls.append(("build-inspection",))
        return state["build_outcome"], copy.deepcopy(built)

    m = SimpleNamespace(
        context=context,
        root=root,
        action_root=root / "mechanics" / ("e" * 64),
        baseline=baseline,
        candidate=candidate,
        reference=reference,
        policy=policy,
        local_execution_closed=lambda: state["closed"],
        closure_facts=lambda: {
            "provider_executions_closed": state["provider_closed"],
            "test_executions_closed": state["tests_closed"],
            "local_execution_closed": state["closed"],
        },
        _test=test,
        _chain=chain,
        _coding_agent=coding,
        _inspect_build=inspect_build,
        inspect_coding_witness_receipts=lambda held, candidate, digest: state[
            "coding_receipts_valid"
        ],
        _witness_identity=lambda: (witness, witness_digest),
        _target=lambda: target,
    )
    for role in ROLES:
        setattr(m, role, lambda *a, **kw: pytest.fail("Observer cannot advance roles"))
    return SimpleNamespace(
        m=m,
        rows=rows,
        state=state,
        calls=calls,
        target_current=target_current,
        verification=verification,
        agent_observation=agent_observation,
        witness=witness,
    )


def prepare(e, role):
    m = e.m
    m.context.plan.action_kind = role
    if role == "build":
        private_json(m.action_root / "build-intent.json", {"fixture": "existing build"})
    if role == "deploy":
        private_json(
            m.root / "deployment-mechanics" / m.context.plan.action_id / "intent.json",
            {
                "schema": "marginalia.remediation-deployment-intent/v1",
                "action_id": m.context.plan.action_id,
                "candidate_image": H,
                "source_revision": SOURCE,
                "predecessor_image": OTHER,
                "qualification_sha256": sha(canonical({"passed": True})),
                "rollback_sha256": sha(canonical({"verified": True})),
            },
        )
    if role == "rollback":
        private_json(
            m.root / "deployment-mechanics" / m.context.plan.action_id / "intent.json",
            {"image": OTHER, "failed_image": H},
        )
        e.target_current.update(image=OTHER, source_revision=OLD_SOURCE)


def test_closed_external_provider_failure_preserves_classification_without_success(mechanics):
    e = mechanics
    prepare(e, "agent")
    e.agent_observation["result"]["outcome"] = "PROVIDER_EXTERNAL"
    before = files(e.m.root)
    outcome, facts = inspect_pipeline(e.m)
    assert outcome == "failure"
    assert facts["classification"] == "EXTERNAL_PROVIDER_FAILURE"
    assert facts["execution_terminal"] is True
    assert facts["provider_executions_closed"] is True
    assert not any(call[0] == "test-inspection" for call in e.calls)
    assert files(e.m.root) == before


def files(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("role", ROLES)
def test_closed_original_role_observes_exact_existing_inputs_without_effect(mechanics, role):
    e = mechanics
    prepare(e, role)
    before = files(e.m.root)
    outcome, facts = inspect_pipeline(e.m)
    assert outcome == "success" and facts["execution_terminal"] is True
    assert files(e.m.root) == before
    if role == "rollback":
        assert facts["rollback_verified"] is True and facts["rollback_image"] == OTHER


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("closure", [False, None, 1])
def test_active_missing_or_wrong_type_local_closure_prevents_lower_inspection(
    mechanics, role, closure
):
    e = mechanics
    prepare(e, role)
    e.state["closed"] = closure
    before = files(e.m.root)
    outcome, facts = inspect_pipeline(e.m)
    assert outcome == "indeterminate" and facts["execution_terminal"] is False
    assert e.calls == [] and files(e.m.root) == before


@pytest.mark.parametrize("role", ["reproduce", "agent", "qualify"])
def test_original_test_pending_never_starts_replacement(mechanics, role):
    e = mechanics
    prepare(e, role)
    key = (
        ("candidate", "qualification")
        if role == "qualify"
        else ("baseline", "witness" if role == "agent" else "reproducer")
    )
    e.state["test_status"][key] = "indeterminate"
    outcome, facts = inspect_pipeline(e.m)
    assert outcome == "indeterminate" and facts["execution_terminal"] is False
    e.state["test_status"].pop(key)
    assert inspect_pipeline(e.m)[0] == "success"


@pytest.mark.parametrize("key", ["action_identity", "policy_digest"])
def test_coding_inspection_identity_substitution_is_refused(mechanics, key):
    e = mechanics
    prepare(e, "agent")
    e.agent_observation[key] = OTHER
    assert inspect_pipeline(e.m)[0] == "indeterminate"


@pytest.mark.parametrize("key", ["action_identity", "policy_digest", "candidate", "witnesses"])
def test_held_coding_manifest_substitution_does_not_acquire_terminal_receipt(mechanics, key):
    e = mechanics
    prepare(e, "agent")
    e.agent_observation["result"][key] = OTHER
    outcome, facts = inspect_pipeline(e.m)
    assert outcome == "indeterminate" and facts["execution_terminal"] is False


@pytest.mark.parametrize("flag", ["provider_executions_closed", "test_executions_closed"])
@pytest.mark.parametrize("value", [False, None, 1])
def test_unsealed_coding_requires_all_producer_closure_proofs(mechanics, flag, value):
    e = mechanics
    prepare(e, "agent")
    del e.agent_observation["result"]
    e.state["provider_closed" if flag == "provider_executions_closed" else "tests_closed"] = value
    assert inspect_pipeline(e.m)[0] == "indeterminate"


def test_closed_unsealed_coding_is_failure_without_new_agent_or_tests(mechanics):
    e = mechanics
    prepare(e, "agent")
    del e.agent_observation["result"]
    before = files(e.m.root)
    outcome, facts = inspect_pipeline(e.m)
    assert outcome == "failure" and facts["provider_executions_closed"] is True
    assert facts["execution_terminal"] is True and files(e.m.root) == before
    assert [c[0] for c in e.calls] == ["coding-inspection"]


@pytest.mark.parametrize("flag", ["provider_closed", "tests_closed"])
def test_held_candidate_cannot_hide_an_original_pending_producer(mechanics, flag):
    e = mechanics
    prepare(e, "agent")
    e.state[flag] = False
    outcome, facts = inspect_pipeline(e.m)
    assert outcome == "indeterminate" and facts["execution_terminal"] is False
    assert [c[0] for c in e.calls] == ["coding-inspection"]


def test_original_agent_recovery_does_not_require_its_own_successful_stage_receipt(mechanics):
    e = mechanics
    prepare(e, "agent")
    e.rows["agent"]["state"] = "UNCERTAIN"
    e.rows["agent"]["result"]["outcome"] = "uncertain"
    # Use the actual installed chain/witness methods. Only native closure and
    # existing lower tests are substituted. The original agent has not yet
    # acquired its terminal receipt: requiring that receipt is circular.
    e.m._chain = MethodType(PipelineMechanics._chain, e.m)
    e.m._witness_identity = MethodType(PipelineMechanics._witness_identity, e.m)
    outcome, facts = inspect_pipeline(e.m)
    assert outcome == "success" and facts["execution_terminal"] is True
    assert facts["witness_path"] == "witness.json"


@pytest.mark.parametrize("role", ["qualify", "build"])
def test_later_stage_witness_uses_actual_successful_agent_chain(mechanics, role):
    e = mechanics
    prepare(e, role)
    e.m._chain = MethodType(PipelineMechanics._chain, e.m)
    e.m._witness_identity = MethodType(PipelineMechanics._witness_identity, e.m)
    assert inspect_pipeline(e.m)[0] == "success"
    e.rows["agent"]["result"]["facts"]["witness_path"] = "different.json"
    assert inspect_pipeline(e.m)[0] == "indeterminate"


def test_distinct_original_and_independent_baseline_receipts_remain_separately_bound(mechanics):
    e = mechanics
    prepare(e, "agent")
    # Coding tests freeze the candidate tree before patching; independent
    # baseline tests freeze the admitted baseline tree. Their source file can
    # match while their whole-tree snapshots and receipt identities differ.
    e.agent_observation["result"]["witnesses"][0]["baseline_receipt_sha256"] = "3" * 64
    assert inspect_pipeline(e.m)[0] == "success"
    e.state["coding_receipts_valid"] = False
    assert inspect_pipeline(e.m)[0] == "indeterminate"


@pytest.mark.parametrize(
    "field",
    [
        None,
        "schema",
        "coding_result_digest",
        "candidate_inventory_digest",
        "witness_digest",
        "witness_path",
        "baseline_receipt_sha256",
        "candidate_receipt_sha256",
    ],
)
def test_existing_independent_agent_test_record_is_exact_optional_evidence(mechanics, field):
    e = mechanics
    prepare(e, "agent")
    record = {
        "schema": "marginalia.remediation-independent-agent-tests/v1",
        "coding_result_digest": "sha256:" + sha(canonical(e.agent_observation["result"])),
        "candidate_inventory_digest": H,
        "witness_digest": "sha256:" + sha(e.witness.read_bytes()),
        "witness_path": "witness.json",
        "baseline_receipt_sha256": "1" * 64,
        "candidate_receipt_sha256": "2" * 64,
    }
    if field is not None:
        record[field] = "substituted"
    private_json(e.m.action_root / "agent-independent-tests.json", record)
    before = files(e.m.root)
    assert inspect_pipeline(e.m)[0] == ("success" if field is None else "indeterminate")
    assert files(e.m.root) == before


@pytest.mark.parametrize("substitution", ["missing-local", "false-local", "extra-field"])
def test_coding_closure_facts_require_closed_exact_shape(mechanics, substitution):
    e = mechanics
    prepare(e, "agent")
    closure = e.m.closure_facts()
    if substitution == "missing-local":
        del closure["local_execution_closed"]
    elif substitution == "false-local":
        closure["local_execution_closed"] = False
    else:
        closure["unknown-field"] = True
    e.m.closure_facts = lambda: closure
    assert inspect_pipeline(e.m)[0] == "indeterminate"


@pytest.mark.parametrize("role", ["qualify", "build"])
def test_changed_candidate_never_accepts_old_qualification_or_artifact(mechanics, role):
    e = mechanics
    prepare(e, role)
    e.state["candidate_digest"] = OTHER
    assert inspect_pipeline(e.m)[0] == "indeterminate" and e.calls == []


@pytest.mark.parametrize(
    "role,binding",
    [
        ("agent", "reproduction_receipt"),
        ("qualify", "agent_receipt"),
        ("build", "qualification_receipt"),
        ("deploy", "build_receipt"),
        ("verify", "deployment_receipt"),
        ("rollback", "failed_verification_receipt"),
    ],
)
def test_changed_exact_predecessor_binding_refuses_terminal_inspection(mechanics, role, binding):
    e = mechanics
    prepare(e, role)
    e.m.context.descriptor["bindings"][binding] = OTHER
    assert inspect_pipeline(e.m)[0] == "indeterminate"


@pytest.mark.parametrize("role", ["deploy", "rollback"])
def test_deployment_identity_not_yet_observed_stays_uncertain(mechanics, role):
    e = mechanics
    prepare(e, role)
    expected = e.target_current["image"]
    e.target_current["image"] = "unknown"
    assert inspect_pipeline(e.m)[0] == "indeterminate"
    e.target_current["image"] = expected
    assert inspect_pipeline(e.m)[0] == "success"


def pre_effect_case(e):
    prepare(e, "deploy")
    e.m.policy.data["target"]["id"] = "target-1"
    e.m.policy.data["repository"] = {"baseline_revision": OLD_SOURCE}
    e.target_current.update(image=OTHER, source_revision=OLD_SOURCE)
    private_json(
        e.m.action_root / "executor-process.json",
        {"boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip()},
    )
    proof = {
        "schema": "marginalia.remediation-pre-effect-refusal/v1",
        "target_id": "target-1",
        "image": OTHER,
        "source_revision": OLD_SOURCE,
        "ready": True,
        "requested_image": H,
        "requested_source_revision": SOURCE,
        "no_target_mutation": True,
    }

    def observe(image, source):
        assert (image, source) == (H, SOURCE)
        e.calls.append(("pre-effect-inspection", image, source))
        return copy.deepcopy(proof)

    e.m._target().inspect_pre_effect_refusal = observe
    return proof


def test_closed_pre_effect_refusal_is_terminal_failure_without_replay(mechanics):
    e = mechanics
    proof = pre_effect_case(e)
    before = files(e.m.root)
    outcome, facts = inspect_pipeline(e.m)
    assert outcome == "failure" and facts["execution_terminal"] is True
    assert facts["pre_effect_refusal_verified"] is True
    assert facts["proof"] == proof
    assert facts["proof_digest"] == "sha256:" + sha(canonical(proof))
    assert facts["image"] == H and facts["source_revision"] == SOURCE
    assert facts["candidate_inventory_digest"] == H
    assert files(e.m.root) == before
    assert e.calls == [("pre-effect-inspection", H, SOURCE)]


@pytest.mark.parametrize(
    "condition",
    ["active", "boot-changed", "owner-missing", "target", "predecessor", "source", "inner-intent"],
)
def test_pre_effect_unproved_original_never_becomes_terminal(mechanics, condition):
    from gov_webui.remediation_controllers import ControllerRefusal

    e = mechanics
    proof = pre_effect_case(e)
    if condition == "active":
        e.state["closed"] = False
    elif condition == "boot-changed":
        private_json(e.m.action_root / "executor-process.json", {"boot_id": "old-boot"})
    elif condition == "owner-missing":
        (e.m.action_root / "executor-process.json").unlink()
    elif condition == "target":
        proof["target_id"] = "other-target"
    elif condition == "predecessor":
        proof["image"] = H
    elif condition == "source":
        proof["source_revision"] = SOURCE
    else:

        def refuse(*args):
            raise ControllerRefusal("inner intent exists")

        e.m._target().inspect_pre_effect_refusal = refuse
    before = files(e.m.root)
    outcome, facts = inspect_pipeline(e.m)
    assert outcome == "indeterminate" and facts["execution_terminal"] is False
    assert files(e.m.root) == before
    if condition in {"active", "boot-changed", "owner-missing"}:
        assert e.calls == []


@pytest.mark.parametrize(
    "key", ["schema", "action_id", "qualification_sha256", "rollback_sha256", "unknown-field"]
)
def test_deployment_lower_intent_substitution_remains_indeterminate(mechanics, key):
    e = mechanics
    prepare(e, "deploy")
    intent = e.m.root / "deployment-mechanics" / e.m.context.plan.action_id / "intent.json"
    value = json.loads(intent.read_bytes())
    value[key] = "substituted"
    private_json(intent, value)
    assert inspect_pipeline(e.m)[0] == "indeterminate"


def test_verify_old_pending_probe_can_close_through_get_only_inspection(mechanics):
    e = mechanics
    prepare(e, "verify")
    e.verification["execution_terminal"] = False
    assert inspect_pipeline(e.m)[0] == "indeterminate"
    e.verification["execution_terminal"] = True
    assert inspect_pipeline(e.m)[0] == "success"
    assert all(c[0] == "verification-inspection" for c in e.calls)


def test_closed_incomplete_verification_is_failure_requiring_new_authority(mechanics):
    e = mechanics
    prepare(e, "verify")
    e.verification["verification_complete"] = False
    outcome, facts = inspect_pipeline(e.m)
    assert outcome == "failure" and facts["execution_terminal"] is True
    assert len(e.calls) == 1


def test_separate_rollback_verification_checks_exact_predecessor_without_claiming_repair(mechanics):
    e = mechanics
    prepare(e, "verify")
    e.rows["rollback"] = {
        "job_id": "job-1",
        "action_id": "rollback-1",
        "kind": "rollback",
        "state": "TERMINAL",
        "result": {
            "outcome": "succeeded",
            "receipt_digest": H,
            "facts": {
                **e.rows["build"]["result"]["facts"],
                "rollback_image": OTHER,
                "rollback_verified": True,
            },
        },
    }
    e.m.context.descriptor["bindings"]["deployment_action_id"] = "rollback-1"
    e.verification.update(image=OTHER, source_revision=OLD_SOURCE, reproducer_passed=False)
    outcome, facts = inspect_pipeline(e.m)
    assert outcome == "success" and facts["deployment_action_id"] == "rollback-1"
    assert facts["source_revision"] == OLD_SOURCE and facts["image"] == OTHER
    assert facts["verification"]["reproducer_passed"] is False


def test_failed_existing_frozen_suite_remains_failure(mechanics):
    e = mechanics
    prepare(e, "qualify")
    e.state["test_status"][("candidate", "qualification")] = "failed"
    outcome, facts = inspect_pipeline(e.m)
    assert outcome == "failure" and facts["frozen_suites_passed"] is False


@pytest.mark.parametrize("role", ["build", "deploy", "rollback"])
def test_missing_original_effect_intent_does_not_start_one(mechanics, role):
    mechanics.m.context.plan.action_kind = role
    assert inspect_pipeline(mechanics.m)[0] == "indeterminate"
    assert mechanics.calls == []


def test_closed_owner_stop_prefix_no_up_seals_failed_mechanics_only(mechanics, tmp_path):
    # Original child actually dies after a durable stop-prefix fixture checkpoint.
    # Docker retirement facts are supplied here; physical namespace proof is a
    # distinct later qualification gate, not inferred from this process fixture.
    import subprocess, sys
    from pathlib import Path
    from gov_webui.remediation_process import capture_execution, execution_closed
    from gov_webui.remediation_boundaries import PLAN_SCHEMA

    e = mechanics
    prepare(e, "deploy")
    plan = "sha256:" + "a" * 64
    dispatch = {
        "attempt": "sha256:" + "b" * 64,
        "marker": "sha256:" + "c" * 64,
        "work_schema": PLAN_SCHEMA,
        "work": plan,
        "subject": "sha256:" + "d" * 64,
        "scope": "sha256:" + "e" * 64,
    }
    output = tmp_path / "actual-original-owner.json"
    script = "import json,sys;from pathlib import Path;from gov_webui.remediation_process import capture_execution;Path(sys.argv[3]).write_text(json.dumps(capture_execution(sys.argv[1],json.loads(sys.argv[2]))));raise SystemExit(17)"
    child = subprocess.Popen(
        [sys.executable, "-c", script, plan, json.dumps(dispatch), str(output)],
        start_new_session=True,
        env={
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(Path(capture_execution.__code__.co_filename).parents[1]),
        },
    )
    try:
        assert child.wait(timeout=5) == 17
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
    record = json.loads(output.read_text())
    assert execution_closed(record, plan, dispatch) is True
    e.m.local_execution_closed = lambda: execution_closed(record, plan, dispatch)
    e.target_current.update(image=OTHER, source_revision=OLD_SOURCE, ready=False)
    target = e.m._target()
    target.digest = OTHER
    target.data["kind"] = "household-compose"
    proof = {
        "schema": "marginalia.household-closed-stop-prefix/v1",
        "action_id": e.m.context.plan.action_id,
        "image": H,
        "source_revision": SOURCE,
        "target_id": "target-1",
        "target_profile_digest": OTHER,
        "replacement_proof_digest": H,
        "up_intent_absent": True,
        "all_original_services_retired": True,
        "native_execution_terminal": True,
        "execution_terminal": True,
    }
    target.inspect_closed_transition = lambda image, source, action_id, expected_digest=None: (
        copy.deepcopy(proof)
    )
    before = files(e.m.root)
    outcome, facts = inspect_pipeline(e.m)
    assert outcome == "failure"
    assert facts["execution_terminal"] is True
    assert facts["deployment_completed"] is False
    assert facts["closed_stop_prefix"]["action_id"] == e.m.context.plan.action_id
    assert files(e.m.root) == before
    assert not any(
        c[0]
        not in {
            "test-inspection",
            "coding-inspection",
            "verification-inspection",
            "build-inspection",
        }
        for c in e.calls
    )


def prefix_fixture(e):
    prepare(e, "deploy")
    e.target_current.update(image=OTHER, source_revision=OLD_SOURCE, ready=False)
    target = e.m._target()
    target.digest = OTHER
    target.data["kind"] = "household-compose"
    prefix = {
        "schema": "marginalia.household-closed-stop-prefix/v1",
        "action_id": e.m.context.plan.action_id,
        "image": H,
        "source_revision": SOURCE,
        "target_id": "target-1",
        "target_profile_digest": OTHER,
        "replacement_proof_digest": H,
        "up_intent_absent": True,
        "all_original_services_retired": True,
        "native_execution_terminal": True,
        "execution_terminal": True,
    }
    target.inspect_closed_transition = lambda *args, **kwargs: copy.deepcopy(prefix)
    return target, prefix


@pytest.mark.parametrize(
    "key,value",
    [
        ("schema", "unknown"),
        ("action_id", "f" * 64),
        ("image", OTHER),
        ("source_revision", OLD_SOURCE),
        ("target_id", "alternate"),
        ("target_profile_digest", H),
        ("up_intent_absent", False),
        ("all_original_services_retired", False),
        ("native_execution_terminal", False),
        ("execution_terminal", False),
        ("replacement_proof_digest", "unbound"),
    ],
)
def test_failed_stop_prefix_never_inferred_from_substituted_facts(mechanics, key, value):
    e = mechanics
    target, prefix = prefix_fixture(e)
    prefix[key] = value
    outcome, facts = inspect_pipeline(e.m)
    assert outcome == "indeterminate" and facts["execution_terminal"] is False


def test_original_active_executor_never_inspects_prefix(mechanics):
    e = mechanics
    target, prefix = prefix_fixture(e)
    e.state["closed"] = False
    target.inspect_closed_transition = lambda *args: pytest.fail(
        "No prefix read before original executor closes"
    )
    outcome, facts = inspect_pipeline(e.m)
    assert outcome == "indeterminate"


def test_exact_failed_prefix_separate_verifier_then_rollback_inspection(mechanics):
    e = mechanics
    target, prefix = prefix_fixture(e)
    _, facts = inspect_pipeline(e.m)
    action = e.rows["deploy"]
    action.update(action_id=e.m.context.plan.action_id)
    action["result"].update(outcome="failed", facts=facts)
    e.m.context.descriptor["bindings"]["deployment_action_id"] = action["action_id"]
    e.m.context.plan.action_id = "f" * 64
    e.m.context.plan.action_kind = "verify"
    outcome, verified = inspect_pipeline(e.m)
    assert outcome == "failure"
    assert verified["execution_terminal"] is True
    assert all(
        verified["verification"][k] is False
        for k in (
            "identity_matches",
            "ready",
            "reproducer_passed",
            "unrelated_project_passed",
            "history_preserved",
            "input_preserved",
        )
    )
    # Actual fixed verify method recognizes the same exact closed-prefix law.
    direct_outcome, direct = PipelineMechanics.verify(e.m)
    assert direct_outcome == "failure" and direct["verification"] == verified["verification"]
    e.rows["verify"]["result"]["facts"] = verified
    e.rows["verify"]["result"]["facts"]["deployment_action_id"] = action["action_id"]
    e.m.context.plan.action_id = "1" * 64
    prepare(e, "rollback")
    e.target_current["ready"] = True

    def retained_replacement(image, source, action_id):
        assert (image, source, action_id) == (OTHER, OLD_SOURCE, "1" * 64)
        return {"execution_terminal": True, "deployment_completed": True}

    target.inspect_household_replacement = retained_replacement
    outcome, rolled = inspect_pipeline(e.m)
    assert outcome == "success" and rolled["rollback_image"] == OTHER
    action["result"]["facts"]["closed_stop_prefix_digest"] = OTHER
    outcome, rolled = inspect_pipeline(e.m)
    assert outcome == "indeterminate"
