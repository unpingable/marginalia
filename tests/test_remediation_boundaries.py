# SPDX-License-Identifier: Apache-2.0
"""Closed namespace and changing-facts checks against the actual registry."""

from writer_fixtures import generation_writer_lock

import hashlib
import os
import time
from pathlib import Path

import pytest

from gov_webui.generation_boundaries import ag_digest, canonical
from gov_webui.remediation_boundaries import (
    ACTION_KINDS,
    CONFIG_SCHEMA,
    DETAIL_SCHEMA,
    PLAN_SCHEMA,
    PROFILE_SCHEMA,
    RemediationActionPlan,
    RemediationRefusal,
    RemediationRuntimeConfig,
    docket_standing_resolution,
    json_digest,
    observation_resolution,
    policy_source_boundary,
    read_json,
    remediation_scope,
    remediation_subject,
    standing_resolution,
    strict_json,
)
from gov_webui.remediation_policy import RemediationPolicy, function_span
from gov_webui.remediation_store import RemediationStore

HASH = "sha256:" + "a" * 64
CONTROLLER = "sha256:" + "b" * 64


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical(value) + b"\n")
    path.chmod(0o600)
    return path


def installed(tmp_path):
    baseline = tmp_path / "baseline"
    reference = tmp_path / "reference"
    baseline.mkdir()
    reference.mkdir()
    wrong = b"def result():\n    return 0\n"
    right = b"def result():\n    return 1\n"
    (baseline / "app.py").write_bytes(wrong)
    (reference / "app.py").write_bytes(right)
    (baseline / "app.py").chmod(0o644)
    (reference / "app.py").chmod(0o644)
    policy_data = {
        "schema": "marginalia.remediation-policy/v1",
        "policy_id": "local-qualified-restoration",
        "repository": {
            "path": str(baseline),
            "baseline_revision": "a" * 40,
            "baseline_image": HASH,
        },
        "reference": {"path": str(reference), "revision": "b" * 40},
        "source_inventory": [
            {"path": "app.py", "sha256": hashlib.sha256(wrong).hexdigest(), "mode": "0644"}
        ],
        "public_files": ["app.py"],
        "repair": {
            "file": "app.py",
            "symbol": "result",
            "reference_source_sha256": hashlib.sha256(right).hexdigest(),
            "reference_function_sha256": hashlib.sha256(
                function_span(right, "result")[2]
            ).hexdigest(),
        },
        "controllers": {kind: CONTROLLER for kind in ACTION_KINDS},
        "target": {
            "id": "local-product",
            "services": ["web", "generation-worker"],
            "predecessor_image": HASH,
            "profile_sha256": HASH,
        },
        "suites": [{"id": "qualification", "runner_sha256": HASH, "image_digest": HASH}],
        "model_route": {
            "context_id": "remediation-only",
            "session_namespace": "remediation-only",
            "model_alias": "local-fixture",
            "provider_id": "local",
            "model_id": "local",
            "endpoint_base_url": "http://127.0.0.1:1",
        },
        "budgets": {
            "max_attempts": 3,
            "max_actions": 16,
            "max_model_calls": 2,
            "max_tokens": 1000,
            "max_runtime_seconds": 60,
            "max_incident_bytes": 64000,
            "max_event_bytes": 64000,
            "max_source_bytes": 64000,
            "max_patch_bytes": 64000,
            "max_witness_bytes": 64000,
            "max_storage_bytes": 1000000,
            "lease_seconds": 60,
        },
        "witness_directory": "qualification-witnesses",
        "max_witness_files": 2,
    }
    policy_path = write(tmp_path / "trusted" / "policy.json", policy_data)
    policy = RemediationPolicy.from_file(policy_path)
    store = RemediationStore(
        tmp_path / "trusted" / "registry.sqlite",
        max_actions=16,
        writer_lock=generation_writer_lock(tmp_path / "trusted" / "registry.sqlite"),
    )
    incident = {
        "schema": "marginalia.incident/v1",
        "incident_id": "incident-1",
        "project_id": "project-1",
        "source": {
            "project_id": "project-1",
            "session_id": "session-1",
            "occurrence_id": "request-1",
        },
        "testimony": {"text": "synthetic interrupted response"},
        "authority": {"deployment_authorized": False, "external_disclosure": False},
    }
    incident["envelope_sha256"] = json_digest(incident)[7:]
    job = store.register_incident("incident-1", canonical(incident), policy.digest)
    job = store.claim(job["job_id"], "worker-1", 60)
    profile = {
        "schema": PROFILE_SCHEMA,
        "controller_digest": CONTROLLER,
        "allowed_action_kinds": sorted(ACTION_KINDS),
        "target_profile_digest": HASH,
        "source_boundary_digest": policy_source_boundary(policy),
        "limits_digest": json_digest(policy.data["budgets"]),
    }
    profile_path = write(tmp_path / "trusted" / "profile.json", profile)
    config_data = {
        "schema": CONFIG_SCHEMA,
        "registry": str(store.path),
        "policy": str(policy_path),
        "executor_profile": str(profile_path),
        "descriptors_root": str(tmp_path / "trusted" / "descriptors"),
        "executor_journal": str(
            tmp_path / "trusted" / "jobs" / job["job_id"] / "executor-attempts.sqlite"
        ),
        "job_id": job["job_id"],
        "policy_digest": policy.digest,
        "admission_digest": HASH,
        "source_boundary_digest": profile["source_boundary_digest"],
        "target_profile_digest": HASH,
        "executor_profile_digest": json_digest(profile),
        "limits_digest": profile["limits_digest"],
        "action_plan": None,
    }
    config_path = write(tmp_path / "trusted" / "runtime.json", config_data)
    return RemediationRuntimeConfig.from_file(config_path), store, job, config_path


