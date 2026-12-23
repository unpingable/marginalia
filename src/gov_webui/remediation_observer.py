# SPDX-License-Identifier: Apache-2.0
"""Compose existing, exact remediation observations without starting work.

Installed mechanics own producer, profile and source checks. This module cannot
advance a role, create a candidate, submit inference, run tests or deploy. A
missing receipt or owner lease is never execution-closure evidence.
"""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from gov_webui.remediation_agent import CodingAgent
from gov_webui.remediation_boundaries import RemediationRefusal, read_json, require_digest
from gov_webui.remediation_controllers import ControllerRefusal, canonical, sha
from gov_webui.remediation_witness import canonical_reproducer


def _pending(code):
    return "indeterminate", {"execution_terminal": False, "diagnostic_code": code}


def _all_coding_closed(closure):
    fields = {"local_execution_closed", "provider_executions_closed", "test_executions_closed"}
    return (
        isinstance(closure, dict)
        and set(closure) == fields
        and all(closure[key] is True for key in fields)
    )


def _test(mechanics, source, witness, suite):
    result = mechanics._test(source, witness, suite, inspect_only=True)
    if not isinstance(result, dict):
        raise ControllerRefusal("test inspection is not a trusted observation")
    status = result.get("status")
    if status not in {"passed", "failed", "indeterminate", "not_started"}:
        raise ControllerRefusal("test inspection status is unknown")
    if status in {"passed", "failed"}:
        if result.get("passed") is not (status == "passed"):
            raise ControllerRefusal("test receipt status differs")
        require_digest("sha256:" + result["receipt_sha256"], "test receipt")
        if result["source_sha256"] != sha(
            (source / mechanics.policy.data["repair"]["file"]).read_bytes()
        ):
            raise ControllerRefusal("test receipt source differs")
    return result


def _coded_candidate(mechanics, before):
    candidate = mechanics.policy.verify_candidate(mechanics.candidate, mechanics.reference)
    witness, digest = mechanics._witness_identity()
    require_digest(digest, "candidate witness")
    if candidate["inventory_digest"] != before.get(
        "candidate_inventory_digest"
    ) or digest != before.get("witness_digest"):
        raise ControllerRefusal("candidate or witness differs from coding receipt")
    return candidate, witness, digest


