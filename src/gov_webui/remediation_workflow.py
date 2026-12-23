# SPDX-License-Identifier: Apache-2.0
"""Incident workflow projection over exact independently authorized actions.

The action driver supplies C1/Docket authority and trusted mechanics. This module
does not invent a second spending law or accept model-authored test/deploy claims.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Callable

from gov_webui.remediation_policy import RemediationPolicy, canonical
from gov_webui.remediation_store import RemediationStore, RemediationConflict


@dataclass(frozen=True)
class WorkflowResult:
    job_id: str
    status: str
    human_review_required: bool


class RemediationWorkflow:
    def __init__(
        self,
        policy: RemediationPolicy,
        store: RemediationStore,
        *,
        execute_authorized_action: Callable,
        inspect_authorized_action: Callable,
        inspect_current_target: Callable,
    ):
        self.policy, self.store = policy, store
        # Constructor dependencies are fixed operator controllers. Reports and
        # model output never select these functions, policy or deployment target.
        self.execute_action = execute_authorized_action
        self.inspect_action = inspect_authorized_action
        self.inspect_current_target = inspect_current_target

    def submit(self, report_id: str, immutable_incident: bytes) -> dict:
        self.policy.validate_current()
        return self.store.register_incident(report_id, immutable_incident, self.policy.digest)

    def _settled(self, job_id: str, kind: str, bindings: dict | None = None) -> dict | None:
        actions = [a for a in self.store.actions(job_id) if a["kind"] == kind]
        if kind == "verify" and bindings and "deployment_action_id" in bindings:
            actions = [
                a
                for a in actions
                if a["descriptor"]["producer"].get("deployment_action_id")
                == bindings["deployment_action_id"]
                or (
                    a["result"]
                    and a["result"]["facts"].get("deployment_action_id")
                    == bindings["deployment_action_id"]
                )
            ]
        if not actions:
            return None
        # Different owner histories cannot silently choose an arbitrary result.
        # Failed attempts remain observable; the first implementation is one
        # bounded agent loop and one production mutation sequence per incident.
        if len(actions) != 1:
            raise RemediationConflict("alternate action histories require reconciliation")
        action = actions[0]
        if action["state"] != "TERMINAL":
            observed = self.inspect_action(action)
            if observed is None or observed.get("outcome") == "uncertain":
                return {"unresolved": True, "action_id": action["action_id"]}
            digest = hashlib.sha256(canonical(observed)).hexdigest()
            action = self.store.reconcile_action(
                action["action_id"], "reconcile-" + digest, observed
            )
        return {"action_id": action["action_id"], **action["result"]}

    def run(self, job_id: str, owner_id: str) -> WorkflowResult:
        # First reconcile old physical producers; lease expiry never authorizes
        # another execute. No owner claim succeeds with unresolved owed effects.
        for action in self.store.actions(job_id):
            if action["state"] != "TERMINAL":
                observed = self.inspect_action(action)
                if observed is None or observed.get("outcome") == "uncertain":
                    return WorkflowResult(job_id, "RECONCILIATION_REQUIRED", True)
                self.store.reconcile_action(
                    action["action_id"],
                    "reconcile-" + hashlib.sha256(canonical(observed)).hexdigest(),
                    observed,
                )
        current = self.store.snapshot(job_id)
        if current["status"] not in {"OPEN", "ACTIVE"}:
            return WorkflowResult(
                job_id, current["status"], current["status"] == "HUMAN_REVIEW_REQUIRED"
            )
        claimed = self.store.claim(job_id, owner_id, self.policy.data["budgets"]["lease_seconds"])
        generation = claimed["owner_generation"]

        def close(status):
            self.store.close_job(job_id, owner_id, generation, status)
            return WorkflowResult(job_id, status, status == "HUMAN_REVIEW_REQUIRED")

        def action(kind, bindings):
            existing = self._settled(job_id, kind, bindings)
            if existing is not None:
                return existing
            self.store.renew(
                job_id, owner_id, generation, self.policy.data["budgets"]["lease_seconds"]
            )
            # The driver constructs/persists the closed exact plan and producer
            # before asking C1 for authority. It returns only registry-accepted
            # trusted mechanics receipts, never a model success narrative.
            result = self.execute_action(kind, bindings, job_id, owner_id, generation)
            if not isinstance(result, dict) or set(result) != {
                "action_id",
                "outcome",
                "producer",
                "receipt_digest",
                "facts",
            }:
                raise RemediationConflict("action driver omitted exact trusted receipt")
            held = self.store.action(result["action_id"])
            if (
                held["job_id"] != job_id
                or held["kind"] != kind
                or held["result"] != {k: v for k, v in result.items() if k != "action_id"}
            ):
                raise RemediationConflict("action result differs from durable authorized effect")
            return result

        def uncertain(result):
            return result.get("unresolved") or result.get("outcome") == "uncertain"

        reproduced = action("reproduce", {"invariant": "ordinary_complete_response_is_authored"})
        if uncertain(reproduced):
            return WorkflowResult(job_id, "RECONCILIATION_REQUIRED", True)
        facts = reproduced["facts"]
        if facts.get("classification") == "EXTERNAL_PROVIDER_FAILURE":
            return close("EXTERNAL_FAILURE")
        if facts.get("classification") == "EXPECTED_BEHAVIOR":
            return close("EXPECTED_BEHAVIOR")
        if facts.get("classification") == "NOT_REPRODUCED":
            return close("NOT_REPRODUCED")
        if reproduced["outcome"] != "succeeded" or facts.get("baseline_reproduced") is not True:
            return close("INDETERMINATE")
        coded = action("agent", {"reproduction_receipt": reproduced["receipt_digest"]})
        if uncertain(coded):
            return WorkflowResult(job_id, "RECONCILIATION_REQUIRED", True)
        if coded["facts"].get("classification") == "EXTERNAL_PROVIDER_FAILURE":
            return close("EXTERNAL_FAILURE")
        if coded["facts"].get("human_review_required") is True:
            return close("HUMAN_REVIEW_REQUIRED")
        if (
            coded["outcome"] != "succeeded"
            or coded["facts"].get("new_regression_witness") is not True
            or coded["facts"].get("baseline_witness_failed") is not True
            or any(
                not isinstance(coded["facts"].get(k), str)
                or re.fullmatch(r"sha256:[0-9a-f]{64}", coded["facts"][k]) is None
                for k in ("witness_digest", "candidate_inventory_digest")
            )
        ):
            return close("REPAIR_FAILED")
        qualified = action("qualify", {"agent_receipt": coded["receipt_digest"]})
        if uncertain(qualified):
            return WorkflowResult(job_id, "RECONCILIATION_REQUIRED", True)
        if (
            qualified["outcome"] != "succeeded"
            or any(
                qualified["facts"].get(k) is not True
                for k in ("frozen_suites_passed", "regression_passed", "baseline_witness_failed")
            )
            or any(
                qualified["facts"].get(k) != coded["facts"].get(k)
                for k in ("witness_digest", "candidate_inventory_digest")
            )
        ):
            return close("REPAIR_FAILED")
        built = action("build", {"qualification_receipt": qualified["receipt_digest"]})
        if uncertain(built):
            return WorkflowResult(job_id, "RECONCILIATION_REQUIRED", True)
        if (
            built["outcome"] != "succeeded"
            or built["facts"].get("candidate_inventory_digest")
            != qualified["facts"].get("candidate_inventory_digest")
            or not isinstance(built["facts"].get("image"), str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", built["facts"]["image"]) is None
            or not isinstance(built["facts"].get("source_revision"), str)
            or re.fullmatch(r"[0-9a-f]{40}", built["facts"]["source_revision"]) is None
        ):
            return close("REPAIR_FAILED")
        deployed = action(
            "deploy",
            {
                "build_receipt": built["receipt_digest"],
                "qualification_receipt": qualified["receipt_digest"],
            },
        )
        if uncertain(deployed):
            return WorkflowResult(job_id, "RECONCILIATION_REQUIRED", True)
        if (
            deployed["outcome"] == "failed"
            and deployed["facts"].get("pre_effect_refusal_verified") is True
        ):
            self.store.release_pre_effect_deployment_slot(
                job_id,
                owner_id,
                generation,
                deployed["action_id"],
                target_id=self.policy.data["target"]["id"],
                predecessor_image=self.policy.data["target"]["predecessor_image"],
                predecessor_source_revision=self.policy.data["repository"]["baseline_revision"],
            )
            return close("REPAIR_FAILED")
        # Partial/failed deployment still owns the slot. The independent verifier
        # observes exact target identity before it selects safe rollback.
        verified = action(
            "verify",
            {
                "deployment_action_id": deployed["action_id"],
                "deployment_receipt": deployed["receipt_digest"],
            },
        )
        if uncertain(verified):
            return WorkflowResult(job_id, "RECONCILIATION_REQUIRED", True)
        if verified["outcome"] == "succeeded" and all(
            verified["facts"].get("verification", {}).get(k) is True
            for k in (
                "identity_matches",
                "ready",
                "reproducer_passed",
                "unrelated_project_passed",
                "history_preserved",
                "input_preserved",
            )
        ):
            if self.inspect_current_target(verified["facts"]) is not True:
                return WorkflowResult(job_id, "RECONCILIATION_REQUIRED", True)
            self.store.release_deployment_slot(
                job_id, owner_id, generation, deployed["action_id"], verified["action_id"]
            )
            return close("REPAIRED_AND_VERIFIED")
        rolled = action(
            "rollback",
            {
                "deployment_action_id": deployed["action_id"],
                "failed_verification_receipt": verified["receipt_digest"],
            },
        )
        if uncertain(rolled):
            return WorkflowResult(job_id, "RECONCILIATION_REQUIRED", True)
        # Rollback verification is a new C1 occurrence, not reusing the failed
        # candidate verification. The driver owns this exact suffix selection.
        checked = action(
            "verify",
            {
                "deployment_action_id": rolled["action_id"],
                "rollback_receipt": rolled["receipt_digest"],
            },
        )
        if uncertain(checked) or checked["outcome"] != "succeeded":
            return WorkflowResult(job_id, "RECONCILIATION_REQUIRED", True)
        if self.inspect_current_target(checked["facts"]) is not True:
            return WorkflowResult(job_id, "RECONCILIATION_REQUIRED", True)
        self.store.release_deployment_slot(
            job_id, owner_id, generation, rolled["action_id"], checked["action_id"]
        )
        return close("DEPLOYMENT_FAILED_ROLLED_BACK")


def operator_view(store: RemediationStore) -> dict:
    """Small diagnostic projection; no original testimony, logs or credentials."""
    rows = []
    for job in store.jobs():
        actions = store.actions(job["job_id"])
        unresolved = any(a["state"] != "TERMINAL" for a in actions)

        def stage(kind):
            return [
                {
                    "action_id": a["action_id"],
                    "state": a["state"],
                    "outcome": a["result"]["outcome"] if a["result"] else None,
                    "receipt_digest": a["result_digest"],
                }
                for a in actions
                if a["kind"] == kind
            ]

        def held(kind):
            return [a["result"]["facts"] for a in actions if a["kind"] == kind and a["result"]]

        reproduction = held("reproduce")
        builds = held("build")
        exhausted = job["status"] == "OPEN" and job["attempts"] >= store.max_attempts
        rows.append(
            {
                "job_id": job["job_id"],
                "status": job["status"],
                "owner": job["owner_id"],
                "owner_generation": job["owner_generation"],
                "user_requests": [
                    e["facts"]
                    for e in store.events(job["job_id"])
                    if e["kind"] == "user_repair_requested"
                ],
                "upstream_reconciliation": [
                    {**e["facts"], "repair_verified": job["status"] == "REPAIRED_AND_VERIFIED"}
                    for e in store.events(job["job_id"])
                    if e["kind"] == "source_reconciliation_prepared"
                ],
                "owner_lease_active": job["owner_id"] is not None
                and job["lease_until"] > store.clock(),
                "attempt_budget_exhausted": exhausted,
                "reproduction_verdict": reproduction[-1].get("classification")
                if reproduction
                else None,
                "repair_commit": builds[-1].get("source_revision") if builds else None,
                "qualification": stage("qualify"),
                "deployment": stage("deploy"),
                "verification": stage("verify"),
                "rollback": stage("rollback"),
                "reconciliation_required": unresolved,
                "human_review_required": job["status"] == "HUMAN_REVIEW_REQUIRED"
                or unresolved
                or exhausted,
                "stages": [
                    {
                        "kind": a["kind"],
                        "state": a["state"],
                        "outcome": a["result"]["outcome"] if a["result"] else None,
                        "receipt_digest": a["result_digest"],
                    }
                    for a in actions
                ],
            }
        )
    return {
        "schema": "marginalia.remediation-operator-view/v1",
        "jobs": rows,
        "deployment_slot": store.deployment_slot(),
    }
