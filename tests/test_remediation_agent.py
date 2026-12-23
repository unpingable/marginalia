"""Local typed-fixture qualification; no model/network/candidate execution."""

import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from gov_webui.remediation_agent import AgentRefusal, CodingAgent, parse_action
import gov_webui.remediation_agent as agent_module
from gov_webui.remediation_policy import RemediationPolicy, canonical, content_digest, function_span
from gov_webui.remediation_witness import canonical_reproducer


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


class FixtureGateway:
    """Explicit unit fixture, never real-agent evidence."""

    def __init__(self, actions):
        self.actions = list(actions)
        self.catalog = SimpleNamespace(
            resolve=lambda alias: SimpleNamespace(
                provider_id="openrouter",
                model_id="z-ai/glm-5.3",
                base_url="https://openrouter.ai/api/v1",
                max_output_tokens=1000,
            )
        )
        self.calls = []
        self.responses = {}
        self.uncertain = False

    def prepare(self, payload, **kwargs):
        self.calls.append(("prepare", payload, kwargs))
        dispatch = kwargs["durable_call_id"]
        self.responses[dispatch] = {
            "outcome": "authored",
            "content": canonical(self.actions.pop(0)).decode(),
            "usage": {"total_tokens": 10},
            "receipt": {"provider_dispatch": dispatch, "receipt_id": "sha256:" + "e" * 64},
            "execution_identity": "unit-fixture",
        }
        return {"dispatch": dispatch, "exact_prepared_fixture": True}

    def execute(self, transaction, **kwargs):
        self.calls.append(("execute", transaction, kwargs))
        if self.uncertain:
            raise TimeoutError("PRIVATE_PROVIDER_SENTINEL")
        return self.responses[transaction["dispatch"]]

    def fetch(self, dispatch, **kwargs):
        self.calls.append(("fetch", dispatch, kwargs))
        return self.responses[dispatch]


@pytest.fixture
def lane(tmp_path):
    baseline, reference, candidate, state = [
        tmp_path / s for s in ("baseline", "reference", "candidate", "state")
    ]
    for r in (baseline, reference, candidate, state):
        r.mkdir()
    fixed = b"PREFIX = 'fixed'\n\ndef parse(value):\n    return value\n\nSUFFIX = 'fixed'\n"
    broken = fixed.replace(b"return value", b"return None")
    for r, source in ((baseline, broken), (reference, fixed), (candidate, broken)):
        (r / "parser.py").write_bytes(source)
        (r / "parser.py").chmod(0o644)
        (r / "frozen.py").write_bytes(b"raise RuntimeError('never import')\n")
        (r / "frozen.py").chmod(0o644)
    (candidate / "tests/remediation_witness").mkdir(parents=True)
    H = "a" * 64
    data = {
        "schema": "marginalia.remediation-policy/v1",
        "policy_id": "fixed-fixture",
        "repository": {
            "path": str(baseline),
            "baseline_revision": "b" * 40,
            "baseline_image": "sha256:" + H,
        },
        "reference": {"path": str(reference), "revision": "c" * 40},
        "source_inventory": [
            {"path": p.name, "sha256": content_digest(p.read_bytes()), "mode": "0644"}
            for p in sorted(baseline.iterdir())
        ],
        "public_files": ["parser.py"],
        "repair": {
            "file": "parser.py",
            "symbol": "parse",
            "reference_source_sha256": content_digest(fixed),
            "reference_function_sha256": content_digest(function_span(fixed, "parse")[2]),
        },
        "controllers": {
            k: H for k in ("agent", "reproduce", "qualify", "build", "deploy", "verify", "rollback")
        },
        "target": {
            "id": "fixture",
            "services": ["app"],
            "predecessor_image": "sha256:" + H,
            "profile_sha256": H,
        },
        "suites": [
            {"id": s, "runner_sha256": H, "image_digest": "sha256:" + H}
            for s in ("reproducer", "witness", "qualification")
        ],
        "model_route": {
            "context_id": "remediation:fixture",
            "session_namespace": "remediation:fixture",
            "model_alias": "glm",
            "provider_id": "openrouter",
            "model_id": "z-ai/glm-5.3",
            "endpoint_base_url": "https://openrouter.ai/api/v1",
        },
        "budgets": dict(
            zip(
                (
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
                ),
                (3, 64, 16, 16000, 300, 64000, 64000, 100000, 10000, 16384, 2000000, 60),
            )
        ),
        "witness_directory": "tests/remediation_witness",
        "max_witness_files": 4,
    }
    policy = RemediationPolicy.from_bytes(canonical(data))
    calls = []

    def runner(*, candidate_root, witness_path, suite_id):
        # Fixed fixture observes bytes; NEVER evaluates/imports candidate source.
        calls.append((candidate_root, witness_path, suite_id))
        digest = sha((candidate_root / "parser.py").read_bytes())
        passed = (candidate_root / "parser.py").read_bytes() == fixed
        receipt = sha(
            canonical(
                {
                    "source": digest,
                    "suite": suite_id,
                    "witness": sha(witness_path.read_bytes()) if witness_path else None,
                }
            )
        )
        return {
            "passed": passed,
            "status": "passed" if passed else "failed",
            "receipt_sha256": receipt,
            "source_sha256": digest,
            "case_count": 1,
            "diagnostic_code": "witness_passed" if passed else "witness_failed",
        }

    reproduction = {
        "status": "failed",
        "source_sha256": sha(broken),
        "receipt_sha256": "f" * 64,
        "invariant": "ordinary_complete_response_is_authored",
    }

    def agent(gateway=None, **kwargs):
        return CodingAgent(
            policy,
            candidate,
            reference,
            state,
            gateway or FixtureGateway([]),
            test_runner=kwargs.pop("test_runner", runner),
            owner_check=kwargs.pop("owner_check", lambda: True),
            reproduction_receipt=kwargs.pop("reproduction_receipt", reproduction),
            **kwargs,
        )

    return SimpleNamespace(
        agent=agent,
        policy=policy,
        data=data,
        baseline=baseline,
        reference=reference,
        candidate=candidate,
        state=state,
        broken=broken,
        fixed=fixed,
        runner=runner,
        calls=calls,
    )


def witness_action():
    return {
        "op": "apply_patch",
        "file_id": "tests/remediation_witness/new.json",
        "before_sha256": None,
        "edits": [{"old": "", "new": canonical_reproducer().decode()}],
    }