def action(config, store, job, *, action_id="action-1", kind="agent"):
    descriptor = {
        "schema": "local-fixed-descriptor/v1",
        "role": kind,
        "producer": {"unit": "local-qualification", "identity": action_id},
        "bindings": {"source": HASH},
    }
    digest = json_digest(descriptor)
    write(config.descriptors_root / (digest[7:] + ".json"), descriptor)
    plan = RemediationActionPlan.from_dict(
        {
            "schema": PLAN_SCHEMA,
            "job_id": job["job_id"],
            "action_id": action_id,
            "action_kind": kind,
            "owner_generation": job["owner_generation"],
            "admission_digest": config.admission_digest,
            "incident_digest": job["incident_digest"],
            "policy_digest": config.policy_digest,
            "subject": remediation_subject(
                job["job_id"], job["incident_digest"], config.admission_digest
            ),
            "scope": remediation_scope(
                config.policy_digest, config.source_boundary_digest, config.target_profile_digest
            ),
            "executor_profile_digest": config.executor_profile_digest,
            "limits_digest": config.limits_digest,
            "detail": {"schema": DETAIL_SCHEMA, "role": kind, "descriptor_digest": digest},
        }
    )
    store.record_action_intent(
        job["job_id"],
        job["owner_id"],
        job["owner_generation"],
        action_id,
        kind,
        {"plan": plan.data, "producer": descriptor["producer"]},
    )
    return plan


def observation(plan, *, now=1000):
    return {
        "schema": "ag.governed-loop.observation-request/v1",
        "key": {"campaign": plan.campaign, "occurrence": plan.occurrence},
        "observation": plan.identity,
        "subject": plan.subject,
        "now_unix_ms": now,
    }


def issuance(plan, config, *, now=1000):
    standing = standing_resolution(
        {
            **observation(plan, now=now),
            "schema": "ag.governed-loop.standing-request/v1",
            "proposal": plan.proposal_identity,
            "scope": plan.scope,
        },
        config,
    )
    value = {
        "schema": "ag.governed-loop.issuance/v1",
        "key": observation(plan)["key"],
        "program": plan.program,
        "proposal": plan.proposal_identity,
        "work_schema": PLAN_SCHEMA,
        "work": plan.identity,
        "subject": plan.subject,
        "scope": plan.scope,
        "observation": plan.identity,
        "standing_resolution": standing["resolution"],
        "mandate": standing["mandate"],
        "spend": HASH,
    }
    value["issuance"] = ag_digest(
        "ag.governed-loop.issuance/v1", {k: v for k, v in value.items() if k != "schema"}
    )
    return value