def _agent(mechanics):
    previous = mechanics._chain("reproduce", "reproduction_receipt")
    if previous.get("baseline_reproduced") is not True:
        raise ControllerRefusal("agent inspection lacks reproduced invariant")
    agent = mechanics._coding_agent(inspect_only=True)
    if agent is None:
        return _pending("original_coding_state_missing")
    dispatch = mechanics.context.dispatch
    identity = CodingAgent._action_identity(
        mechanics.policy.digest, dispatch.attempt, dispatch.marker
    )
    observed = agent.inspect(dispatch.attempt, dispatch.marker)
    if (
        not isinstance(observed, dict)
        or observed.get("action_identity") != identity
        or observed.get("policy_digest") != mechanics.policy.digest
    ):
        raise ControllerRefusal("coding observation differs from exact action")
    held = observed.get("result")
    if held is None:
        closure = mechanics.closure_facts()
        if _all_coding_closed(closure):
            return "failure", {
                "execution_terminal": True,
                "provider_executions_closed": True,
                "test_executions_closed": True,
                "human_review_required": True,
                "diagnostic_code": "original_coding_closed_without_candidate",
            }
        return _pending("original_coding_producers_unproved")
    if (
        not isinstance(held, dict)
        or held.get("action_identity") != identity
        or held.get("policy_digest") != mechanics.policy.digest
    ):
        raise ControllerRefusal("held coding result differs from exact action")
    if held.get("provider_executions_closed") is not True:
        return _pending("original_provider_execution_unproved")
    closure = mechanics.closure_facts()
    if not _all_coding_closed(closure):
        return _pending("original_coding_producers_unproved")
    if held.get("outcome") != "CANDIDATE_PROPOSED":
        if held.get("outcome") not in {
            "HUMAN_REVIEW_REQUIRED",
            "PROVIDER_EXTERNAL",
            "FAILURE_NOT_REPRODUCED",
            "EXPECTED_BEHAVIOR",
            "BUDGET_EXHAUSTED",
        }:
            return _pending("coding_outcome_unproved")
        return "failure", {
            "execution_terminal": True,
            "provider_executions_closed": True,
            "classification": "EXTERNAL_PROVIDER_FAILURE"
            if held.get("outcome") == "PROVIDER_EXTERNAL"
            else held.get("classification"),
            "human_review_required": held.get("classification") == "HUMAN_REVIEW_REQUIRED",
        }
    candidate = mechanics.policy.verify_candidate(mechanics.candidate, mechanics.reference)
    if held.get("candidate") != candidate:
        raise ControllerRefusal("candidate differs from held coding manifest")
    witnesses = candidate.get("witnesses")
    if not isinstance(witnesses, list) or len(witnesses) != 1:
        raise ControllerRefusal("coding candidate lacks one exact witness")
    selected = witnesses[0]
    relative = selected["path"]
    path = PurePosixPath(relative)
    if (
        not isinstance(relative, str)
        or not path.parts
        or path.is_absolute()
        or str(path) != relative
        or "\\" in relative
        or any(part in {".", "..", ".git"} for part in path.parts)
    ):
        raise ControllerRefusal("coding witness path is not ordinary candidate evidence")
    witness, digest = mechanics.candidate / relative, selected["sha256"]
    require_digest(digest, "candidate witness")
    if "sha256:" + sha(witness.read_bytes()) != digest:
        raise ControllerRefusal("coding witness bytes differ from manifest")
    original = held.get("witnesses")
    if (
        not isinstance(original, list)
        or len(original) != 1
        or not isinstance(original[0], dict)
        or set(original[0])
        != {"witness_sha256", "baseline_receipt_sha256", "candidate_receipt_sha256"}
        or original[0]["witness_sha256"] != digest.removeprefix("sha256:")
    ):
        raise ControllerRefusal("original coding witness receipt identity differs")
    for key in ("baseline_receipt_sha256", "candidate_receipt_sha256"):
        require_digest("sha256:" + original[0][key], "original coding witness receipt")
    if mechanics.inspect_coding_witness_receipts(held, candidate, digest) is not True:
        return _pending("original_coding_witness_receipts_unproved")
    baseline = _test(mechanics, mechanics.baseline, witness, "witness")
    fixed = _test(mechanics, mechanics.candidate, witness, "witness")
    if baseline["status"] not in {"passed", "failed"} or fixed["status"] not in {
        "passed",
        "failed",
    }:
        return _pending("original_witness_execution_unproved")
    if baseline["status"] != "failed" or fixed["passed"] is not True:
        return "failure", {
            "execution_terminal": True,
            "provider_executions_closed": True,
            "human_review_required": True,
            "diagnostic_code": "candidate_witness_refused",
        }
    require_digest(digest, "candidate witness")
    if mechanics.policy.verify_candidate(mechanics.candidate, mechanics.reference) != candidate:
        raise ControllerRefusal("candidate changed during original witness inspection")
    record = mechanics.action_root / "agent-independent-tests.json"
    if record.exists():
        expected = {
            "schema": "marginalia.remediation-independent-agent-tests/v1",
            "coding_result_digest": "sha256:" + sha(canonical(held)),
            "candidate_inventory_digest": candidate["inventory_digest"],
            "witness_digest": digest,
            "witness_path": relative,
            "baseline_receipt_sha256": baseline["receipt_sha256"],
            "candidate_receipt_sha256": fixed["receipt_sha256"],
        }
        if read_json(record) != expected:
            raise ControllerRefusal("retained independent coding test record differs")
    return "success", {
        "execution_terminal": True,
        "provider_executions_closed": True,
        "new_regression_witness": True,
        "baseline_witness_failed": True,
        "witness_digest": digest,
        "witness_path": relative,
        "candidate_inventory_digest": candidate["inventory_digest"],
    }