def patch_action(lane, old="return None", new="return value"):
    return {
        "op": "apply_patch",
        "file_id": "parser.py",
        "before_sha256": sha(lane.broken),
        "edits": [{"old": old, "new": new}],
    }


def witness_test():
    return {
        "op": "run_tests",
        "suite_id": "witness",
        "witness_file_id": "tests/remediation_witness/new.json",
    }


def ready(lane):
    a = lane.agent()
    a.tool(witness_action())
    assert a.tool(witness_test())["passed"] is False
    return a


def actions(lane):
    return [
        {"op": "read_file", "file_id": "reference:parser.py", "offset": 0, "limit": 8000},
        witness_action(),
        witness_test(),
        patch_action(lane),
        witness_test(),
        {
            "op": "classify",
            "classification": "KNOWN_RESTORATION",
            "diagnosis": "complete_response_refused",
            "evidence_ids": [],
        },
        {"op": "seal_candidate", "evidence_ids": []},
    ]


def test_fixture_loop_derives_actions_tests_same_new_witness_and_seals_only_proposal(lane):
    gateway = FixtureGateway(actions(lane))
    a = lane.agent(
        gateway,
        incident_envelope={
            "testimony": {"text": "PRIVATE_HOUSEHOLD"},
            "source": {"error": "PRIVATE_PROVIDER_RAW", "messages": ["PRIVATE_STORY"]},
        },
    )
    result = a.run("attempt1", "marker1")
    assert result["outcome"] == "CANDIDATE_PROPOSED"
    assert result["provider_boundary"] == "unit_fixture"
    assert len(result["provider_turns"]) == 7
    assert len(lane.calls) == 2
    assert len({r["call_id"] for r in result["provider_turns"]}) == 7
    assert all(r["configured_route"] == lane.data["model_route"] for r in result["provider_turns"])
    assert (lane.candidate / "parser.py").read_bytes() == lane.fixed
    disclosed = canonical([c for c in gateway.calls if c[0] == "prepare"])
    for sentinel in (b"PRIVATE_HOUSEHOLD", b"PRIVATE_PROVIDER_RAW", b"PRIVATE_STORY"):
        assert sentinel not in disclosed
    before = list(gateway.calls)
    assert a.run("attempt1", "marker1") == result
    assert a.inspect("attempt1", "marker1")["result"] == result
    assert gateway.calls == before


def test_recorded_sealing_refusals_recover_with_held_receipts_and_existing_order(lane):
    # Replay the two refusals observed in real-remediation-loop/4f6a7f81:
    # witness pathname as evidence, then sealing a passing repair before classify.
    witness_digest = sha(canonical_reproducer())
    evidence = [
        sha(canonical({"source": sha(source), "suite": "witness", "witness": witness_digest}))
        for source in (lane.broken, lane.fixed)
    ]
    gateway = FixtureGateway(
        [
            *actions(lane)[:5],
            {"op": "seal_candidate", "evidence_ids": [witness_action()["file_id"]]},
            {"op": "seal_candidate", "evidence_ids": []},
            {
                "op": "classify",
                "classification": "KNOWN_RESTORATION",
                "diagnosis": "complete_response_refused",
                "evidence_ids": evidence,
            },
            {"op": "seal_candidate", "evidence_ids": evidence},
        ]
    )
    agent = lane.agent(gateway)
    original_fields = agent_module._FIELDS.copy()
    original_budgets = dict(agent.budgets)
    result = agent.run("recorded-sealing-attempt", "recorded-sealing-marker")
    path_refusal = agent._load("turn-0006.json")
    order_refusal = agent._load("turn-0007.json")
    assert json.loads(path_refusal["messages_after"][-1]["content"]) == {
        "status": "refused",
        "diagnostic_code": "AgentRefusal",
        "reason_code": "evidence_not_held",
    }
    assert json.loads(order_refusal["messages_after"][-1]["content"]) == {
        "status": "refused",
        "diagnostic_code": "AgentRefusal",
        "reason_code": "candidate_requires_known_class_and_new_regression",
    }
    assert order_refusal["classification"] is None
    assert order_refusal["witness_baseline"] and order_refusal["witness_passed"]
    assert set(order_refusal["evidence"]) == set(evidence)
    assert agent._load("turn-0008.json")["classification"] == "KNOWN_RESTORATION"
    assert result["outcome"] == "CANDIDATE_PROPOSED"
    assert result["provider_boundary"] == "unit_fixture"
    assert len(result["provider_turns"]) == 9 and len(lane.calls) == 2
    assert result["reported_tokens"] == 90
    assert agent.budgets == original_budgets and agent_module._FIELDS == original_fields
    before = list(gateway.calls)
    assert agent.run("recorded-sealing-attempt", "recorded-sealing-marker") == result
    assert gateway.calls == before


def test_recorded_source_patch_before_new_witness_reports_prerequisite_and_recovers(lane):
    # Real loop 8c75e502 attempted the correct source restoration before creating
    # a new baseline-failing witness; generic feedback led to repeated attempts.
    witness_digest = sha(canonical_reproducer())
    evidence = [
        sha(canonical({"source": sha(source), "suite": "witness", "witness": witness_digest}))
        for source in (lane.broken, lane.fixed)
    ]
    gateway = FixtureGateway(
        [
            patch_action(lane),
            *actions(lane)[1:5],
            {
                "op": "classify",
                "classification": "KNOWN_RESTORATION",
                "diagnosis": "complete_response_refused",
                "evidence_ids": evidence,
            },
            {"op": "seal_candidate", "evidence_ids": evidence},
        ]
    )
    agent = lane.agent(gateway)
    original_budgets = dict(agent.budgets)
    result = agent.run("recorded-witness-order-attempt", "recorded-witness-order-marker")
    refused = agent._load("turn-0001.json")
    assert json.loads(refused["messages_after"][-1]["content"]) == {
        "status": "refused",
        "diagnostic_code": "AgentRefusal",
        "reason_code": "independent_reproduction_and_new_negative_witness_required",
    }
    assert refused["current_source_hashes"]["parser.py"] == sha(lane.broken)
    assert refused["evidence"] == refused["witness_baseline"] == refused["witness_passed"] == {}
    assert (
        json.loads(agent._load("turn-0003.json")["messages_after"][-1]["content"])["passed"]
        is False
    )
    assert (
        json.loads(agent._load("turn-0005.json")["messages_after"][-1]["content"])["passed"] is True
    )
    assert result["outcome"] == "CANDIDATE_PROPOSED"
    assert result["provider_boundary"] == "unit_fixture"
    assert len(result["provider_turns"]) == 7 and len(lane.calls) == 2
    assert result["reported_tokens"] == 70
    assert agent.budgets == original_budgets
    assert (lane.candidate / "parser.py").read_bytes() == lane.fixed
    before = list(gateway.calls)
    assert agent.run("recorded-witness-order-attempt", "recorded-witness-order-marker") == result
    assert gateway.calls == before