def test_all_roles_keep_one_admission_basis_distinct_exact_work_and_currentness(tmp_path):
    config, store, job, _ = installed(tmp_path)
    plans = []
    for i, kind in enumerate(sorted(ACTION_KINDS)):
        plan = action(config, store, job, action_id=f"action-{i}", kind=kind)
        plans.append(plan)
        resolved = observation_resolution(observation(plan), config)
        assert resolved["basis"]["basis_identity"] == config.admission_digest
        assert resolved["status"] == "current"
        assert (
            observation_resolution(observation(plan, now=1001), config)["currentness"]
            != resolved["currentness"]
        )
        # End each actual action before admitting the next (deploy slot persists,
        # but no second deployment kind is admitted by this ordered fixture).
        store.record_action_result(
            job["job_id"],
            job["owner_id"],
            1,
            plan.action_id,
            {
                "outcome": "succeeded",
                "producer": store.action(plan.action_id)["descriptor"]["producer"],
                "receipt_digest": HASH,
                "facts": {"execution_terminal": True, "provider_executions_closed": True},
            },
        )
    assert len({p.identity for p in plans}) == 7
    assert (
        len({p.campaign for p in plans})
        == len({p.subject for p in plans})
        == len({p.scope for p in plans})
        == 1
    )


@pytest.mark.parametrize(
    "change",
    [{"owner_generation": True}, {"extra": 1}, {"action_kind": "shell"}, {"subject": "classic"}],
)
def test_plan_refuses_unclosed_or_foreign_fields(tmp_path, change):
    config, store, job, _ = installed(tmp_path)
    plan = action(config, store, job)
    with pytest.raises(RemediationRefusal):
        RemediationActionPlan.from_dict({**plan.data, **change})
    original = plan.data
    original["detail"]["descriptor_digest"] = HASH
    assert plan.data["detail"]["descriptor_digest"] != HASH


@pytest.mark.parametrize(
    "field,value",
    [
        ("observation", HASH),
        ("subject", HASH),
        ("key", {"campaign": HASH, "occurrence": "other"}),
        ("now_unix_ms", True),
    ],
)
def test_resolution_refuses_substituted_namespace_and_time(tmp_path, field, value):
    config, store, job, _ = installed(tmp_path)
    plan = action(config, store, job)
    with pytest.raises(RemediationRefusal):
        observation_resolution({**observation(plan), field: value}, config)


def test_owner_source_descriptor_and_profile_currentness_are_live(tmp_path):
    config, store, job, _ = installed(tmp_path)
    plan = action(config, store, job)
    original = Path(config.policy).parent.parent / "baseline" / "app.py"
    original.write_text("def result():\n    return 9\n")
    with pytest.raises(Exception, match="baseline"):
        observation_resolution(observation(plan), config)
    original.write_text("def result():\n    return 0\n")
    descriptor_path = config.descriptors_root / (plan.detail["descriptor_digest"][7:] + ".json")
    write(descriptor_path, {"schema": "different"})
    with pytest.raises(RemediationRefusal, match="descriptor"):
        observation_resolution(observation(plan), config)


def test_inspection_reads_retained_action_without_renewing_effect_authority(tmp_path, monkeypatch):
    config, store, job, _ = installed(tmp_path)
    plan = action(config, store, job)
    store.clock = lambda: time.time() + 3600
    monkeypatch.setattr(RemediationRuntimeConfig, "store", lambda _: store)
    assert config.validate_plan(plan, current=False)["action_id"] == plan.action_id
    with pytest.raises(Exception):
        config.validate_plan(plan)


def test_docket_exact_issuance_and_cross_namespace_guards(tmp_path):
    config, store, job, _ = installed(tmp_path)
    plan = action(config, store, job)
    value = issuance(plan, config)
    query = {
        "schema": "docket.governed-loop.execution-standing-request/v1",
        "issuance": value,
        "now_unix_ms": 1000,
    }
    assert docket_standing_resolution(query, config)["status"] == "current"
    for field in ("work", "scope", "program", "mandate", "proposal"):
        changed = {**value, field: HASH}
        changed["issuance"] = ag_digest(
            "ag.governed-loop.issuance/v1",
            {k: v for k, v in changed.items() if k not in {"schema", "issuance"}},
        )
        with pytest.raises(RemediationRefusal):
            docket_standing_resolution({**query, "issuance": changed}, config)
    with pytest.raises(RemediationRefusal):
        docket_standing_resolution(
            {**query, "issuance": {**value, "spend": "sha256:" + "c" * 64}}, config
        )


def test_duplicate_json_and_pathname_indirection_refuse(tmp_path):
    with pytest.raises(RemediationRefusal):
        strict_json(b'{"field":1,"field":2}')
    with pytest.raises(RemediationRefusal):
        strict_json(b'{"time":1.5}')
    path = write(tmp_path / "original.json", {"closed": True})
    link = tmp_path / "link.json"
    link.symlink_to(path)
    with pytest.raises(RemediationRefusal):
        read_json(link)
    os.link(path, tmp_path / "second.json")
    with pytest.raises(RemediationRefusal):
        read_json(path)