def _verify(mechanics):
    bindings = mechanics.context.descriptor["bindings"]
    action = mechanics.context.store.action(bindings["deployment_action_id"])
    if (
        action["job_id"] != mechanics.context.plan.job_id
        or action["kind"] not in {"deploy", "rollback"}
        or action["state"] != "TERMINAL"
    ):
        raise ControllerRefusal("verification inspection lacks exact completed deployment")
    key = "rollback_receipt" if action["kind"] == "rollback" else "deployment_receipt"
    if action["result"]["receipt_digest"] != bindings.get(key):
        raise ControllerRefusal("verification deployment binding differs")
    predecessor = action["result"]["facts"]
    target = mechanics._target()
    image = predecessor["rollback_image"] if action["kind"] == "rollback" else predecessor["image"]
    source = (
        target.data["predecessor"]["source_revision"]
        if action["kind"] == "rollback"
        else predecessor["source_revision"]
    )
    if (
        action["kind"] == "deploy"
        and action["result"]["outcome"] == "failed"
        and predecessor.get("deployment_completed") is False
    ):
        if predecessor.get("execution_terminal") is not True:
            raise ControllerRefusal("verification failed prefix has unproved original closure")
        prefix, digest = _closed_stop_prefix(
            target,
            image,
            source,
            action["action_id"],
            predecessor.get("closed_stop_prefix_digest"),
        )
        if predecessor.get("closed_stop_prefix") != prefix:
            raise ControllerRefusal("verification original stopped-prefix differs")
        verification = {
            "image": image,
            "source_revision": source,
            "target_id": target.data["id"],
            "execution_terminal": True,
            "verification_complete": True,
            "diagnostic_code": "original_closed_before_up",
            "identity_matches": False,
            "ready": False,
            "reproducer_passed": False,
            "unrelated_project_passed": False,
            "history_preserved": False,
            "input_preserved": False,
        }
    else:
        if action["result"]["outcome"] != "succeeded":
            raise ControllerRefusal(
                "verification failed deployment lacks qualified closed-prefix law"
            )
        verification = target.inspect_verification(image, source)
    if verification.get("execution_terminal") is not True:
        return _pending("original_verification_producers_unproved")
    if (
        verification.get("image") != image
        or verification.get("source_revision") != source
        or verification.get("target_id") != target.data["id"]
    ):
        raise ControllerRefusal("verification observation identity differs")
    keys = {
        "identity_matches",
        "ready",
        "unrelated_project_passed",
        "history_preserved",
        "input_preserved",
    }
    if action["kind"] != "rollback":
        keys.add("reproducer_passed")
    passed = verification.get("verification_complete") is True and all(
        verification.get(k) is True for k in keys
    )
    return ("success" if passed else "failure"), {
        **predecessor,
        "execution_terminal": True,
        "image": image,
        "source_revision": source,
        "verification": verification,
        "target_id": target.data["id"],
        "deployment_action_id": action["action_id"],
    }