@pytest.mark.parametrize("missing", ["classification", "new-passing-witness"])
def test_sealing_still_refuses_missing_classification_or_new_witness(lane, missing):
    agent = lane.agent()
    if missing == "classification":
        agent.tool(witness_action())
        assert agent.tool(witness_test())["passed"] is False
        agent.tool(patch_action(lane))
        assert agent.tool(witness_test())["passed"] is True
    else:
        agent.tool(
            {
                "op": "classify",
                "classification": "KNOWN_RESTORATION",
                "diagnosis": "complete_response_refused",
                "evidence_ids": [],
            }
        )
    with pytest.raises(AgentRefusal, match="candidate_requires_known_class_and_new_regression"):
        agent.tool({"op": "seal_candidate", "evidence_ids": []})


class RawContentFixtureGateway(FixtureGateway):
    """Scripted unit responses, including non-JSON text; no model calls."""

    def prepare(self, payload, **kwargs):
        content = self.actions[0]
        transaction = super().prepare(payload, **kwargs)
        if isinstance(content, str):
            self.responses[transaction["dispatch"]]["content"] = content
        return transaction


def handoff_fixture(lane, directory="qualification-witnesses"):
    data = json.loads(canonical(lane.data))
    data["witness_directory"] = directory
    data["budgets"].update(
        max_model_calls=12, max_tokens=250000, max_runtime_seconds=900, lease_seconds=900
    )
    policy = RemediationPolicy.from_bytes(canonical(data))
    correct = witness_action()
    correct["file_id"] = directory + "/new.json"
    wrong = {**correct, "file_id": "admitted/new.json"}
    gateway = RawContentFixtureGateway(
        [
            "I will now create a witness.",
            wrong,
            {
                "op": "classify",
                "classification": "KNOWN_RESTORATION",
                "diagnosis": "complete_response_refused",
                "evidence_ids": ["parser.py:3"],
            },
            correct,
            {**witness_test(), "witness_file_id": correct["file_id"]},
            {"op": "read_file", "file_id": "parser.py", "offset": 0, "limit": 8000},
            {
                "op": "classify",
                "classification": "HUMAN_REVIEW_REQUIRED",
                "diagnosis": "semantic_review_required",
                "evidence_ids": [],
            },
        ]
    )
    agent = CodingAgent(
        policy,
        lane.candidate,
        lane.reference,
        lane.state,
        gateway,
        test_runner=lane.runner,
        owner_check=lambda: True,
        incident_envelope={"source": {"witness_directory": "incident-selected-directory"}},
        reproduction_receipt={
            "status": "failed",
            "source_sha256": sha(lane.broken),
            "receipt_sha256": "f" * 64,
            "invariant": "ordinary_complete_response_is_authored",
        },
    )
    result = agent.run("handoff-attempt", "handoff-marker")
    return agent, gateway, result, policy


@pytest.mark.parametrize("directory", ["qualification-witnesses", 'operator"quoted-directory'])
def test_run_protocol_witness_example_uses_only_validated_operator_directory(lane, directory):
    agent, gateway, result, policy = handoff_fixture(lane, directory)
    payload = next(call[1] for call in gateway.calls if call[0] == "prepare")
    example = next(
        json.loads(line)
        for line in payload["messages"][0]["content"].splitlines()
        if line.startswith('{"op":"run_tests"')
    )
    assert example["witness_file_id"] == directory + "/new.json"
    assert agent._witness(example["witness_file_id"]) == example["witness_file_id"]
    assert json.loads(payload["messages"][1]["content"])["witness_directory"] == directory
    assert result["outcome"] == "HUMAN_REVIEW_REQUIRED"
    assert len(result["provider_turns"]) == 7
    assert len(lane.calls) == 1 and lane.calls[0][2] == "witness"
    assert (lane.candidate / "parser.py").read_bytes() == lane.broken
    assert policy.data["budgets"]["max_model_calls"] == 12
    assert policy.data["budgets"]["max_tokens"] == 250000
    assert policy.data["budgets"]["max_runtime_seconds"] == 900
    before = list(gateway.calls)
    assert agent.run("handoff-attempt", "handoff-marker") == result
    assert gateway.calls == before


def test_run_feedback_distinguishes_only_three_observed_refusals_and_continues(lane):
    agent, gateway, result, _ = handoff_fixture(lane)
    turns = [agent._load(f"turn-{number:04d}.json") for number in range(1, 8)]
    for turn, reason in zip(
        turns[:3], ("invalid_action_json", "witness_file_id", "evidence_not_held")
    ):
        assert json.loads(turn["messages_after"][-1]["content"]) == {
            "status": "refused",
            "diagnostic_code": "AgentRefusal",
            "reason_code": reason,
        }
    assert turns[0]["evidence"] == turns[1]["evidence"] == turns[2]["evidence"] == {}
    assert json.loads(turns[4]["messages_after"][-1]["content"])["passed"] is False
    assert turns[4]["evidence"]
    assert result["outcome"] == "HUMAN_REVIEW_REQUIRED"
    assert result["reported_tokens"] == 70
    assert len([c for c in gateway.calls if c[0] == "execute"]) == 7
    assert (lane.candidate / "parser.py").read_bytes() == lane.broken


@pytest.mark.parametrize(
    "error",
    [
        AgentRefusal("before_digest"),
        AgentRefusal("PRIVATE_EXCEPTION_SENTINEL"),
        ValueError("PRIVATE_EXCEPTION_SENTINEL"),
        OSError("PRIVATE_EXCEPTION_SENTINEL"),
        TypeError("PRIVATE_EXCEPTION_SENTINEL"),
    ],
)
def test_run_feedback_other_refusals_and_exception_prose_stay_generic(lane, error):
    gateway = FixtureGateway(
        [
            {"op": "read_file", "file_id": "parser.py", "offset": 0, "limit": 1},
            {
                "op": "classify",
                "classification": "HUMAN_REVIEW_REQUIRED",
                "diagnosis": "semantic_review_required",
                "evidence_ids": [],
            },
        ]
    )
    agent = lane.agent(gateway)
    original = agent.tool

    def refuse_read(action):
        if action["op"] == "read_file":
            raise error
        return original(action)

    agent.tool = refuse_read
    result = agent.run("fallback-attempt", "fallback-marker")
    turn = agent._load("turn-0001.json")
    assert json.loads(turn["messages_after"][-1]["content"]) == {
        "status": "refused",
        "diagnostic_code": type(error).__name__,
    }
    assert b"PRIVATE_EXCEPTION_SENTINEL" not in canonical(turn)
    assert b"PRIVATE_EXCEPTION_SENTINEL" not in canonical(gateway.calls)
    assert result["outcome"] == "HUMAN_REVIEW_REQUIRED"
    assert not lane.calls


