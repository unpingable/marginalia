# SPDX-License-Identifier: Apache-2.0
"""Trusted job driver joining registry intent, exact C1 and fixed mechanics.

Only operator-installed profiles choose paths and transports. The workflow
passes receipt bindings, never model-authored execution/profile selectors.
"""

from __future__ import annotations

import hashlib
import fcntl
import stat
import threading
import json
import os
import sqlite3
import subprocess
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path

from gov_webui.writer_placement import reject_captured_paths

from gov_webui.generation_worker import GovernedGeneration, WorkerConfig, _stop_command_group
from gov_webui.remediation_boundaries import (
    ACTION_KINDS,
    DETAIL_SCHEMA,
    PLAN_SCHEMA,
    RemediationActionPlan,
    RemediationRefusal,
    RemediationRuntimeConfig,
    canonical,
    json_digest,
    read_json,
    remediation_scope,
    remediation_subject,
    require_digest,
    strict_json,
)
from gov_webui.remediation_governed import GovernedRemediation

PROFILE_SCHEMA = "marginalia.remediation-operator-job-profile/v1"
DESCRIPTOR_SCHEMA = "marginalia.remediation-mechanics-descriptor/v1"
PRODUCER_SCHEMA = "marginalia.remediation-producer/v1"
TRANSPORT_FILES = {
    "ag_loopctl",
    "docket",
    "observation_resolver",
    "standing_resolver",
    "docket_standing_resolver",
    "executor",
}