def _deployment(mechanics, rollback):
    built = mechanics._chain("build", None if rollback else "build_receipt")
    target = mechanics._target()
    if rollback:
        bindings = mechanics.context.descriptor["bindings"]
        failed = [
            a
            for a in mechanics.context.store.actions(mechanics.context.plan.job_id)
            if a["kind"] == "verify"
            and a["state"] == "TERMINAL"
            and a["result"]["outcome"] == "failed"
        ]
        if (
            len(failed) != 1
            or failed[0]["result"]["receipt_digest"] != bindings.get("failed_verification_receipt")
            or failed[0]["result"]["facts"].get("deployment_action_id")
            != bindings.get("deployment_action_id")
        ):
            raise ControllerRefusal("rollback inspection failed verification differs")
        deployed = mechanics.context.store.action(bindings["deployment_action_id"])
        if (
            deployed["job_id"] != mechanics.context.plan.job_id
            or deployed["kind"] != "deploy"
            or deployed["state"] != "TERMINAL"
            or deployed["result"]["facts"].get("image") != built["image"]
        ):
            raise ControllerRefusal("rollback original deployment differs")
        if deployed["result"]["outcome"] != "succeeded":
            old = deployed["result"]["facts"]
            if (
                target.data["kind"] != "household-compose"
                or deployed["result"]["outcome"] != "failed"
                or old.get("execution_terminal") is not True
                or old.get("deployment_completed") is not False
            ):
                raise ControllerRefusal("rollback lacks exact closed household original")
            prefix, digest = _closed_stop_prefix(
                target,
                built["image"],
                built["source_revision"],
                deployed["action_id"],
                old.get("closed_stop_prefix_digest"),
            )
            if old.get("closed_stop_prefix") != prefix:
                raise ControllerRefusal("rollback failed prefix differs")
    else:
        qualified = mechanics._chain("qualify", "qualification_receipt")
        if qualified.get("frozen_suites_passed") is not True or built.get(
            "candidate_inventory_digest"
        ) != qualified.get("candidate_inventory_digest"):
            raise ControllerRefusal("deployment inspection qualification differs")
    directory = mechanics.root / "deployment-mechanics" / mechanics.context.plan.action_id
    if not (directory / "intent.json").exists():
        return _pending("original_deployment_intent_missing")
    intent = read_json(directory / "intent.json")
    predecessor = mechanics.policy.data["target"]["predecessor_image"]
    if rollback:
        if (
            set(intent) != {"image", "failed_image"}
            or intent.get("image") != predecessor
            or intent.get("failed_image") != built["image"]
        ):
            raise ControllerRefusal("rollback intent differs")
        image, source = predecessor, target.data["predecessor"]["source_revision"]
    else:
        if (
            set(intent)
            != {
                "schema",
                "action_id",
                "candidate_image",
                "predecessor_image",
                "source_revision",
                "qualification_sha256",
                "rollback_sha256",
            }
            or intent.get("schema") != "marginalia.remediation-deployment-intent/v1"
            or intent.get("action_id") != mechanics.context.plan.action_id
            or intent.get("candidate_image") != built["image"]
            or intent.get("source_revision") != built["source_revision"]
            or intent.get("predecessor_image") != predecessor
            or intent.get("qualification_sha256")
            != sha(canonical({"passed": qualified["frozen_suites_passed"]}))
            or intent.get("rollback_sha256") != sha(canonical({"verified": True}))
        ):
            raise ControllerRefusal("deployment intent differs")
        image, source = built["image"], built["source_revision"]
    try:
        current = target.inspect()
    except (ControllerRefusal, OSError, ValueError):
        current = {}
    if (
        current.get("image") != image
        or current.get("source_revision") != source
        or current.get("ready") is not True
    ):
        if not rollback and target.data["kind"] == "household-compose":
            try:
                prefix, digest = _closed_stop_prefix(
                    target, image, source, mechanics.context.plan.action_id
                )
            except (ControllerRefusal, OSError, ValueError, AttributeError, KeyError, TypeError):
                return _pending("original_household_deployment_effect_unproved")
            return "failure", {
                **built,
                "execution_terminal": True,
                "deployment_completed": False,
                "target_id": target.data["id"],
                "predecessor_image": predecessor,
                "closed_stop_prefix": prefix,
                "closed_stop_prefix_digest": digest,
            }
        if not rollback:
            # Closure was checked before role inspection. Absence of an intent
            # is meaningful only in retained protected custody on the same boot;
            # host power loss has a different durability reconciliation boundary.
            execution = read_json(mechanics.action_root / "executor-process.json")
            if (
                execution.get("boot_id")
                != Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            ):
                return _pending("pre_effect_host_boot_differs")
            proof = target.inspect_pre_effect_refusal(image, source)
            if (
                proof["target_id"] != mechanics.policy.data["target"]["id"]
                or proof["image"] != predecessor
                or proof["source_revision"]
                != mechanics.policy.data["repository"]["baseline_revision"]
            ):
                raise ControllerRefusal("pre-effect target or predecessor binding differs")
            return "failure", {
                **built,
                "execution_terminal": True,
                "pre_effect_refusal_verified": True,
                "target_id": proof["target_id"],
                "predecessor_image": predecessor,
                "predecessor_source_revision": proof["source_revision"],
                "proof_digest": "sha256:" + sha(canonical(proof)),
                "proof": proof,
            }
        return _pending("original_deployment_effect_unproved")
    household_proof = None
    if target.data.get("kind") == "household-compose":
        try:
            household_proof = target.inspect_household_replacement(
                image, source, mechanics.context.plan.action_id
            )
        except (ControllerRefusal, OSError, ValueError, AttributeError, KeyError, TypeError):
            return _pending("original_household_up_unproved")
        if (
            household_proof.get("execution_terminal") is not True
            or household_proof.get("deployment_completed") is not True
        ):
            return _pending("original_household_up_unproved")
    facts = {
        **built,
        "execution_terminal": True,
        "target_id": target.data["id"],
        "predecessor_image": predecessor,
    }
    if household_proof is not None:
        facts.update(
            deployment_completed=True,
            household_up_proof=household_proof,
            household_up_proof_digest="sha256:" + sha(canonical(household_proof)),
        )
    if rollback:
        facts.update(rollback_image=predecessor, rollback_verified=True)
    return "success", facts