@pytest.mark.parametrize(
    "raw",
    [
        '{"op":"classify","op":"read_file"}',
        '{"op":"read_file","file_id":"parser.py","offset":0,"limit":1,"extra":true}',
        '{"op":"shell","argv":[]}',
        '{"op":"read_file","file_id":"parser.py","offset":0.0,"limit":1}',
        '{"op":"read_file","file_id":"parser.py","offset":NaN,"limit":1}',
        '{"op":"read_file","file_id":"parser.py","offset":0,"limit":1}{}',
    ],
)
def test_exact_json_action_protocol_refuses(raw):
    with pytest.raises(AgentRefusal):
        parse_action(raw, 64000)


@pytest.mark.parametrize(
    "file_id",
    [
        "../parser.py",
        "/parser.py",
        ".git/config",
        "frozen.py",
        "reference:../parser.py",
        "parser.py/../parser.py",
        "parser.py\\x",
    ],
)
def test_public_file_ids_cannot_select_other_authority(lane, file_id):
    with pytest.raises((AgentRefusal, OSError)):
        lane.agent().tool({"op": "read_file", "file_id": file_id, "offset": 0, "limit": 100})


@pytest.mark.parametrize("variant", ["symlink", "hardlink", "mode", "content", "reference_content"])
def test_source_identity_mode_and_digest_fences(lane, variant, tmp_path):
    a = lane.agent()
    p = lane.candidate / "parser.py"
    file_id = "parser.py"
    if variant == "symlink":
        p.unlink()
        p.symlink_to(lane.reference / "parser.py")
    elif variant == "hardlink":
        os.link(p, tmp_path / "second-name")
    elif variant == "mode":
        p.chmod(0o755)
    elif variant == "content":
        p.write_bytes(lane.fixed)
    else:
        file_id = "reference:parser.py"
        (lane.reference / "parser.py").write_bytes(lane.broken)
    with pytest.raises((AgentRefusal, OSError)):
        a.tool({"op": "read_file", "file_id": file_id, "offset": 0, "limit": 100})


def test_reproduction_and_new_baseline_negative_required_before_source_edit(lane):
    a = lane.agent()
    with pytest.raises(AgentRefusal):
        a.tool(patch_action(lane))
    a.tool(witness_action())
    a.tool(witness_test())
    a.reproduction = None
    with pytest.raises(AgentRefusal):
        a.tool(patch_action(lane))
    assert (lane.candidate / "parser.py").read_bytes() == lane.broken


@pytest.mark.parametrize(
    "variant",
    ["outside_function", "old_digest", "ambiguous_anchor", "reference_write", "python_witness"],
)
def test_edit_class_boundaries(lane, variant):
    a = ready(lane)
    v = patch_action(lane)
    if variant == "outside_function":
        v["edits"] = [{"old": "PREFIX = 'fixed'", "new": "PREFIX = 'changed'"}]
    elif variant == "old_digest":
        v["before_sha256"] = "0" * 64
    elif variant == "ambiguous_anchor":
        v["edits"] = [{"old": "fixed", "new": "new"}]
    elif variant == "reference_write":
        v["file_id"] = "reference:parser.py"
    else:
        v = witness_action()
        v["file_id"] = "tests/remediation_witness/new.py"
    with pytest.raises((AgentRefusal, ValueError, OSError)):
        a.tool(v)
    assert (lane.candidate / "parser.py").read_bytes() == lane.broken


def test_mutation_after_file_capture_refuses_installation(lane):
    a = ready(lane)
    original = a._owner
    count = 0

    def mutate():
        nonlocal count
        original()
        count += 1
        if count == 2:
            (lane.candidate / "parser.py").write_bytes(lane.broken + b"# concurrent writer\n")

    a._owner = mutate
    with pytest.raises(AgentRefusal):
        a.tool(patch_action(lane))
    assert b"return value" not in (lane.candidate / "parser.py").read_bytes()
    assert not list(lane.candidate.glob(".remediation-edit-*"))


def test_parent_pathname_replacement_refuses_witness_install(lane):
    a = lane.agent()
    original = a._owner
    count = 0

    def replace_parent():
        nonlocal count
        original()
        count += 1
        if count == 2:
            p = lane.candidate / "tests/remediation_witness"
            p.rename(p.with_name("retired"))
            p.mkdir()

    a._owner = replace_parent
    with pytest.raises(AgentRefusal):
        a.tool(witness_action())
    assert not (lane.candidate / "tests/remediation_witness/new.json").exists()


@pytest.mark.parametrize(
    "action",
    [
        {"op": "search", "file_ids": [{}], "literal_query": "x", "limit": 1},
        {
            "op": "classify",
            "classification": {},
            "diagnosis": "provider_external",
            "evidence_ids": [],
        },
        {
            "op": "classify",
            "classification": "PROVIDER_EXTERNAL",
            "diagnosis": "provider_external",
            "evidence_ids": [{}],
        },
        {"op": "run_tests", "suite_id": {}, "witness_file_id": None},
        {"op": "read_file", "file_id": "parser.py", "offset": True, "limit": 1},
    ],
)
def test_field_type_refusals_are_closed(lane, action):
    with pytest.raises(AgentRefusal):
        lane.agent().tool(action)


def test_raw_test_output_is_rejected_never_enters_remote_transcript(lane):
    def invalid(**kwargs):
        return {**lane.runner(**kwargs), "stdout": "PRIVATE_TEST_STDOUT"}

    gateway = FixtureGateway(
        [
            {"op": "run_tests", "suite_id": "reproducer", "witness_file_id": None},
            {
                "op": "classify",
                "classification": "HUMAN_REVIEW_REQUIRED",
                "diagnosis": "semantic_review_required",
                "evidence_ids": [],
            },
        ]
    )
    result = lane.agent(gateway, test_runner=invalid).run("attempt1", "marker1")
    assert result["outcome"] == "HUMAN_REVIEW_REQUIRED"
    assert b"PRIVATE_TEST_STDOUT" not in canonical(gateway.calls)


