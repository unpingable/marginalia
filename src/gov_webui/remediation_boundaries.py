# SPDX-License-Identifier: Apache-2.0
"""Separate, job-scoped observation and standing for current C1 remediation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gov_webui.generation_boundaries import ag_digest, canonical

PLAN_SCHEMA = "marginalia.remediation-action-plan/v1"
DETAIL_SCHEMA = "marginalia.remediation-action-detail/v1"
CONFIG_SCHEMA = "marginalia.remediation-runtime-config/v1"
PROFILE_SCHEMA = "marginalia.remediation-executor-profile/v1"
ACTION_KINDS = frozenset({"agent", "reproduce", "qualify", "build", "deploy", "verify", "rollback"})
OBSERVATION_RESOLVER_ID = "marginalia.remediation-applicability/v1"
OBSERVATION_BASIS_TYPE = "marginalia.remediation-admission/v1"
STANDING_RESOLVER_ID = "marginalia.remediation-standing/v1"
EXECUTION_STANDING_ID = "marginalia.remediation-execution-standing/v1"
MAX_JSON_BYTES = 1_048_576


class RemediationRefusal(RuntimeError):
    """A binding, currentness or installed-profile requirement was not met."""


def require_digest(value: Any, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise RemediationRefusal(f"{label} is not an exact digest")
    return value


def strict_json(content: bytes) -> Any:
    if len(content) > MAX_JSON_BYTES:
        raise RemediationRefusal("JSON exceeds 1 MiB")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise RemediationRefusal("duplicate JSON field")
            result[key] = value
        return result

    def non_integer(_):
        raise RemediationRefusal("non-integer JSON number")

    try:
        return json.loads(
            content.decode("utf-8"),
            object_pairs_hook=pairs,
            parse_float=non_integer,
            parse_constant=non_integer,
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise RemediationRefusal("invalid bounded JSON") from exc


def read_json(path: Path) -> Any:
    path = Path(path)
    if not path.is_absolute() or any(part in {".", ".."} for part in path.parts[1:]):
        raise RemediationRefusal("trusted JSON path is not absolute and normalized")
    directory = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            successor = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
            )
            os.close(directory)
            directory = successor
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
        try:
            before = os.fstat(descriptor)
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_nlink != 1
                or before.st_size > MAX_JSON_BYTES
            ):
                raise RemediationRefusal("trusted JSON is not a bounded single-link regular file")
            content = bytearray()
            while len(content) <= MAX_JSON_BYTES:
                block = os.read(descriptor, min(65536, MAX_JSON_BYTES + 1 - len(content)))
                if not block:
                    break
                content.extend(block)
            after = os.fstat(descriptor)
            current = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            fields = (
                "st_dev",
                "st_ino",
                "st_size",
                "st_mode",
                "st_nlink",
                "st_mtime_ns",
                "st_ctime_ns",
            )
            if any(getattr(before, key) != getattr(after, key) for key in fields) or (
                current.st_dev,
                current.st_ino,
            ) != (after.st_dev, after.st_ino):
                raise RemediationRefusal("trusted JSON changed during capture")
            return strict_json(bytes(content))
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise RemediationRefusal("trusted JSON capture refused") from exc
    finally:
        os.close(directory)


def json_digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical(value)).hexdigest()


@dataclass(frozen=True)
class RemediationActionPlan:
    _encoded: bytes

    @property
    def data(self) -> dict[str, Any]:
        return strict_json(self._encoded)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> RemediationActionPlan:
        keys = {
            "schema",
            "job_id",
            "action_id",
            "action_kind",
            "owner_generation",
            "admission_digest",
            "incident_digest",
            "policy_digest",
            "subject",
            "scope",
            "executor_profile_digest",
            "limits_digest",
            "detail",
        }
        if not isinstance(value, dict) or set(value) != keys or value["schema"] != PLAN_SCHEMA:
            raise RemediationRefusal("action plan does not have the closed remediation shape")
        for key in ("job_id", "action_id"):
            if not isinstance(value[key], str) or not re.fullmatch(
                r"[A-Za-z0-9_:-]{1,128}", value[key]
            ):
                raise RemediationRefusal(f"invalid {key}")
        if value["action_kind"] not in ACTION_KINDS:
            raise RemediationRefusal("uninstalled action kind")
        generation = value["owner_generation"]
        if type(generation) is not int or not 1 <= generation < 2**63:
            raise RemediationRefusal("invalid owner generation")
        for key in keys - {
            "schema",
            "job_id",
            "action_id",
            "action_kind",
            "owner_generation",
            "detail",
        }:
            require_digest(value[key], key)
        detail = value["detail"]
        if (
            not isinstance(detail, dict)
            or set(detail) != {"schema", "role", "descriptor_digest"}
            or detail["schema"] != DETAIL_SCHEMA
            or detail["role"] != value["action_kind"]
        ):
            raise RemediationRefusal("action detail does not have its exact installed role")
        require_digest(detail["descriptor_digest"], "descriptor digest")
        # Do not retain a mutable caller-owned nested dictionary.
        return cls(canonical(value))

    @classmethod
    def from_file(cls, path: Path) -> RemediationActionPlan:
        return cls.from_dict(read_json(path))

    def canonical_value(self) -> dict[str, Any]:
        return strict_json(canonical(self.data))

    def __getattr__(self, name):
        try:
            return self.data[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    @property
    def identity(self) -> str:
        return ag_digest(PLAN_SCHEMA, self.data)

    @property
    def campaign(self) -> str:
        return ag_digest(
            "marginalia.remediation-campaign/v1",
            {"job_id": self.job_id, "admission_digest": self.admission_digest},
        )

    @property
    def occurrence(self) -> str:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, self.identity))

    @property
    def program(self) -> str:
        return ag_digest("marginalia.remediation-program/v1", "bounded-remediation-actions")

    @property
    def proposal(self) -> dict[str, Any]:
        return {
            "schema": "ag.governed-loop.exact-work-proposal/v1",
            "campaign": self.campaign,
            "subject": self.subject,
            "scope": self.scope,
            "work_schema": PLAN_SCHEMA,
            "work": self.identity,
            "repair": None,
        }

    @property
    def proposal_identity(self) -> str:
        return ag_digest("ag.governed-loop.proposal/v1", self.proposal)


def remediation_subject(job_id: str, incident_digest: str, admission_digest: str) -> str:
    return ag_digest(
        "marginalia.remediation-subject/v1",
        {
            "job_id": job_id,
            "incident_digest": incident_digest,
            "admission_digest": admission_digest,
        },
    )


def policy_source_boundary(policy) -> str:
    data = policy.data
    return json_digest(
        {
            key: data[key]
            for key in ("repository", "reference", "source_inventory", "public_files", "repair")
        }
    )


def remediation_scope(
    policy_digest: str, source_boundary_digest: str, target_profile_digest: str
) -> str:
    return ag_digest(
        "marginalia.remediation-scope/v1",
        {
            "policy_digest": policy_digest,
            "admitted_source_boundary": source_boundary_digest,
            "fixed_target_profile": target_profile_digest,
        },
    )


@dataclass(frozen=True)
class RemediationRuntimeConfig:
    _encoded: bytes

    @property
    def data(self) -> dict[str, Any]:
        return strict_json(self._encoded)

    @classmethod
    def from_file(cls, path: Path) -> RemediationRuntimeConfig:
        value = read_json(path)
        paths = {"registry", "policy", "executor_profile", "descriptors_root", "executor_journal"}
        digests = {
            "policy_digest",
            "admission_digest",
            "source_boundary_digest",
            "target_profile_digest",
            "executor_profile_digest",
            "limits_digest",
        }
        if (
            not isinstance(value, dict)
            or set(value) != paths | digests | {"schema", "job_id", "action_plan"}
            or value["schema"] != CONFIG_SCHEMA
        ):
            raise RemediationRefusal("runtime config is not the exact installed shape")
        if not isinstance(value["job_id"], str) or not re.fullmatch(
            r"[A-Za-z0-9_:-]{1,128}", value["job_id"]
        ):
            raise RemediationRefusal("invalid configured job namespace")
        for key in paths | ({"action_plan"} if value["action_plan"] is not None else set()):
            if not isinstance(value[key], str) or not Path(value[key]).is_absolute():
                raise RemediationRefusal("runtime paths must be absolute installed paths")
        for key in digests:
            require_digest(value[key], key)
        journal = Path(value["executor_journal"])
        if (
            journal.parent.name != value["job_id"]
            or journal.parent.parent.name != "jobs"
            or journal.name != "executor-attempts.sqlite"
        ):
            raise RemediationRefusal("executor journal is outside the dedicated job namespace")
        result = cls(canonical(value))
        result.profile()
        return result

    def __getattr__(self, name):
        if name in {
            "registry",
            "policy",
            "executor_profile",
            "descriptors_root",
            "executor_journal",
            "action_plan",
        }:
            value = self.data[name]
            return Path(value) if value is not None else None
        try:
            return self.data[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def profile(self) -> dict[str, Any]:
        profile = read_json(self.executor_profile)
        keys = {
            "schema",
            "controller_digest",
            "allowed_action_kinds",
            "target_profile_digest",
            "source_boundary_digest",
            "limits_digest",
        }
        if (
            not isinstance(profile, dict)
            or set(profile) != keys
            or profile["schema"] != PROFILE_SCHEMA
            or json_digest(profile) != self.executor_profile_digest
        ):
            raise RemediationRefusal("installed executor profile was substituted")
        kinds = profile["allowed_action_kinds"]
        if (
            not isinstance(kinds, list)
            or not kinds
            or len(set(kinds)) != len(kinds)
            or not set(kinds) <= ACTION_KINDS
        ):
            raise RemediationRefusal("invalid installed roles")
        require_digest(profile["controller_digest"], "controller digest")
        for key in ("target_profile_digest", "source_boundary_digest", "limits_digest"):
            if profile[key] != self.data[key]:
                raise RemediationRefusal("profile/config boundary binding differs")
        return profile

    def store(self):
        from gov_webui.remediation_store import RemediationStore
        from gov_webui.remediation_policy import RemediationPolicy

        policy = RemediationPolicy.from_file(self.policy)
        if policy.digest != self.policy_digest:
            raise RemediationRefusal("registry limits lack the pinned policy")
        budgets = policy.data["budgets"]
        from gov_webui.writer_placement import reject_captured_paths
        from gov_webui.writer_lock import WriterLock

        reject_captured_paths(self.registry)
        return RemediationStore(
            self.registry,
            writer_lock=WriterLock(self.registry.parent, create=True),
            max_attempts=budgets["max_attempts"],
            max_actions=budgets["max_actions"],
            max_incident_bytes=budgets["max_incident_bytes"],
            max_event_bytes=budgets["max_event_bytes"],
        )

    def validate_plan(self, plan: RemediationActionPlan, *, current: bool = True):
        if (
            plan.job_id != self.job_id
            or plan.policy_digest != self.policy_digest
            or plan.admission_digest != self.admission_digest
            or plan.executor_profile_digest != self.executor_profile_digest
            or plan.limits_digest != self.limits_digest
            or plan.subject
            != remediation_subject(plan.job_id, plan.incident_digest, self.admission_digest)
            or plan.scope
            != remediation_scope(
                self.policy_digest, self.source_boundary_digest, self.target_profile_digest
            )
            or plan.action_kind not in self.profile()["allowed_action_kinds"]
        ):
            raise RemediationRefusal("action differs from the installed job admission")
        from gov_webui.remediation_policy import RemediationPolicy

        policy = RemediationPolicy.from_file(self.policy)
        if policy.digest != self.policy_digest:
            raise RemediationRefusal("installed policy digest differs")
        if (
            self.target_profile_digest.removeprefix("sha256:")
            != policy.data["target"]["profile_sha256"].removeprefix("sha256:")
            or self.limits_digest != json_digest(policy.data["budgets"])
            or self.source_boundary_digest != policy_source_boundary(policy)
        ):
            raise RemediationRefusal("runtime target/source/limits differ from installed policy")
        if current:
            policy.validate_current()
        controller = policy.data["controllers"][plan.action_kind]
        if controller.removeprefix("sha256:") != self.profile()["controller_digest"].removeprefix(
            "sha256:"
        ):
            raise RemediationRefusal("action controller differs from operator policy")
        store = self.store()
        if current:
            row = store.validate_action(plan.canonical_value())
        else:
            row = store.action(plan.action_id)
            if (
                row is None
                or row["job_id"] != self.job_id
                or canonical(row["descriptor"]["plan"]) != canonical(plan.data)
            ):
                raise RemediationRefusal("inspection has no exact retained action")
        return row

    def descriptor(self, plan: RemediationActionPlan) -> dict[str, Any]:
        digest = plan.detail["descriptor_digest"]
        value = read_json(self.descriptors_root / (digest.removeprefix("sha256:") + ".json"))
        if not isinstance(value, dict) or json_digest(value) != digest:
            raise RemediationRefusal("immutable action descriptor was substituted")
        return value


def _config(config=None) -> RemediationRuntimeConfig:
    return config or RemediationRuntimeConfig.from_file(
        Path(os.environ["MARGINALIA_REMEDIATION_CONFIG"])
    )


def _request(value, schema, keys):
    if not isinstance(value, dict) or set(value) != keys or value.get("schema") != schema:
        raise RemediationRefusal("request does not have its exact native shape")
    if type(value["now_unix_ms"]) is not int or not 0 <= value["now_unix_ms"] < 2**64 - 30_000:
        raise RemediationRefusal("invalid native time")


def _resolve(value, config):
    matches = []
    for row in config.store().actions(config.job_id):
        plan = RemediationActionPlan.from_dict(row["descriptor"]["plan"])
        if plan.identity == value["observation"]:
            matches.append(plan)
    if len(matches) != 1:
        raise RemediationRefusal("observation does not identify exactly one remediation action")
    plan = matches[0]
    if (
        value["key"] != {"campaign": plan.campaign, "occurrence": plan.occurrence}
        or value["subject"] != plan.subject
    ):
        raise RemediationRefusal("observation crossed the exact job occurrence namespace")
    row = config.validate_plan(plan)
    descriptor = config.descriptor(plan)
    facts = {
        "action": row["action_id"],
        "generation": row["owner_generation"],
        "state": row["state"],
        "plan": plan.identity,
        "descriptor": json_digest(descriptor),
        "at": value["now_unix_ms"],
    }
    return plan, facts


def observation_resolution(value, config=None):
    _request(
        value,
        "ag.governed-loop.observation-request/v1",
        {"schema", "key", "observation", "subject", "now_unix_ms"},
    )
    config = _config(config)
    plan, facts = _resolve(value, config)
    basis = {
        "schema": "ag.governed-loop.typed-observation-basis/v1",
        "basis_type": OBSERVATION_BASIS_TYPE,
        "basis_identity": plan.admission_digest,
    }
    now = value["now_unix_ms"]
    return {
        "schema": "ag.governed-loop.observation-resolution/v3",
        "key": value["key"],
        "observation": value["observation"],
        "currentness": ag_digest("marginalia.remediation-currentness/v1", facts),
        "normalized_preconditions": ag_digest("ag.governed-loop.typed-observation-basis/v1", basis),
        "basis": basis,
        "resolver_id": OBSERVATION_RESOLVER_ID,
        "subject": plan.subject,
        "status": "current",
        "resolved_at_unix_ms": now,
        "fresh_until_unix_ms": now + 30_000,
    }


def standing_resolution(value, config=None):
    _request(
        value,
        "ag.governed-loop.standing-request/v1",
        {"schema", "key", "observation", "proposal", "subject", "scope", "now_unix_ms"},
    )
    plan, facts = _resolve(value, _config(config))
    if value["scope"] != plan.scope or value["proposal"] != plan.proposal_identity:
        raise RemediationRefusal("standing substituted exact work/proposal/scope")
    now = value["now_unix_ms"]
    identity = {**facts, "proposal": value["proposal"], "scope": plan.scope}
    return {
        "schema": "ag.governed-loop.standing-resolution/v2",
        "resolution": ag_digest("marginalia.remediation-standing-resolution/v1", identity),
        "currentness": ag_digest("marginalia.remediation-standing-currentness/v1", identity),
        "mandate": ag_digest(
            "marginalia.remediation-mandate/v1",
            {"job": plan.job_id, "policy": plan.policy_digest, "admission": plan.admission_digest},
        ),
        "key": value["key"],
        "observation": value["observation"],
        "proposal": value["proposal"],
        "subject": plan.subject,
        "scope": plan.scope,
        "resolver_id": STANDING_RESOLVER_ID,
        "status": "current",
        "resolved_at_unix_ms": now,
        "expires_at_unix_ms": now + 30_000,
    }


def docket_standing_resolution(value, config=None):
    _request(
        value,
        "docket.governed-loop.execution-standing-request/v1",
        {"schema", "issuance", "now_unix_ms"},
    )
    issuance = value["issuance"]
    keys = {
        "schema",
        "issuance",
        "key",
        "program",
        "proposal",
        "work_schema",
        "work",
        "subject",
        "scope",
        "observation",
        "standing_resolution",
        "mandate",
        "spend",
    }
    if (
        not isinstance(issuance, dict)
        or set(issuance) != keys
        or issuance["schema"] != "ag.governed-loop.issuance/v1"
        or issuance["work_schema"] != PLAN_SCHEMA
    ):
        raise RemediationRefusal("foreign or malformed signed issuance body")
    for key in keys - {"schema", "key", "work_schema"}:
        require_digest(issuance[key], key)
    body = {k: v for k, v in issuance.items() if k not in {"schema", "issuance"}}
    if ag_digest("ag.governed-loop.issuance/v1", body) != issuance["issuance"]:
        raise RemediationRefusal("issuance identity does not bind its exact spend body")
    query = {
        "key": issuance["key"],
        "observation": issuance["observation"],
        "subject": issuance["subject"],
        "now_unix_ms": value["now_unix_ms"],
    }
    plan, facts = _resolve(query, _config(config))
    expected_mandate = ag_digest(
        "marginalia.remediation-mandate/v1",
        {"job": plan.job_id, "policy": plan.policy_digest, "admission": plan.admission_digest},
    )
    if (
        issuance["program"] != plan.program
        or issuance["work"] != plan.identity
        or issuance["scope"] != plan.scope
        or issuance["proposal"] != plan.proposal_identity
        or issuance["mandate"] != expected_mandate
    ):
        raise RemediationRefusal("issuance crossed an exact action/admission boundary")
    now = value["now_unix_ms"]
    return {
        "schema": "docket.governed-loop.execution-standing-resolution/v1",
        "resolution": ag_digest(
            "marginalia.remediation-docket-standing/v1", {"issuance": issuance, "facts": facts}
        ),
        "currentness": ag_digest("marginalia.remediation-docket-currentness/v1", facts),
        "execution_standing": ag_digest(
            EXECUTION_STANDING_ID, {"issuance": issuance["issuance"], "plan": plan.identity}
        ),
        "issuance": issuance["issuance"],
        "campaign": plan.campaign,
        "occurrence": plan.occurrence,
        "subject": plan.subject,
        "scope": plan.scope,
        "status": "current",
        "resolved_at_unix_ms": now,
        "expires_at_unix_ms": now + 30_000,
    }


def _main(resolver):
    try:
        result = resolver(strict_json(sys.stdin.buffer.read(MAX_JSON_BYTES + 1)))
        sys.stdout.buffer.write(canonical(result) + b"\n")
        return 0
    except Exception as exc:
        sys.stderr.write(f"remediation resolver refused: {type(exc).__name__}\n")
        return 1


def observation_main():
    return _main(observation_resolution)


def standing_main():
    return _main(standing_resolution)


def docket_standing_main():
    return _main(docket_standing_resolution)