class RemediationActionDriver:
    def __init__(self, policy, store, state_root: Path):
        reject_captured_paths(state_root)
        self.policy, self.store, self.state_root = policy, store, Path(state_root)
        self._job_locks, self._locks_guard = {}, threading.Lock()
        if not self.state_root.is_absolute() or ".." in self.state_root.parts:
            raise RemediationRefusal("driver state root is not operator-installed")
        for field in ("repository", "reference"):
            if self.state_root.resolve().is_relative_to(Path(policy.data[field]["path"]).resolve()):
                raise RemediationRefusal("driver authority state overlaps candidate source")
        budgets = policy.data["budgets"]
        for key in ("max_attempts", "max_actions", "max_event_bytes", "max_incident_bytes"):
            if getattr(store, key) != budgets[key]:
                raise RemediationRefusal("driver registry limits differ from policy")
        if not 1 <= budgets["max_runtime_seconds"] <= budgets["lease_seconds"] <= 86400:
            raise RemediationRefusal("policy lease cannot contain the bounded action duration")

    @contextmanager
    def _job_owner(self, job_id):
        # Registry lookup precedes use of a caller-provided pathname component.
        self.store.snapshot(job_id)
        with self._locks_guard:
            state = self._job_locks.setdefault(job_id, {"lock": threading.RLock(), "fd": None})
        if not state["lock"].acquire(blocking=False):
            raise RemediationRefusal("another controller owns this job driver")
        outer = state["fd"] is None
        try:
            if outer:
                root = self.state_root / "jobs" / job_id
                read_json(root / "operator-job-profile.json")
                fd = os.open(
                    root / ".driver.lock",
                    os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                )
                try:
                    metadata = os.fstat(fd)
                    if (
                        not stat.S_ISREG(metadata.st_mode)
                        or metadata.st_nlink != 1
                        or metadata.st_uid not in {0, os.getuid()}
                        or metadata.st_mode & 0o077
                    ):
                        raise RemediationRefusal("driver ownership file is not operator-installed")
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError as exc:
                        raise RemediationRefusal("another controller owns this job driver") from exc
                    state["fd"] = fd
                except BaseException:
                    os.close(fd)
                    raise
            yield
        finally:
            if outer and state["fd"] is not None:
                os.close(state["fd"])
                state["fd"] = None
            state["lock"].release()

    def _profile(self, job_id):
        job = self.store.snapshot(job_id)
        if job["policy_digest"] != self.policy.digest:
            raise RemediationRefusal("job uses a different operator policy")
        root = self.state_root / "jobs" / job_id
        value = read_json(root / "operator-job-profile.json")
        fields = {
            "schema",
            "job_id",
            "runtime_config",
            "runtime_config_digest",
            "transport",
            "transport_sha256",
            "command_timeout_seconds",
            "native_budget",
            "pipeline_profile_path",
            "pipeline_profile_digest",
        }
        if (
            not isinstance(value, dict)
            or set(value) != fields
            or value["schema"] != PROFILE_SCHEMA
            or value["job_id"] != job_id
        ):
            raise RemediationRefusal("operator job profile is not the closed admitted shape")
        runtime = RemediationRuntimeConfig.from_file(Path(value["runtime_config"]))
        if (
            runtime.job_id != job_id
            or runtime.policy_digest != self.policy.digest
            or runtime.registry != self.store.path
            or runtime.action_plan is not None
            or runtime.executor_journal.parent != root
            or json_digest(runtime.data) != value["runtime_config_digest"]
        ):
            raise RemediationRefusal("operator job runtime namespace/digest differs")
        transport = value["transport"]
        hashes = value["transport_sha256"]
        if (
            not isinstance(transport, dict)
            or set(transport) != TRANSPORT_FILES | {"issuer_key"}
            or not isinstance(hashes, dict)
            or set(hashes) != TRANSPORT_FILES
        ):
            raise RemediationRefusal("operator transport has unknown selectors")
        for name, path in transport.items():
            p = Path(path)
            if not p.is_absolute() or p.is_symlink() or not p.is_file() or ".." in p.parts:
                raise RemediationRefusal("installed transport path differs")
            if name != "issuer_key":
                if require_digest(hashes[name], name) != "sha256:" + hashlib.sha256(
                    p.read_bytes()
                ).hexdigest() or not os.access(p, os.X_OK):
                    raise RemediationRefusal("installed executable differs from job enrollment")
        timeout = value["command_timeout_seconds"]
        if type(timeout) is not int or not 1 <= timeout <= min(
            3600, self.policy.data["budgets"]["max_runtime_seconds"]
        ):
            raise RemediationRefusal("native command bound exceeds action policy")
        native = value["native_budget"]
        if (
            not isinstance(native, dict)
            or set(native) != {"retry_limit", "probe_limit", "escalation_limit"}
            or any(type(n) is not int or not 0 <= n <= 64 for n in native.values())
        ):
            raise RemediationRefusal("native budget is not operator installed")
        pipeline_path = Path(value["pipeline_profile_path"])
        pipeline = read_json(pipeline_path)
        raw = pipeline_path.read_bytes()
        if strict_json(raw) != pipeline or "sha256:" + hashlib.sha256(
            raw
        ).hexdigest() != require_digest(value["pipeline_profile_digest"], "pipeline profile"):
            raise RemediationRefusal("pipeline profile raw-byte binding differs")
        if (
            not isinstance(pipeline, dict)
            or set(pipeline)
            != {
                "schema",
                "policy_path",
                "jobs_root",
                "runner_root",
                "suite_profiles",
                "provider",
                "build_parent_image",
                "target_profile_path",
                "target_profile_digest",
            }
            or pipeline.get("schema") != "marginalia.remediation-pipeline-profile/v1"
            or Path(pipeline.get("policy_path", "")) != runtime.policy
            or Path(pipeline.get("jobs_root", "")) != self.state_root / "jobs"
            or pipeline.get("target_profile_digest") != runtime.target_profile_digest
        ):
            raise RemediationRefusal("pipeline job/policy/target differs from admission")
        wc = WorkerConfig(
            contexts_root=root / "unused-context-root",
            **{name: Path(path) for name, path in transport.items()},
            evidence_keyring=root / "unused-evidence-keyring",
            command_timeout_seconds=timeout,
        )
        return value, runtime, wc, pipeline

    def _governed(self, job_id):
        profile, runtime, transport, _ = self._profile(job_id)
        return GovernedRemediation(transport, runtime, self.state_root, **profile["native_budget"])

    @staticmethod
    def _bound_commands(governed, deadline):
        governed.action_deadline = deadline
        original_run = governed._run

        def bounded_run(*args):
            remaining = deadline - time.monotonic()
            if remaining < 1:
                raise RemediationRefusal("entire action sequence exhausted its policy deadline")
            governed.config = replace(
                governed.config,
                command_timeout_seconds=min(governed.config.command_timeout_seconds, remaining),
            )
            return original_run(*args)

        governed._run = bounded_run
        return governed

    def _plan(self, action):
        plan = RemediationActionPlan.from_dict(action["descriptor"]["plan"])
        if plan.action_id != action["action_id"] or plan.job_id != action["job_id"]:
            raise RemediationRefusal("retained action crossed the exact job namespace")
        return plan

    def _dispatch(self, runtime, plan):
        path = runtime.executor_journal
        if not path.exists():
            return None
        if path.is_symlink():
            raise RemediationRefusal("inspection journal pathname is indirect")
        with closing(sqlite3.connect("file:" + str(path) + "?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT * FROM remediation_dispatch WHERE action_id=? OR work=?",
                (plan.action_id, plan.identity),
            ).fetchall()
        if not rows:
            return None
        if (
            len(rows) != 1
            or rows[0]["action_id"] != plan.action_id
            or rows[0]["work"] != plan.identity
            or strict_json(rows[0]["plan_json"].encode()) != plan.data
        ):
            raise RemediationRefusal("inspection has ambiguous or substituted dispatch custody")
        from gov_webui.remediation_executor_cli import parse_dispatch

        return parse_dispatch(rows[0]["dispatch_json"].encode())

    def _inspect_executor(self, governed, dispatch):
        command = [str(governed.config.executor), "reconcile", str(governed.executor_config_path)]
        remaining = getattr(governed, "action_deadline", float("inf")) - time.monotonic()
        if remaining < 1:
            raise RemediationRefusal("entire action sequence exhausted its policy deadline")
        timeout = min(governed.config.command_timeout_seconds, remaining)
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout, stderr = process.communicate(
                canonical(dispatch.canonical_value()), timeout=timeout
            )
        except subprocess.TimeoutExpired as exc:
            _stop_command_group(process)
            raise RemediationRefusal(
                "fixed execution inspection exceeded its command bound"
            ) from exc
        observation = {
            "schema": "marginalia.remediation-driver-inspection/v1",
            "argv": command,
            "dispatch": dispatch.canonical_value(),
            "returncode": process.returncode,
            "stdout_sha256": "sha256:" + hashlib.sha256(stdout).hexdigest(),
            "stderr_sha256": "sha256:" + hashlib.sha256(stderr).hexdigest(),
        }
        directory = governed.root.parent / "driver-inspections"
        directory.mkdir(mode=0o700, exist_ok=True)
        GovernedGeneration._write_exact(
            directory / (json_digest(observation)[7:] + ".json"), observation
        )
        if process.returncode != 0:
            raise RemediationRefusal("fixed inspection refused; exact command digest retained")
        value = strict_json(stdout)
        if (
            not isinstance(value, dict)
            or set(value) != {"attempt", "marker", "receipt", "outcome"}
            or value["attempt"] != dispatch.attempt
            or value["marker"] != dispatch.marker
            or value["outcome"] not in {"success", "failure", "indeterminate"}
        ):
            raise RemediationRefusal("inspection outcome substituted transport identity")
        require_digest(value["receipt"], "inspection receipt")
        return value

    def _physical_receipt(self, governed, action, dispatch, outcome):
        receipts = governed.root.parent / "executor-receipts"
        if not receipts.is_dir():
            return None
        matches = []
        for path in receipts.glob("*.json"):
            value = read_json(path)
            if value.get("schema") != "marginalia.remediation-executor-receipt/v1":
                continue
            if (
                value.get("plan") != governed.plan.identity
                or value.get("dispatch") != dispatch.canonical_value()
                or value.get("transport") != outcome
            ):
                continue
            mechanics = value["mechanics"]
            if (
                set(value) != {"schema", "plan", "dispatch", "transport", "mechanics"}
                or not isinstance(mechanics, dict)
                or set(mechanics) != {"outcome", "receipt_digest", "producer", "facts"}
                or mechanics["outcome"] != outcome["outcome"]
                or mechanics["receipt_digest"] != outcome["receipt"]
                or not isinstance(mechanics["facts"], dict)
            ):
                raise RemediationRefusal("physical receipt disagrees with exact transport outcome")
            if mechanics["producer"] != action["descriptor"]["producer"]:
                raise RemediationRefusal("physical receipt identifies a different producer")
            result = {
                "outcome": {
                    "success": "succeeded",
                    "failure": "failed",
                    "indeterminate": "uncertain",
                }[mechanics["outcome"]],
                "producer": mechanics["producer"],
                "receipt_digest": mechanics["receipt_digest"],
                "facts": mechanics["facts"],
            }
            if (
                result["outcome"] != "uncertain"
                and result["facts"].get("execution_terminal") is not True
            ):
                raise RemediationRefusal("physical result lacks execution closure")
            if (
                result["outcome"] != "uncertain"
                and governed.plan.action_kind == "agent"
                and result["facts"].get("provider_executions_closed") is not True
            ):
                raise RemediationRefusal(
                    "physical coding result lacks every provider execution closure"
                )
            matches.append(result)
        if not matches:
            return None
        if any(canonical(value) != canonical(matches[0]) for value in matches[1:]):
            raise RemediationRefusal("physical receipt observations disagree")
        return matches[0]

    def inspect_authorized_action(self, action, *, _deadline=None):
        retained = self.store.action(action["action_id"])
        with self._job_owner(retained["job_id"]):
            return self._inspect_authorized_action(action, _deadline=_deadline)

    def _inspect_authorized_action(self, action, *, _deadline=None):
        retained = self.store.action(action["action_id"])
        if retained != action:
            raise RemediationRefusal("inspection input differs from audited retained action")
        if retained["state"] == "TERMINAL":
            return retained["result"]
        deadline = (
            _deadline
            if _deadline is not None
            else time.monotonic() + self.policy.data["budgets"]["max_runtime_seconds"]
        )
        governed = self._bound_commands(self._governed(action["job_id"]), deadline)
        plan = self._plan(action)
        dispatch = self._dispatch(governed.runtime, plan)
        if dispatch is None:
            return None  # No missing journal becomes an execute/repeat decision.
        governed.prepare_inspection(plan)
        governed.recover()
        outcome = self._inspect_executor(governed, dispatch)
        governed.recover()
        return self._physical_receipt(governed, action, dispatch, outcome)

    def execute_authorized_action(self, kind, bindings, job_id, owner_id, generation):
        with self._job_owner(job_id):
            return self._execute_authorized_action(kind, bindings, job_id, owner_id, generation)

    def _execute_authorized_action(self, kind, bindings, job_id, owner_id, generation):
        if kind not in ACTION_KINDS or not isinstance(bindings, dict):
            raise RemediationRefusal("driver action is not an installed role")
        bindings = strict_json(canonical(bindings))
        profile, runtime, _, _ = self._profile(job_id)
        existing = []
        for row in self.store.actions(job_id):
            descriptor = runtime.descriptor(self._plan(row))
            if row["kind"] == kind and descriptor["bindings"] == bindings:
                existing.append(row)
        if len(existing) > 1:
            raise RemediationRefusal("alternate exact action histories require reconciliation")
        if existing:
            observed = self.inspect_authorized_action(existing[0])
            if observed is None:
                raise RemediationRefusal("original action remains unproved; no second execution")
            row = existing[0]
            if row["state"] != "TERMINAL" and observed["outcome"] != "uncertain":
                row = self.store.reconcile_action(
                    row["action_id"], "driver-" + json_digest(observed)[7:], observed
                )
            if row["result"] != observed:
                raise RemediationRefusal(
                    "original physical observation needs trusted reconciliation"
                )
            return {"action_id": row["action_id"], **row["result"]}
        previous = self.store.actions(job_id)
        if any(row["state"] != "TERMINAL" for row in previous):
            raise RemediationRefusal("owed prior action forbids a competing intent")
        if previous:
            g = self._governed(job_id)
            g.prepare_inspection(self._plan(previous[-1]))
            if g.recover() != "settled_observation_required":
                raise RemediationRefusal("prior native occurrence still needs reconciliation")
        deadline = time.monotonic() + self.policy.data["budgets"]["max_runtime_seconds"]
        job = self.store.renew(
            job_id, owner_id, generation, self.policy.data["budgets"]["lease_seconds"]
        )
        if kind == "verify":
            target = self.store.action(bindings.get("deployment_action_id", ""))
            if (
                target["job_id"] != job_id
                or target["kind"] not in {"deploy", "rollback"}
                or target["state"] != "TERMINAL"
            ):
                raise RemediationRefusal("verification lacks exact completed deployment binding")
        action_id = json_digest(
            {
                "job_id": job_id,
                "kind": kind,
                "bindings": bindings,
                "owner_generation": generation,
                "policy_digest": self.policy.digest,
            }
        )[7:]
        producer = {
            "schema": PRODUCER_SCHEMA,
            "job_id": job_id,
            "action_id": action_id,
            "kind": kind,
            "owner_generation": generation,
        }
        if kind == "verify":
            producer["deployment_action_id"] = bindings["deployment_action_id"]
        descriptor = {
            "schema": DESCRIPTOR_SCHEMA,
            "role": kind,
            "producer": producer,
            "profile_path": profile["pipeline_profile_path"],
            "profile_digest": profile["pipeline_profile_digest"],
            "bindings": bindings,
        }
        descriptor_digest = json_digest(descriptor)
        runtime.descriptors_root.mkdir(parents=True, mode=0o700, exist_ok=True)
        GovernedGeneration._write_exact(
            runtime.descriptors_root / (descriptor_digest[7:] + ".json"), descriptor
        )
        plan = RemediationActionPlan.from_dict(
            {
                "schema": PLAN_SCHEMA,
                "job_id": job_id,
                "action_id": action_id,
                "action_kind": kind,
                "owner_generation": generation,
                "admission_digest": runtime.admission_digest,
                "incident_digest": job["incident_digest"],
                "policy_digest": self.policy.digest,
                "subject": remediation_subject(
                    job_id, job["incident_digest"], runtime.admission_digest
                ),
                "scope": remediation_scope(
                    self.policy.digest,
                    runtime.source_boundary_digest,
                    runtime.target_profile_digest,
                ),
                "executor_profile_digest": runtime.executor_profile_digest,
                "limits_digest": runtime.limits_digest,
                "detail": {
                    "schema": DETAIL_SCHEMA,
                    "role": kind,
                    "descriptor_digest": descriptor_digest,
                },
            }
        )
        self.store.record_action_intent(
            job_id, owner_id, generation, action_id, kind, {"plan": plan.data, "producer": producer}
        )
        governed = self._bound_commands(self._governed(job_id), deadline)
        governed.prepare(plan)
        counter = governed.drive()
        row = self.store.action(action_id)
        if row["result"] is None:
            observed = self.inspect_authorized_action(row, _deadline=deadline)
            if observed is None:
                raise RemediationRefusal("native execution has no proven physical result")
            if observed["outcome"] == "uncertain":
                self.store.record_action_result(job_id, owner_id, generation, action_id, observed)
            else:
                self.store.reconcile_action(
                    action_id, "driver-" + json_digest(observed)[7:], observed
                )
            row = self.store.action(action_id)
        if row["result"] is None:
            raise RemediationRefusal("physical result is not registry accepted")
        return {"action_id": action_id, **row["result"]}

    def inspect_current_target(self, facts):
        if not isinstance(facts, dict) or not isinstance(facts.get("deployment_action_id"), str):
            return False
        action = self.store.action(facts["deployment_action_id"])
        with self._job_owner(action["job_id"]):
            return self._inspect_current_target(facts)

    def _inspect_current_target(self, facts):
        if not isinstance(facts, dict) or not isinstance(facts.get("deployment_action_id"), str):
            return False
        action = self.store.action(facts["deployment_action_id"])
        if action["kind"] not in {"deploy", "rollback"} or action["state"] != "TERMINAL":
            return False
        _, runtime, _, pipeline = self._profile(action["job_id"])
        from gov_webui.remediation_target import TrustedTargetAdapter

        target = TrustedTargetAdapter.from_profile(
            Path(pipeline["target_profile_path"]), pipeline["target_profile_digest"]
        )
        if (
            target.data["id"] != self.policy.data["target"]["id"]
            or facts.get("target_id") != target.data["id"]
        ):
            return False
        observed = target.inspect()
        return (
            observed.get("ready") is True
            and observed.get("image") == facts.get("image")
            and observed.get("source_revision") == facts.get("source_revision")
        )
