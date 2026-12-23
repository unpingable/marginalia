# SPDX-License-Identifier: Apache-2.0
"""Job-scoped transport through the shipped C1/Docket state machine.

This module observes the native program counter. It does not own residuals,
spending, owner leases, deployment slots, or an alternate campaign state machine.
The operator installs the four remediation adapter executables and explicitly
reuses the enrolled issuer key; no credentials are created here.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

from gov_webui.writer_placement import reject_captured_paths

from gov_webui.generation_worker import GovernedGeneration, WorkerConfig, ring_ed25519_public_key
from gov_webui.remediation_boundaries import (
    OBSERVATION_BASIS_TYPE,
    OBSERVATION_RESOLVER_ID,
    PLAN_SCHEMA,
    STANDING_RESOLVER_ID,
    RemediationActionPlan,
    RemediationRefusal,
    RemediationRuntimeConfig,
    read_json,
)

ISSUER_PRINCIPAL = "marginalia-remediation-worker"
ISSUER_KEY_ID = "marginalia-remediation-ag-issuer-v1"


class GovernedRemediation(GovernedGeneration):
    """Reuse bounded command transport, never generation preparation/authority."""

    native_writer_protocol = False  # Separate remediation protocol remains a Task 5D blocker.

    def __init__(
        self,
        transport: WorkerConfig,
        runtime: RemediationRuntimeConfig,
        state_root: Path,
        *,
        retry_limit: int = 0,
        probe_limit: int = 3,
        escalation_limit: int = 1,
    ):
        reject_captured_paths(state_root)
        if not state_root.is_absolute():
            raise RemediationRefusal("remediation state root must be absolute")
        limits = (retry_limit, probe_limit, escalation_limit)
        if any(type(n) is not int or not 0 <= n <= 64 for n in limits):
            raise RemediationRefusal("invalid operator-installed C1 budget")
        self.config = transport
        self.runtime = runtime
        self.root = state_root / "jobs" / runtime.job_id / "c1"
        if runtime.executor_journal.parent != self.root.parent:
            raise RemediationRefusal("native transport and journal job roots differ")
        self.config_dir = self.root / "config"
        self.state_dir = self.root / "state"
        self.logs_dir = self.root / "commands"
        self.database = self.state_dir / "campaign.sqlite"
        self.runtime_profile = self.config_dir / "runtime-profile.json"
        self.docket_state = self.state_dir / "docket"
        self.budget = dict(zip(("retry_limit", "probe_limit", "escalation_limit"), limits))
        self._sequence = self._last_command_sequence()
        self.plan: RemediationActionPlan | None = None

    def _trust_config(self):
        public = ring_ed25519_public_key(self.config.issuer_key.read_bytes())
        return {
            "issuers": [
                {
                    "issuer_principal": ISSUER_PRINCIPAL,
                    "key_id": ISSUER_KEY_ID,
                    "public_key": base64.urlsafe_b64encode(public).rstrip(b"=").decode("ascii"),
                }
            ]
        }

    def prepare(self, plan: RemediationActionPlan) -> None:
        self.runtime.validate_plan(plan)
        self.runtime.descriptor(plan)
        for path in (
            self.config.ag_loopctl,
            self.config.docket,
            self.config.observation_resolver,
            self.config.standing_resolver,
            self.config.docket_standing_resolver,
            self.config.executor,
            self.config.issuer_key,
        ):
            if not path.is_absolute() or not path.is_file():
                raise RemediationRefusal("operator-installed transport file missing")
        for directory in (self.config_dir, self.state_dir, self.logs_dir, self.docket_state):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.plan = plan
        self._inspection_only = False
        action_dir = self.config_dir / "actions" / plan.action_id
        action_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        plan_path = action_dir / "plan.json"
        self.executor_config_path = action_dir / "executor-config.json"
        self.proposal_path = action_dir / "proposal.json"
        self.dispatch_started = action_dir / "dispatch-command-started"
        self._write_exact(plan_path, plan.data)
        self._write_exact(
            self.executor_config_path, {**self.runtime.data, "action_plan": str(plan_path)}
        )
        self._write_exact(
            self.proposal_path,
            {
                "observation": plan.identity,
                "proposal": plan.proposal,
                "class": self._proposal_class(plan),
            },
        )
        catalog = {
            "schema": "ag.governed-loop.exact-work-catalog/v2",
            "entries": {
                PLAN_SCHEMA: {
                    "work_schema": PLAN_SCHEMA,
                    "subject": plan.subject,
                    "scope": plan.scope,
                    "observation_basis": {
                        "kind": "typed_basis",
                        "requirement": {
                            "schema": "ag.governed-loop.typed-observation-basis/v1",
                            "basis_type": OBSERVATION_BASIS_TYPE,
                            "basis_identity": plan.admission_digest,
                        },
                    },
                }
            },
        }
        self._write_exact(self.config_dir / "catalog.json", catalog)
        self._write_exact(self.config_dir / "docket-trust.json", self._trust_config())
        enrollment = {
            "schema": "ag.governed-loop.runtime-profile-enrollment/v1",
            "profile_label": "marginalia-remediation-" + plan.job_id,
            "observation_resolver": str(self.config.observation_resolver),
            "observation_resolver_id": OBSERVATION_RESOLVER_ID,
            "standing_resolver": str(self.config.standing_resolver),
            "standing_resolver_id": STANDING_RESOLVER_ID,
            "max_standing_ttl_ms": 30_000,
            "exact_work_catalog": str(self.config_dir / "catalog.json"),
            "controlling_review": None,
            "docket": {
                "schema": "ag.governed-loop.docket-root-enrollment/v1",
                "docket_program": str(self.config.docket),
                "state_directory": str(self.docket_state),
                "trust_config": str(self.config_dir / "docket-trust.json"),
                "standing_resolver": str(self.config.docket_standing_resolver),
                "executor_adapter": str(self.config.executor),
                "issuer_principal": ISSUER_PRINCIPAL,
                "issuer_key_id": ISSUER_KEY_ID,
                "issuer_key": str(self.config.issuer_key),
            },
            "human_verifier": None,
        }
        enrollment_path = self.config_dir / "runtime-profile-enrollment.json"
        self._write_exact(enrollment_path, enrollment)
        genesis_path = self.config_dir / "genesis.json"
        if not genesis_path.exists():
            self._write_exact(
                genesis_path,
                {
                    "campaign": plan.campaign,
                    "occurrence": plan.occurrence,
                    "program": plan.program,
                    "expected_ag_work": plan.identity,
                    "residuals": [],
                    "budget": {
                        **self.budget,
                        "retries_used": 0,
                        "probes_used": 0,
                        "escalations_used": 0,
                    },
                },
            )
        else:
            genesis = read_json(genesis_path)
            expected_budget = {
                **self.budget,
                "retries_used": 0,
                "probes_used": 0,
                "escalations_used": 0,
            }
            if (
                set(genesis)
                != {"campaign", "occurrence", "program", "expected_ag_work", "residuals", "budget"}
                or genesis["campaign"] != plan.campaign
                or genesis["program"] != plan.program
                or genesis["residuals"] != []
                or genesis["budget"] != expected_budget
            ):
                raise RemediationRefusal("existing native genesis differs from enrolled job")
            # Original genesis remains bound to its exact retained registry action.
            origins = [
                RemediationActionPlan.from_dict(row["descriptor"]["plan"])
                for row in self.runtime.store().actions(plan.job_id)
            ]
            if not any(
                p.identity == genesis["expected_ag_work"] and p.occurrence == genesis["occurrence"]
                for p in origins
            ):
                raise RemediationRefusal("native genesis has no exact retained original action")
        if not self.runtime_profile.exists():
            self._run(
                "seal-runtime-profile",
                "--enrollment",
                str(enrollment_path),
                "--output",
                str(self.runtime_profile),
            )
        else:
            self._run("verify-runtime-profile", "--runtime-profile", str(self.runtime_profile))
        if not self.database.exists():
            self._run(
                "init",
                "--database",
                str(self.database),
                "--genesis",
                str(genesis_path),
                "--runtime-profile",
                str(self.runtime_profile),
            )
        inspection = self._run("inspect", "--database", str(self.database))
        meta = self._meta(inspection)
        if meta["key"] != {"campaign": plan.campaign, "occurrence": plan.occurrence}:
            if (
                meta["key"].get("campaign") != plan.campaign
                or self._program_counter(inspection) != "settled_observation_required"
            ):
                raise RemediationRefusal("previous native occurrence has not settled")
            continuation = action_dir / "continuation.json"
            # No residual or budget fields: native C1 owns carry-forward.
            self._write_exact(
                continuation, {"occurrence": plan.occurrence, "expected_ag_work": plan.identity}
            )
            self._run("continue", "--database", str(self.database), "--input", str(continuation))
            inspection = self._run("inspect", "--database", str(self.database))
            meta = self._meta(inspection)
        if (
            meta["key"] != {"campaign": plan.campaign, "occurrence": plan.occurrence}
            or meta["program"] != plan.program
            or meta["expected_work"] != plan.identity
        ):
            raise RemediationRefusal("native occurrence is not the exact prepared action")

    def _proposal_class(self, plan: RemediationActionPlan) -> str:
        genesis = self.config_dir / "genesis.json"
        if not genesis.exists():
            return "initial"
        origin = read_json(genesis)
        return "initial" if origin.get("expected_ag_work") == plan.identity else "successor"

    def prepare_inspection(self, plan: RemediationActionPlan) -> None:
        """Bind existing custody after owner loss without creating execution."""
        self.runtime.validate_plan(plan, current=False)
        self.runtime.descriptor(plan)
        action_dir = self.config_dir / "actions" / plan.action_id
        self.executor_config_path = action_dir / "executor-config.json"
        self.proposal_path = action_dir / "proposal.json"
        self.dispatch_started = action_dir / "dispatch-command-started"
        expected_config = {**self.runtime.data, "action_plan": str(action_dir / "plan.json")}
        if (
            read_json(action_dir / "plan.json") != plan.data
            or read_json(self.executor_config_path) != expected_config
            or read_json(self.proposal_path)
            != {
                "observation": plan.identity,
                "proposal": plan.proposal,
                "class": self._proposal_class(plan),
            }
        ):
            raise RemediationRefusal("inspection config differs from retained exact action")
        for path in (
            self.database,
            self.runtime_profile,
            self.config_dir / "catalog.json",
            self.config_dir / "docket-trust.json",
            self.config_dir / "genesis.json",
        ):
            if not path.is_file() or path.is_symlink():
                raise RemediationRefusal("inspection requires existing native custody")
        if read_json(self.config_dir / "docket-trust.json") != self._trust_config():
            raise RemediationRefusal("inspection issuer enrollment differs")
        catalog = read_json(self.config_dir / "catalog.json")
        entries = catalog.get("entries", {})
        entry = entries.get(PLAN_SCHEMA, {})
        basis = entry.get("observation_basis", {}).get("requirement", {})
        if (
            set(entries) != {PLAN_SCHEMA}
            or entry.get("subject") != plan.subject
            or entry.get("scope") != plan.scope
            or basis
            != {
                "schema": "ag.governed-loop.typed-observation-basis/v1",
                "basis_type": OBSERVATION_BASIS_TYPE,
                "basis_identity": plan.admission_digest,
            }
        ):
            raise RemediationRefusal("inspection catalog is outside the retained admission")
        self._run("verify-runtime-profile", "--runtime-profile", str(self.runtime_profile))
        self.plan = plan
        self._inspection_only = True

    def recover(self) -> str:
        """Observe exact native custody. Never authorize or dispatch work."""
        if self.plan is None:
            raise RemediationRefusal("bind exact retained action before recovery")
        inspection = self._run("inspect", "--database", str(self.database))
        meta = self._meta(inspection)
        if (
            meta["key"] != {"campaign": self.plan.campaign, "occurrence": self.plan.occurrence}
            or meta["expected_work"] != self.plan.identity
            or meta["program"] != self.plan.program
        ):
            raise RemediationRefusal("recovery crossed an exact native occurrence")
        counter = self._program_counter(inspection)
        if counter in {"authorization_consumed", "dispatched", "reconciliation_required"}:
            self._run("recover", "--database", str(self.database), *self._docket_arguments())
            return self._program_counter(self._run("inspect", "--database", str(self.database)))
        return counter

    @staticmethod
    def _meta(inspection: dict[str, Any]):
        # Native enum variants nest the same exact OccurrenceMeta in proposals,
        # admitted proposals and dispatches. Refuse missing or ambiguous records.
        state = inspection.get("current", {}).get("state")
        if not isinstance(state, dict) or len(state) != 1:
            raise RemediationRefusal("native inspection has no exact current state")
        found = []

        def visit(value):
            if isinstance(value, dict):
                if "meta" in value:
                    found.append(value["meta"])
                for key, child in value.items():
                    if key != "meta":
                        visit(child)
            elif isinstance(value, list):
                for child in value:
                    visit(child)

        visit(state)
        if len(found) != 1 or not isinstance(found[0], dict):
            raise RemediationRefusal("native inspection has ambiguous occurrence coordinates")
        meta = found[0]
        if (
            not isinstance(meta.get("key"), dict)
            or set(meta["key"]) != {"campaign", "occurrence"}
            or not {"program", "expected_work"} <= set(meta)
        ):
            raise RemediationRefusal("native coordinates are incomplete")
        return meta

    def _gate_arguments(self):
        return (
            "--catalog",
            str(self.config_dir / "catalog.json"),
            "--observation-resolver",
            str(self.config.observation_resolver),
            "--expected-observation-resolver-id",
            OBSERVATION_RESOLVER_ID,
            "--standing-resolver",
            str(self.config.standing_resolver),
            "--expected-standing-resolver-id",
            STANDING_RESOLVER_ID,
            "--max-standing-ttl-ms",
            "30000",
        )

    def _docket_arguments(self):
        return (
            "--docket",
            str(self.config.docket),
            "--docket-state",
            str(self.docket_state),
            "--docket-trust",
            str(self.config_dir / "docket-trust.json"),
            "--docket-standing-resolver",
            str(self.config.docket_standing_resolver),
            "--executor",
            str(self.config.executor),
            "--executor-config",
            str(self.executor_config_path),
            "--issuer-principal",
            ISSUER_PRINCIPAL,
            "--issuer-key-id",
            ISSUER_KEY_ID,
            "--issuer-key",
            str(self.config.issuer_key),
        )

    def drive(self) -> str:
        if self.plan is None or getattr(self, "_inspection_only", False):
            raise RemediationRefusal("prepare current effect authority before driving native state")
        # Bound Python supervision too; each individual command is already
        # supervised by the shipped process containment helper.
        for _ in range(32):
            inspection = self._run("inspect", "--database", str(self.database))
            meta = self._meta(inspection)
            if (
                meta["key"] != {"campaign": self.plan.campaign, "occurrence": self.plan.occurrence}
                or meta["expected_work"] != self.plan.identity
                or meta["program"] != self.plan.program
            ):
                raise RemediationRefusal("current native action changed")
            counter = self._program_counter(inspection)
            if counter == "observation_required":
                self._run(
                    "record-proposal",
                    "--database",
                    str(self.database),
                    "--input",
                    str(self.proposal_path),
                    "--observation-resolver",
                    str(self.config.observation_resolver),
                    "--expected-observation-resolver-id",
                    OBSERVATION_RESOLVER_ID,
                )
            elif counter == "proposal_recorded":
                self._run("require-standing", "--database", str(self.database))
            elif counter in {"standing_required", "admissible_pending_authorization"}:
                self._run(
                    "decide" if counter == "standing_required" else "authorize",
                    "--database",
                    str(self.database),
                    *self._gate_arguments(),
                )
            elif counter == "authorization_consumed":
                operation = "recover" if self.dispatch_started.exists() else "dispatch"
                if operation == "dispatch":
                    self._mark_dispatch_started()
                self._run(operation, "--database", str(self.database), *self._docket_arguments())
            elif counter == "dispatched":
                self._run("poll", "--database", str(self.database), *self._docket_arguments())
            elif counter == "reconciliation_required":
                self._run("recover", "--database", str(self.database), *self._docket_arguments())
                return counter
            elif counter in {"settled_observation_required", "halted", "completed"}:
                return counter
            else:
                raise RemediationRefusal("unsupported native program counter")
        raise RemediationRefusal("native transition supervision bound reached")