def test_source_change_during_trusted_test_refuses_receipt(lane):
    def change(**kwargs):
        receipt = lane.runner(**kwargs)
        (lane.candidate / "parser.py").write_bytes(lane.fixed)
        return receipt

    with pytest.raises(AgentRefusal):
        lane.agent(test_runner=change).tool(
            {"op": "run_tests", "suite_id": "reproducer", "witness_file_id": None}
        )


def test_owner_fencing_refuses_before_provider_or_tool(lane):
    gateway = FixtureGateway(actions(lane))
    a = lane.agent(gateway, owner_check=lambda: False)
    with pytest.raises(AgentRefusal):
        a.run("attempt1", "marker1")
    assert not gateway.calls
    assert not (lane.state / "admission.json").exists()


def test_uncertain_provider_recovery_fetches_exact_dispatch_never_reexecutes(lane):
    gateway = FixtureGateway(
        [
            {
                "op": "classify",
                "classification": "EXPECTED_BEHAVIOR",
                "diagnosis": "expected_behavior",
                "evidence_ids": [],
            }
        ]
    )
    gateway.uncertain = True
    a = lane.agent(gateway)
    r = a.run("attempt1", "marker1")
    assert r["outcome"] == "INDETERMINATE"
    before = list(gateway.calls)
    observed = lane.agent(gateway).inspect("attempt1", "marker1")
    assert observed["outcome"] == "INDETERMINATE" and observed["replayed"] is False
    assert gateway.calls == before
    gateway.uncertain = False
    r = lane.agent(gateway).run("attempt1", "marker1")
    assert r["outcome"] == "EXPECTED_BEHAVIOR"
    assert [c[0] for c in gateway.calls] == ["prepare", "execute", "fetch"]
    assert r["provider_turns"][0]["dispatch"] == before[1][1]["dispatch"]
    assert r["provider_turns"][0]["recovered_fetch_only"] is True


def test_uncertain_prepare_consumes_intent_and_cannot_repeat(lane):
    gateway = FixtureGateway([])

    def fail(*args, **kwargs):
        gateway.calls.append(("prepare", args, kwargs))
        raise TimeoutError()

    gateway.prepare = fail
    assert lane.agent(gateway).run("a", "m")["outcome"] == "INDETERMINATE"
    assert lane.agent(gateway).run("a", "m")["outcome"] == "INDETERMINATE"
    assert len(gateway.calls) == 1


def test_effect_intent_survives_loss_and_inspection_observes_postimage_without_replay(lane):
    gateway = FixtureGateway([witness_action()])
    a = lane.agent(gateway)
    original = a.tool

    def lose_after_install(action):
        original(action)
        raise KeyboardInterrupt()

    a.tool = lose_after_install
    with pytest.raises(KeyboardInterrupt):
        a.run("attempt1", "marker1")
    before = list(gateway.calls)
    observed = lane.agent(gateway).inspect("attempt1", "marker1")
    assert observed["turns"][0]["phase"] == "ACTION_INTENT"
    assert observed["turns"][0]["edit_observation"] == "exact_postimage"
    assert observed["outcome"] == "INDETERMINATE"
    assert lane.agent(gateway).run("attempt1", "marker1")["outcome"] == "INDETERMINATE"
    assert gateway.calls == before and not lane.calls


def test_test_intent_after_callback_loss_does_not_rerun(lane):
    gateway = FixtureGateway(
        [{"op": "run_tests", "suite_id": "reproducer", "witness_file_id": None}]
    )

    def loss(**kwargs):
        lane.runner(**kwargs)
        raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        lane.agent(gateway, test_runner=loss).run("a", "m")
    assert lane.agent(gateway).inspect("a", "m")["turns"][0]["phase"] == "ACTION_INTENT"
    assert lane.agent(gateway).run("a", "m")["outcome"] == "INDETERMINATE"
    assert len(lane.calls) == 1


def test_distinct_docket_cannot_rebind_existing_agent_journal(lane):
    gateway = FixtureGateway(
        [
            {
                "op": "classify",
                "classification": "EXPECTED_BEHAVIOR",
                "diagnosis": "expected_behavior",
                "evidence_ids": [],
            }
        ]
    )
    lane.agent(gateway).run("a", "m")
    with pytest.raises(AgentRefusal):
        lane.agent(gateway).run("a2", "m")
    assert lane.agent(gateway).inspect("a2", "m")["diagnostic_code"] == "action_identity_conflict"
    assert len(gateway.calls) == 2


def test_current_witness_must_pass_after_current_candidate_change(lane):
    a = ready(lane)
    a.tool(patch_action(lane))
    a.tool(
        {
            "op": "classify",
            "classification": "KNOWN_RESTORATION",
            "diagnosis": "complete_response_refused",
            "evidence_ids": [],
        }
    )
    with pytest.raises(AgentRefusal):
        a.tool({"op": "seal_candidate", "evidence_ids": []})
    a.tool(witness_test())
    assert a.tool({"op": "seal_candidate", "evidence_ids": []})["status"] == "candidate_proposed"


def test_provider_call_budget_exhaustion_holds_all_authored_closure_facts(lane):
    gateway = FixtureGateway(
        [{"op": "read_file", "file_id": "parser.py", "offset": 0, "limit": 5}] * 16
    )
    result = lane.agent(gateway).run("a", "m")
    assert result["outcome"] == "BUDGET_EXHAUSTED"
    assert result["provider_calls_used"] == 16 and result["provider_executions_closed"] is True
    assert len([c for c in gateway.calls if c[0] == "execute"]) == 16


def test_uncertain_execution_is_not_called_closed(lane):
    gateway = FixtureGateway([{"op": "read_file", "file_id": "parser.py", "offset": 0, "limit": 5}])
    gateway.uncertain = True
    result = lane.agent(gateway).run("a", "m")
    assert result["provider_calls_used"] == 1 and result["provider_executions_closed"] is False