def inspect_pipeline(mechanics):
    """Observe one original role; successful inspection grants no next effect."""
    try:
        if mechanics.local_execution_closed() is not True:
            return _pending("original_local_execution_unproved")
        role = mechanics.context.plan.action_kind
        if role == "reproduce":
            result = _test(mechanics, mechanics.baseline, None, "reproducer")
            if result["status"] not in {"passed", "failed"}:
                return _pending("original_reproducer_execution_unproved")
            reproduced = result["status"] == "failed"
            return "success", {
                "execution_terminal": True,
                "baseline_reproduced": reproduced,
                "classification": "REPRODUCED" if reproduced else "NOT_REPRODUCED",
                "fixed_reproducer_digest": "sha256:" + sha(canonical_reproducer()),
                "source_sha256": result["source_sha256"],
                "receipt_sha256": result["receipt_sha256"],
            }
        if role == "agent":
            return _agent(mechanics)
        if role == "qualify":
            before = mechanics._chain("agent", "agent_receipt")
            _coded_candidate(mechanics, before)
            result = _test(mechanics, mechanics.candidate, None, "qualification")
            if result["status"] not in {"passed", "failed"}:
                return _pending("original_qualification_execution_unproved")
            return ("success" if result["passed"] else "failure"), {
                **before,
                "execution_terminal": True,
                "regression_passed": True,
                "frozen_suites_passed": result["passed"],
                "qualification_receipt_digest": "sha256:" + result["receipt_sha256"],
            }
        if role == "build":
            qualified = mechanics._chain("qualify", "qualification_receipt")
            _coded_candidate(mechanics, qualified)
            if qualified.get("frozen_suites_passed") is not True:
                raise ControllerRefusal("build inspection lacks qualification")
            if not (mechanics.action_root / "build-intent.json").exists():
                return _pending("original_build_intent_missing")
            return mechanics._inspect_build()
        if role == "deploy":
            return _deployment(mechanics, False)
        if role == "verify":
            return _verify(mechanics)
        if role == "rollback":
            return _deployment(mechanics, True)
        raise ControllerRefusal("inspection role not installed")
    except (
        ControllerRefusal,
        RemediationRefusal,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        return _pending("original_observation_refused_or_missing")


def _closed_stop_prefix(target, image, source, action_id, expected_digest=None):
    """Typed lower proof only. Error prose or stopped flags supply no closure."""
    proof = target.inspect_closed_transition(image, source, action_id, expected_digest)
    base = {
        "schema",
        "action_id",
        "image",
        "source_revision",
        "target_id",
        "target_profile_digest",
        "up_intent_absent",
        "all_original_services_retired",
        "native_execution_terminal",
        "execution_terminal",
    }
    schemas = {
        "marginalia.household-closed-stop-prefix/v1": {"replacement_proof_digest"},
        "marginalia.household-closed-stop-prefix/v2": {
            "retirement_proof_digest",
            "native_inventory_sha256",
            "original_operation_digest",
            "preparation_complete",
        },
    }
    schema = proof.get("schema") if isinstance(proof, dict) else None
    if (
        schema not in schemas
        or set(proof) != base | schemas[schema]
        or proof["action_id"] != action_id
        or proof["image"] != image
        or proof["source_revision"] != source
        or proof["target_id"] != target.data["id"]
        or proof["target_profile_digest"] != target.digest
        or any(
            proof[k] is not True
            for k in (
                "up_intent_absent",
                "all_original_services_retired",
                "native_execution_terminal",
                "execution_terminal",
            )
        )
    ):
        raise ControllerRefusal("original stopped-prefix correspondence differs")
    keys = (
        {"replacement_proof_digest"}
        if schema.endswith("/v1")
        else {
            "retirement_proof_digest",
            "native_inventory_sha256",
            "original_operation_digest",
        }
    )
    if any(not re.fullmatch(r"sha256:[0-9a-f]{64}", str(proof[k])) for k in keys) or (
        schema.endswith("/v2") and proof["preparation_complete"] is not False
    ):
        raise ControllerRefusal("original stopped-prefix proof classification differs")
    digest = "sha256:" + sha(canonical(proof))
    if expected_digest is not None and expected_digest != digest:
        raise ControllerRefusal("original stopped-prefix receipt digest differs")
    return proof, digest