@pytest.mark.parametrize("kind", ["definitive", "pre_send"])
def test_provider_terminal_refusal_preserves_safe_diagnostics_without_narrative(lane, kind):
    from gov_webui.generation_executor import ProviderDefinitiveFailure, ProviderRefusedBeforeSend

    gateway = FixtureGateway([{"op": "read_file", "file_id": "parser.py", "offset": 0, "limit": 5}])

    def fail(transaction, **kwargs):
        cls = ProviderDefinitiveFailure if kind == "definitive" else ProviderRefusedBeforeSend
        exc = cls(
            "PRIVATE_PROVIDER_TEXT",
            provider_diagnostics={
                "http_status": 429,
                "provider_error_id": "err-1",
                "provider_request_ids": {
                    "x-request-id": "req-1",
                    "authorization": "PRIVATE_CREDENTIAL",
                },
                "configured_provider_id": "openrouter",
                "configured_model_id": "z-ai/glm-5.3",
                "raw_body": "PRIVATE_BODY",
                "observed_at": "2026-10-04T07:00:00Z",
            },
        )
        raise exc

    gateway.execute = fail
    result = lane.agent(gateway).run("a", "m")
    assert result["outcome"] == "PROVIDER_EXTERNAL" and result["provider_executions_closed"] is True
    diag = result["provider_turns"][0]["diagnostics"]
    assert diag["http_status"] == 429 and diag["provider_error_id"] == "err-1"
    assert diag["provider_request_ids"] == {"x-request-id": "req-1"}
    assert b"PRIVATE" not in canonical(result)


def test_witness_edited_after_pass_cannot_reuse_old_receipt(lane):
    a = ready(lane)
    a.tool(patch_action(lane))
    a.tool(witness_test())
    p = lane.candidate / "tests/remediation_witness/new.json"
    original = p.read_bytes()
    modified = original.replace(b"A synthetic complete response.", b"A second synthetic response.")
    a.tool(
        {
            "op": "apply_patch",
            "file_id": "tests/remediation_witness/new.json",
            "before_sha256": sha(original),
            "edits": [{"old": original.decode(), "new": modified.decode()}],
        }
    )
    a.tool(
        {
            "op": "classify",
            "classification": "KNOWN_RESTORATION",
            "diagnosis": "complete_response_refused",
            "evidence_ids": [],
        }
    )
    with pytest.raises(AgentRefusal):
        a.tool({"op": "seal_candidate", "evidence_ids": []})


def test_inspect_before_any_intent_is_bounded_readonly(lane):
    gateway = FixtureGateway([])
    observed = lane.agent(gateway).inspect("a", "m")
    assert observed["outcome"] == "INDETERMINATE" and observed["replayed"] is False
    assert not gateway.calls and not lane.calls and not list(lane.state.iterdir())


@pytest.mark.parametrize("binding", ["exact", "wrong_dispatch", "wrong_digest"])
def test_unknown_available_closure_is_exact_not_error_string_inference(lane, binding):
    from gov_webui.generation_executor import (
        ProviderOutcomeUnknown,
        VerifiedProviderExecutionClosure,
    )

    gateway = FixtureGateway([{"op": "read_file", "file_id": "parser.py", "offset": 0, "limit": 5}])

    def incomplete(transaction, **kwargs):
        raw = canonical({"event": "transport_failure", "class": "other"})
        dispatch = transaction["dispatch"] if binding != "wrong_dispatch" else "sha256:" + "0" * 64
        digest = "sha256:" + sha(raw) if binding != "wrong_digest" else "sha256:" + "0" * 64
        exc = ProviderOutcomeUnknown("PRIVATE_ERROR_TEXT")
        exc.execution_closure = VerifiedProviderExecutionClosure(dispatch, digest, raw)
        raise exc

    gateway.execute = incomplete
    result = lane.agent(gateway).run("a", "m")
    assert result["outcome"] == "INDETERMINATE"
    assert result["provider_executions_closed"] is (binding == "exact")
    assert b"PRIVATE" not in canonical(result)


def navigation_agent(lane, candidate, reference, symbol="parse", gateway=None):
    """Enroll exact local public bytes without importing/evaluating their source."""
    for root, raw in [
        (lane.baseline, candidate),
        (lane.candidate, candidate),
        (lane.reference, reference),
    ]:
        (root / "parser.py").write_bytes(raw)
    data = json.loads(canonical(lane.data))
    data["source_inventory"][1]["sha256"] = content_digest(candidate)
    data["repair"]["symbol"] = symbol
    data["repair"]["reference_source_sha256"] = content_digest(reference)
    data["repair"]["reference_function_sha256"] = content_digest(
        function_span(reference, symbol)[2]
    )
    return CodingAgent(
        RemediationPolicy.from_bytes(canonical(data)),
        lane.candidate,
        lane.reference,
        lane.state,
        gateway or FixtureGateway([]),
        test_runner=lane.runner,
        owner_check=lambda: True,
        reproduction_receipt={
            "status": "failed",
            "source_sha256": sha(candidate),
            "receipt_sha256": "f" * 64,
            "invariant": "ordinary_complete_response_is_authored",
        },
    )


@pytest.mark.parametrize("file_id", ["parser.py", "reference:parser.py"])
@pytest.mark.parametrize(
    "ending,prefix",
    [
        ("\n", "# ASCII padding\n"),
        ("\r\n", "# café 😀 padding\r\n"),
        ("\n", "# café\u2028# 😀 padding\n"),
    ],
)
def test_search_byte_offset_reads_exact_line_after_long_utf8_prefix(lane, file_id, ending, prefix):
    candidate = (prefix * 700 + "def parse(value):" + ending + "    return value" + ending).encode()
    reference = ("# reference prefix" + ending).encode() + candidate
    assert len(candidate) > 8000
    a = navigation_agent(lane, candidate, reference)
    raw = reference if file_id.startswith("reference:") else candidate
    match = a.tool(
        {"op": "search", "file_ids": [file_id], "literal_query": "def parse", "limit": 1}
    )["matches"][0]
    assert match["byte_offset"] == raw.index(b"def parse(value):")
    assert match["line"] == len(raw[: match["byte_offset"]].decode().splitlines()) + 1
    assert match["text"] == "def parse(value):"
    observed = a.tool(
        {
            "op": "read_file",
            "file_id": match["file_id"],
            "offset": match["byte_offset"],
            "limit": len(raw) - match["byte_offset"],
        }
    )
    assert observed["content"].startswith("def parse(value):" + ending)
    assert observed["offset"] == match["byte_offset"] and observed["total_bytes"] == len(raw)
    assert observed["sha256"] == sha(raw)


@pytest.mark.parametrize("file_id", ["parser.py", "reference:parser.py"])
def test_search_offset_navigates_actual_large_gateway_source(lane, file_id):
    import gov_webui.ag_provider_gateway as gateway_module

    raw = Path(gateway_module.__file__).read_bytes()
    assert len(raw) > 8000
    a = navigation_agent(lane, raw, raw, "AgProviderGateway._parse_body")
    matches = a.tool(
        {"op": "search", "file_ids": [file_id], "literal_query": "_parse_body", "limit": 8}
    )["matches"]
    match = next(m for m in matches if m["text"].lstrip().startswith("def _parse_body("))
    # Existing line-as-offset navigation reads unrelated imports, demonstrating
    # the interface mismatch independently of the model's intended action.
    wrong = a.tool({"op": "read_file", "file_id": file_id, "offset": match["line"], "limit": 160})
    assert "def _parse_body(" not in wrong["content"]
    assert match["byte_offset"] == raw.index(b"    def _parse_body(")
    right = a.tool(
        {"op": "read_file", "file_id": file_id, "offset": match["byte_offset"], "limit": 120}
    )
    assert right["content"].startswith("    def _parse_body(")


@pytest.mark.parametrize(
    "file_id", ["../parser.py", "reference:../parser.py", "frozen.py", "reference:frozen.py"]
)
def test_search_navigation_keeps_public_path_authority(lane, file_id):
    with pytest.raises(AgentRefusal):
        lane.agent().tool(
            {"op": "search", "file_ids": [file_id], "literal_query": "parse", "limit": 1}
        )


def test_search_navigation_keeps_limit_order_and_text_bound(lane):
    raw = (
        "# " + "x" * 600 + " needle\r\n# second needle\n\ndef parse(value):\n    return value\n"
    ).encode()
    a = navigation_agent(lane, raw, raw)
    one = a.tool(
        {
            "op": "search",
            "file_ids": ["parser.py", "reference:parser.py"],
            "literal_query": "needle",
            "limit": 1,
        }
    )["matches"]
    assert len(one) == 1 and one[0]["byte_offset"] == 0 and len(one[0]["text"]) == 512
    all_matches = a.tool(
        {
            "op": "search",
            "file_ids": ["parser.py", "reference:parser.py"],
            "literal_query": "needle",
            "limit": 4,
        }
    )["matches"]
    assert [(m["file_id"], m["byte_offset"]) for m in all_matches] == [
        ("parser.py", 0),
        ("parser.py", raw.index(b"# second")),
        ("reference:parser.py", 0),
        ("reference:parser.py", raw.index(b"# second")),
    ]
    with pytest.raises(AgentRefusal):
        a.tool({"op": "search", "file_ids": ["parser.py"], "literal_query": "needle", "limit": 65})


def test_run_search_feedback_drives_same_byte_coordinate(lane):
    raw = ("# café 😀 padding\r\n" * 700 + "def parse(value):\r\n    return value\r\n").encode()
    gateway = FixtureGateway([])
    a = navigation_agent(lane, raw, raw, gateway=gateway)
    actions = [
        {"op": "search", "file_ids": ["parser.py"], "literal_query": "def parse", "limit": 1},
        None,
        {
            "op": "classify",
            "classification": "HUMAN_REVIEW_REQUIRED",
            "diagnosis": "semantic_review_required",
            "evidence_ids": [],
        },
    ]
    original_prepare = gateway.prepare

    def prepare(payload, **kwargs):
        action = actions.pop(0)
        if action is None:
            match = json.loads(payload["messages"][-1]["content"])["matches"][0]
            action = {
                "op": "read_file",
                "file_id": match["file_id"],
                "offset": match["byte_offset"],
                "limit": len(raw) - match["byte_offset"],
            }
        gateway.actions.append(action)
        return original_prepare(payload, **kwargs)

    gateway.prepare = prepare
    result = a.run("navigation-attempt", "navigation-marker")
    read_feedback = json.loads(a._load("turn-0002.json")["messages_after"][-1]["content"])
    assert read_feedback["content"].startswith("def parse(value):\r\n")
    assert result["provider_calls_used"] == 3 and result["provider_executions_closed"] is True
    assert not lane.calls and (lane.candidate / "parser.py").read_bytes() == raw
    protocol = gateway.calls[0][1]["messages"][0]["content"]
    assert "zero-based UTF-8 byte" in protocol and "byte_offset" in protocol


def test_recorded_f12_witness_action_on_fresh_candidate(lane):
    data = json.loads(canonical(lane.data))
    data["witness_directory"] = "qualification-witnesses"
    policy = RemediationPolicy.from_bytes(canonical(data))
    action = {
        "op": "apply_patch",
        "file_id": "qualification-witnesses/new.json",
        "before_sha256": None,
        "edits": [
            {
                "old": "",
                "new": '{"schema":"marginalia.remediation-parser-witness/v1","cases":[{"protocol":"openai-compatible","model_id":"orion-marginalia-cpu-qualification:latest","response":{"choices":[{"message":{"content":"A '
                "synthetic complete "
                'response."},"finish_reason":"stop"}],"model":"orion-marginalia-cpu-qualification:latest","usage":{"prompt_tokens":1,"completion_tokens":1}},"expected":{"outcome":"authored","content":"A '
                'synthetic complete response."}}]}',
            }
        ],
    }
    gateway = FixtureGateway(
        [
            action,
            {
                "op": "classify",
                "classification": "HUMAN_REVIEW_REQUIRED",
                "diagnosis": "semantic_review_required",
                "evidence_ids": [],
            },
        ]
    )
    agent = CodingAgent(
        policy,
        lane.candidate,
        lane.reference,
        lane.state,
        gateway,
        test_runner=lane.runner,
        owner_check=lambda: True,
    )
    original_save = agent._save
    intents = []

    def observe_intent(name, value):
        if value.get("phase") == "ACTION_INTENT" and value.get("action") == action:
            assert not (lane.candidate / action["file_id"]).exists()
            intents.append(value["effect_plan"])
        return original_save(name, value)

    agent._save = observe_intent
    assert not (lane.candidate / data["witness_directory"]).exists()
    result = agent.run("recorded-f12-attempt", "recorded-f12-marker")
    assert result["outcome"] == "HUMAN_REVIEW_REQUIRED"
    assert (lane.candidate / action["file_id"]).read_bytes() == action["edits"][0]["new"].encode()
    first = agent._load("turn-0001.json")
    assert first["phase"] == "ACTION_DONE"
    assert json.loads(first["messages_after"][-1]["content"])["status"] == "applied"
    assert len(intents) == 1 and intents[0]["original_identity"] is None
    assert (lane.candidate / "parser.py").read_bytes() == lane.broken


def fresh_witness_agent(lane, gateway=None, *, directory="qualification-witnesses", **kwargs):
    data = json.loads(canonical(lane.data))
    data["witness_directory"] = directory
    policy = RemediationPolicy.from_bytes(canonical(data))
    gateway = gateway or FixtureGateway(
        [
            {
                "op": "classify",
                "classification": "HUMAN_REVIEW_REQUIRED",
                "diagnosis": "semantic_review_required",
                "evidence_ids": [],
            }
        ]
    )
    return CodingAgent(
        policy,
        lane.candidate,
        lane.reference,
        lane.state,
        gateway,
        test_runner=lane.runner,
        owner_check=kwargs.pop("owner_check", lambda: True),
    ), gateway


@pytest.mark.parametrize("directory", ["qualification-witnesses", "tests/new-witnesses"])
def test_run_initializes_only_admitted_leaf_before_first_model(lane, directory):
    agent, gateway = fresh_witness_agent(lane, directory=directory)
    witness_dir = lane.candidate / directory
    before = {p.relative_to(lane.candidate) for p in lane.candidate.rglob("*")}
    prepare = gateway.prepare

    def check_prepare(*args, **kwargs):
        assert witness_dir.is_dir()
        assert witness_dir.stat().st_uid == witness_dir.parent.stat().st_uid == os.geteuid()
        assert witness_dir.stat().st_mode & 0o777 == 0o700
        assert list(witness_dir.iterdir()) == []
        return prepare(*args, **kwargs)

    gateway.prepare = check_prepare
    assert agent.run("leaf-attempt", "leaf-marker")["outcome"] == "HUMAN_REVIEW_REQUIRED"
    after = {p.relative_to(lane.candidate) for p in lane.candidate.rglob("*")}
    assert after - before == {Path(directory)}


def test_witness_directory_restart_reuses_inode_without_provider_reexecution(lane):
    agent, gateway = fresh_witness_agent(lane)
    gateway.uncertain = True
    assert agent.run("restart-attempt", "restart-marker")["outcome"] == "INDETERMINATE"
    witness_dir = lane.candidate / "qualification-witnesses"
    initial = witness_dir.stat()
    gateway.uncertain = False
    restarted, _ = fresh_witness_agent(lane, gateway)
    result = restarted.run("restart-attempt", "restart-marker")
    assert result["outcome"] == "HUMAN_REVIEW_REQUIRED"
    assert (witness_dir.stat().st_dev, witness_dir.stat().st_ino) == (
        initial.st_dev,
        initial.st_ino,
    )
    assert [c[0] for c in gateway.calls] == ["prepare", "execute", "fetch"]
    calls = list(gateway.calls)
    assert fresh_witness_agent(lane, gateway)[0].run("restart-attempt", "restart-marker") == result
    assert gateway.calls == calls


@pytest.mark.parametrize("kind", ["symlink", "file"])
def test_witness_directory_wrong_kind_refuses_before_model(lane, kind):
    directory = lane.candidate / "qualification-witnesses"
    if kind == "symlink":
        directory.symlink_to(lane.reference, target_is_directory=True)
    else:
        directory.write_bytes(b"ordinary file")
    agent, gateway = fresh_witness_agent(lane)
    with pytest.raises(AgentRefusal):
        agent.run("kind-attempt", "kind-marker")
    assert not gateway.calls
    if kind == "symlink":
        assert directory.is_symlink() and not (lane.reference / "new.json").exists()
    else:
        assert directory.read_bytes() == b"ordinary file"


def test_stale_owner_never_initializes_witness_directory(lane):
    agent, gateway = fresh_witness_agent(lane, owner_check=lambda: False)
    with pytest.raises(AgentRefusal, match="owner_fenced"):
        agent.run("stale-attempt", "stale-marker")
    assert not (lane.candidate / "qualification-witnesses").exists()
    assert not gateway.calls


def test_changed_policy_source_refuses_before_witness_initialization(lane):
    agent, gateway = fresh_witness_agent(lane)
    (lane.baseline / "parser.py").write_bytes(b"changed")
    with pytest.raises(ValueError, match="pinned baseline source changed"):
        agent.run("policy-attempt", "policy-marker")
    assert not (lane.candidate / "qualification-witnesses").exists()
    assert not gateway.calls


def test_missing_witness_parent_is_not_recursively_created(lane):
    agent, gateway = fresh_witness_agent(lane, directory="absent-parent/witnesses")
    with pytest.raises(AgentRefusal, match="witness_directory_parent_missing"):
        agent.run("parent-attempt", "parent-marker")
    assert not (lane.candidate / "absent-parent").exists()
    assert not gateway.calls


@pytest.mark.parametrize("replacement", ["parent", "root"])
def test_captured_witness_parent_or_root_replacement_refuses_creation(
    lane, monkeypatch, replacement
):
    agent, gateway = fresh_witness_agent(lane, directory="tests/new-witnesses")
    original_parent = agent_module._parent
    target = lane.candidate / "tests" if replacement == "parent" else lane.candidate
    retired = target.with_name(target.name + "-retired")

    @contextmanager
    def replace_after_capture(root, relative):
        with original_parent(root, relative) as captured:
            if root == lane.candidate and relative == "tests/new-witnesses":
                target.rename(retired)
                target.mkdir()
            yield captured

    monkeypatch.setattr(agent_module, "_parent", replace_after_capture)
    with pytest.raises(AgentRefusal):
        agent.run("history-attempt", "history-marker")
    assert not gateway.calls
    assert not (lane.candidate / "tests/new-witnesses").exists()
    assert not (
        retired / ("new-witnesses" if replacement == "parent" else "tests/new-witnesses")
    ).exists()


def test_witness_parent_owned_by_other_principal_refuses_creation(lane, monkeypatch):
    agent, gateway = fresh_witness_agent(lane)
    uid = os.geteuid()
    monkeypatch.setattr(agent_module.os, "geteuid", lambda: uid + 1)
    with pytest.raises(AgentRefusal, match="witness_directory_owner"):
        agent.run("uid-attempt", "uid-marker")
    assert not (lane.candidate / "qualification-witnesses").exists()
    assert not gateway.calls


def test_patch_planning_does_not_initialize_missing_witness_directory(lane):
    agent, gateway = fresh_witness_agent(lane)
    action = witness_action()
    action["file_id"] = "qualification-witnesses/new.json"
    with pytest.raises(FileNotFoundError):
        agent._patch(action, plan_only=True)
    assert not (lane.candidate / "qualification-witnesses").exists()
    assert not gateway.calls
