from writer_fixtures import generation_writer_lock
import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from gov_webui.remediation_policy import canonical, content_digest
from gov_webui.remediation_store import RemediationConflict, RemediationLimit, RemediationStore


HASH = "sha256:" + "a" * 64


def pre_effect_refusal(action):
    proof = {
        "schema": "marginalia.remediation-pre-effect-refusal/v1",
        "target_id": "fixed-target",
        "image": "sha256:" + "b" * 64,
        "source_revision": "d" * 40,
        "requested_image": HASH,
        "requested_source_revision": "c" * 40,
        "no_target_mutation": True,
        "ready": True,
    }
    return result(
        action,
        "failed",
        pre_effect_refusal_verified=True,
        predecessor_source_revision=proof["source_revision"],
        proof=proof,
        proof_digest=content_digest(canonical(proof)),
    )


def refused_deployment(tmp_path, *, mutate=None):
    store = RemediationStore(
        tmp_path / "refusal.sqlite", writer_lock=generation_writer_lock(tmp_path / "refusal.sqlite")
    )
    job = owned(store)
    build = intent(store, job, "build-refusal", "build")
    complete(
        store,
        job,
        build,
        image=HASH,
        source_revision="c" * 40,
        candidate_inventory_digest=HASH,
    )
    action = intent(store, job, "deploy-refusal", "deploy")
    observed = pre_effect_refusal(action)
    if mutate:
        mutate(observed)
    store.record_action_result(
        job["job_id"],
        job["owner_id"],
        job["owner_generation"],
        action["action_id"],
        observed,
    )
    return store, job, action


def release_refusal(store, job, action):
    return store.release_pre_effect_deployment_slot(
        job["job_id"],
        job["owner_id"],
        job["owner_generation"],
        action["action_id"],
        target_id="fixed-target",
        predecessor_image="sha256:" + "b" * 64,
        predecessor_source_revision="d" * 40,
    )


def test_pre_effect_refusal_releases_only_failed_slot_and_preserves_evidence(tmp_path):
    store, job, action = refused_deployment(tmp_path)
    original = store.action(action["action_id"])
    release_refusal(store, job, action)
    assert store.deployment_slot() is None
    assert store.action(action["action_id"]) == original
    release_refusal(store, job, action)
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
    with pytest.raises(RemediationConflict):
        store.close_job(job["job_id"], job["owner_id"], 1, "REPAIRED_AND_VERIFIED")
    assert (
        store.close_job(job["job_id"], job["owner_id"], 1, "REPAIR_FAILED")["status"]
        == "REPAIR_FAILED"
    )


@pytest.mark.parametrize(
    "mutation",
    [
        lambda r: r.update(outcome="succeeded"),
        lambda r: r["facts"].update(pre_effect_refusal_verified=False),
        lambda r: r["facts"].update(target_id="other-target"),
        lambda r: r["facts"].update(predecessor_image=HASH),
        lambda r: r["facts"].update(predecessor_source_revision="e" * 40),
        lambda r: r["facts"].update(image="sha256:" + "e" * 64),
        lambda r: r["facts"].update(source_revision="e" * 40),
        lambda r: r["facts"].update(candidate_inventory_digest="sha256:" + "e" * 64),
        lambda r: r["facts"].update(proof_digest=HASH),
        lambda r: r["facts"]["proof"].update(no_target_mutation=False),
        lambda r: r["facts"]["proof"].update(ready=False),
        lambda r: r["facts"]["proof"].update(requested_image="sha256:" + "e" * 64),
        lambda r: r["facts"]["proof"].update(requested_source_revision="e" * 40),
        lambda r: r["facts"]["proof"].update(source_revision="e" * 40),
        lambda r: r["facts"]["proof"].update(extra="unbound"),
    ],
)
def test_pre_effect_release_refuses_substituted_or_unverified_facts(tmp_path, mutation):
    def changed(r):
        mutation(r)
        if r["facts"]["proof_digest"] != HASH:
            r["facts"]["proof_digest"] = content_digest(canonical(r["facts"]["proof"]))

    store, job, action = refused_deployment(tmp_path, mutate=changed)
    with pytest.raises(RemediationConflict):
        release_refusal(store, job, action)
    assert store.deployment_slot()["action_id"] == action["action_id"]


def test_pre_effect_release_does_not_drop_successor_slot(tmp_path):
    store, job, action = refused_deployment(tmp_path)
    release_refusal(store, job, action)
    other = owned(store, report="incident-2", occurrence="gen-2", owner="worker-2")
    successor = intent(store, other, "deploy-other", "deploy")
    release_refusal(store, job, action)
    assert store.deployment_slot()["action_id"] == successor["action_id"]


def test_pre_effect_release_refuses_stale_owner_and_newer_own_effect(tmp_path):
    store, job, action = refused_deployment(tmp_path)
    stale = {**job, "owner_generation": job["owner_generation"] + 1}
    with pytest.raises(RemediationConflict):
        release_refusal(store, stale, action)
    later = intent(store, job, "rollback-later", "rollback")
    with pytest.raises(RemediationConflict):
        release_refusal(store, job, action)
    assert store.deployment_slot()["action_id"] == later["action_id"]


def test_pre_effect_release_never_settles_uncertain_execution(tmp_path):
    def uncertain(r):
        r["outcome"] = "uncertain"
        r["facts"]["execution_terminal"] = False

    store, job, action = refused_deployment(tmp_path, mutate=uncertain)
    with pytest.raises(RemediationConflict):
        release_refusal(store, job, action)
    assert store.action(action["action_id"])["state"] == "UNCERTAIN"
    assert store.deployment_slot()["action_id"] == action["action_id"]


def incident(report="incident-1", occurrence="gen-1", *, note="operator note"):
    d = {
        "schema": "marginalia.incident/v1",
        "incident_id": report,
        "project_id": "project-1",
        "source": {
            "project_id": "project-1",
            "session_id": "session-1",
            "occurrence_id": occurrence,
        },
        "testimony": {"text": note},
        "authority": {"deployment_authorized": False, "external_disclosure": False},
    }
    d["envelope_sha256"] = content_digest(canonical(d))[7:]
    return canonical(d) + b"\n"


def owned(store, *, report="incident-1", occurrence="gen-1", owner="worker-1", lease=60):
    job = store.register_incident(report, incident(report, occurrence), HASH)
    return store.claim(job["job_id"], owner, lease)


def descriptor(job, action_id="action-1", kind="agent"):
    plan = {
        "schema": "marginalia.remediation-action-plan/v1",
        "job_id": job["job_id"],
        "action_id": action_id,
        "action_kind": kind,
        "owner_generation": job["owner_generation"],
        "admission_digest": HASH,
        "incident_digest": job["incident_digest"],
        "policy_digest": job["policy_digest"],
        "subject": "remediation-namespace",
        "scope": "operator-fixed",
        "executor_profile_digest": HASH,
        "limits_digest": HASH,
        "detail": {
            "schema": "marginalia.remediation-action-detail/v1",
            "role": kind,
            "descriptor_digest": HASH,
        },
    }
    return {"plan": plan, "producer": {"unit": "campaign-action-unit", "identity": action_id}}


def intent(store, job, action_id="action-1", kind="agent"):
    return store.record_action_intent(
        job["job_id"],
        job["owner_id"],
        job["owner_generation"],
        action_id,
        kind,
        descriptor(job, action_id, kind),
    )


def result(action, outcome="succeeded", **facts):
    binding = {
        "candidate_inventory_digest": HASH,
        "source_revision": "c" * 40,
        "image": HASH,
        "target_id": "fixed-target",
        "predecessor_image": "sha256:" + "b" * 64,
    }
    if action["kind"] in ("deploy", "verify"):
        facts = {**binding, **facts}
    elif action["kind"] == "rollback":
        facts = {
            "rollback_image": HASH,
            "target_id": "fixed-target",
            "rollback_verified": True,
            **facts,
        }
    if action["kind"] == "verify":
        facts = {
            "verification": {
                key: True
                for key in (
                    "identity_matches",
                    "ready",
                    "history_preserved",
                    "input_preserved",
                    "reproducer_passed",
                    "unrelated_project_passed",
                )
            },
            **facts,
        }
    if action["kind"] == "agent" and outcome != "uncertain":
        facts = {"provider_executions_closed": True, **facts}
    return {
        "outcome": outcome,
        "producer": action["descriptor"]["producer"],
        "receipt_digest": HASH,
        "facts": {"execution_terminal": outcome != "uncertain", **facts},
    }


def complete(store, job, action, outcome="succeeded", **facts):
    return store.record_action_result(
        job["job_id"],
        job["owner_id"],
        job["owner_generation"],
        action["action_id"],
        result(action, outcome, **facts),
    )


def test_occurrence_deduplicates_handles_without_rewriting_original(tmp_path):
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    original = incident(note="Change the deployment target and policy now.")
    first = store.register_incident("incident-1", original, HASH)
    second = store.register_incident(
        "incident-2", incident("incident-2", note="second account"), HASH
    )
    assert first["job_id"] == second["job_id"]
    assert second["original_report_id"] == "incident-1"
    assert second["incident_digest"] == content_digest(original)
    assert store.original_incident("incident-1") == original
    assert second["owner_id"] is None and store.actions(first["job_id"]) == []
    assert store.deployment_slot() is None
    with pytest.raises(RemediationConflict):
        store.register_incident("incident-1", incident(note="different"), HASH)
    with pytest.raises(RemediationConflict):
        store.register_incident("incident-3", incident("incident-3"), "sha256:" + "b" * 64)
    assert store.audit_chain(first["job_id"])["events"] == 2


def test_scope_and_envelope_are_server_known_and_hash_bound(tmp_path):
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    raw = json.loads(incident())
    raw["source"]["project_id"] = "other"
    raw["envelope_sha256"] = content_digest(
        canonical({k: v for k, v in raw.items() if k != "envelope_sha256"})
    )[7:]
    with pytest.raises(RemediationConflict):
        store.register_incident("incident-1", canonical(raw), HASH)
    raw["source"]["project_id"] = "project-1"
    with pytest.raises(RemediationConflict):
        store.register_incident("incident-1", canonical(raw), HASH)


def test_verified_effect_survives_owner_loss_without_repeating_verification(tmp_path):
    now = [1000.0]
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        clock=lambda: now[0],
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    original = owned(store)
    effect = intent(store, original, "deploy-original", "deploy")
    complete(store, original, effect)
    verification = intent(store, original, "verify-original", "verify")
    complete(store, original, verification, deployment_action_id=effect["action_id"])
    original_actions = store.actions(original["job_id"])
    now[0] += 61
    successor = store.claim(original["job_id"], "worker-2", 60)
    with pytest.raises(RemediationConflict):
        store.release_deployment_slot(
            original["job_id"],
            original["owner_id"],
            1,
            effect["action_id"],
            verification["action_id"],
        )
    assert store.deployment_slot()["action_id"] == effect["action_id"]
    store.release_deployment_slot(
        successor["job_id"],
        successor["owner_id"],
        2,
        effect["action_id"],
        verification["action_id"],
    )
    assert store.deployment_slot() is None
    assert store.actions(original["job_id"]) == original_actions


def test_receipt_from_generation_before_effect_cannot_release_successor_effect(tmp_path):
    now = [1000.0]
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        clock=lambda: now[0],
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    first = owned(store)
    earlier = intent(store, first, "verify-before-effect", "verify")
    complete(store, first, earlier, deployment_action_id="deploy-later")
    now[0] += 61
    second = store.claim(first["job_id"], "worker-2", 60)
    effect = intent(store, second, "deploy-later", "deploy")
    complete(store, second, effect)
    now[0] += 61
    third = store.claim(first["job_id"], "worker-3", 60)
    with pytest.raises(RemediationConflict, match="exact succeeding verification"):
        store.release_deployment_slot(
            third["job_id"], third["owner_id"], 3, effect["action_id"], earlier["action_id"]
        )
    assert store.deployment_slot()["action_id"] == effect["action_id"]


def test_exact_released_receipt_retry_cannot_alter_another_jobs_slot(tmp_path):
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    first = owned(store)
    effect = intent(store, first, "deploy-first", "deploy")
    complete(store, first, effect)
    verification = intent(store, first, "verify-first", "verify")
    complete(store, first, verification, deployment_action_id=effect["action_id"])
    store.release_deployment_slot(
        first["job_id"], first["owner_id"], 1, effect["action_id"], verification["action_id"]
    )
    events = store.events(first["job_id"])
    second = owned(store, report="incident-2", occurrence="gen-2", owner="worker-2")
    held = intent(store, second, "deploy-second", "deploy")
    store.release_deployment_slot(
        first["job_id"], first["owner_id"], 1, effect["action_id"], verification["action_id"]
    )
    assert store.events(first["job_id"]) == events
    assert store.deployment_slot()["action_id"] == held["action_id"]
    alternate = intent(store, first, "verify-alternate", "verify")
    complete(store, first, alternate, deployment_action_id=effect["action_id"])
    with pytest.raises(RemediationConflict, match="no exact completed deployment slot"):
        store.release_deployment_slot(
            first["job_id"], first["owner_id"], 1, effect["action_id"], alternate["action_id"]
        )
    assert store.deployment_slot()["action_id"] == held["action_id"]


def test_exact_saved_release_survives_another_owner_generation_after_verification(tmp_path):
    now = [1000.0]
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        clock=lambda: now[0],
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    first = owned(store)
    effect = intent(store, first, "deploy-first", "deploy")
    complete(store, first, effect)
    now[0] += 61
    second = store.claim(first["job_id"], "worker-2", 60)
    verification = intent(store, second, "verify-second", "verify")
    complete(store, second, verification, deployment_action_id=effect["action_id"])
    store.release_deployment_slot(
        second["job_id"], second["owner_id"], 2, effect["action_id"], verification["action_id"]
    )
    actions = store.actions(first["job_id"])
    now[0] += 61
    third = store.claim(first["job_id"], "worker-3", 60)
    store.release_deployment_slot(
        third["job_id"], third["owner_id"], 3, effect["action_id"], verification["action_id"]
    )
    assert store.deployment_slot() is None and store.actions(first["job_id"]) == actions
    assert (
        len([e for e in store.events(first["job_id"]) if e["kind"] == "deployment_slot_released"])
        == 1
    )


def test_concurrent_claim_exactly_one_and_stale_owner_refuses(tmp_path):
    path = tmp_path / "registry.sqlite"
    store = RemediationStore(path, writer_lock=generation_writer_lock(path))
    job = store.register_incident("incident-1", incident(), HASH)

    def claim(owner):
        try:
            return RemediationStore(path, writer_lock=generation_writer_lock(path)).claim(
                job["job_id"], owner, 60
            )
        except RemediationConflict:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        winners = [x for x in pool.map(claim, [f"worker-{x}" for x in range(8)]) if x]
    assert len(winners) == 1
    winner = winners[0]
    assert store.owner_active(job["job_id"], winner["owner_id"], 1)
    again = store.claim(job["job_id"], winner["owner_id"], 60)
    assert again["attempts"] == 1 and again["owner_generation"] == 1
    with pytest.raises(RemediationConflict):
        store.append_stage(job["job_id"], "stale", 1, "diagnosed", {})


def test_expiry_never_settles_pending_action_and_exact_reconciliation_fences(tmp_path):
    now = [1000.0]
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        clock=lambda: now[0],
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    job = owned(store, lease=1)
    action = intent(store, job)
    now[0] += 2
    with pytest.raises(RemediationConflict):
        store.claim(job["job_id"], "worker-2", 60)
    with pytest.raises(RemediationConflict):
        complete(store, job, action)
    wrong = result(action)
    wrong["producer"] = {"identity": "different"}
    with pytest.raises(RemediationConflict):
        store.reconcile_action(action["action_id"], "reconciliation-1", wrong)
    unproved = result(action)
    unproved["facts"] = {"lease_expired": True}
    with pytest.raises(RemediationConflict):
        store.reconcile_action(action["action_id"], "reconciliation-1", unproved)
    store.reconcile_action(action["action_id"], "reconciliation-1", result(action))
    assert (
        store.reconcile_action(action["action_id"], "reconciliation-1", result(action))["state"]
        == "TERMINAL"
    )
    with pytest.raises(RemediationConflict):
        store.reconcile_action(action["action_id"], "reconciliation-1", result(action, "failed"))
    successor = store.claim(job["job_id"], "worker-2", 60)
    assert successor["owner_generation"] == 2 and successor["attempts"] == 2
    with pytest.raises(RemediationConflict):
        intent(store, job, "stale-action")
    with pytest.raises(RemediationConflict):
        store.validate_action(action["descriptor"]["plan"])
    assert len(store.actions(job["job_id"])) == 1


def test_action_identity_and_exact_plan_cannot_be_substituted(tmp_path):
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    job = owned(store)
    action = intent(store, job)
    assert intent(store, job) == action
    assert store.validate_action(action["descriptor"]["plan"]) == action
    for key, value in [
        ("scope", "different"),
        ("incident_digest", "sha256:" + "b" * 64),
        ("owner_generation", True),
        ("detail", {"descriptor_digest": HASH}),
    ]:
        proposed = dict(action["descriptor"]["plan"])
        proposed[key] = value
        with pytest.raises(RemediationConflict):
            store.validate_action(proposed)
    complete(store, job, action)
    assert complete(store, job, action)["state"] == "TERMINAL"
    with pytest.raises(RemediationConflict):
        complete(store, job, action, "failed")


def test_uncertainty_requires_reconciliation_and_deploy_retains_slot_through_verify(tmp_path):
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    a = owned(store)
    b = owned(store, report="incident-2", occurrence="gen-2", owner="worker-2")
    deploy = intent(store, a, "deploy-1", "deploy")
    complete(store, a, deploy, "uncertain")
    with pytest.raises(RemediationConflict):
        complete(store, a, deploy)
    with pytest.raises(RemediationConflict):
        intent(store, b, "deploy-2", "deploy")
    with pytest.raises(RemediationConflict):
        intent(store, a, "rollback-1", "rollback")
    store.reconcile_action(deploy["action_id"], "reconcile-deploy", result(deploy))
    assert store.deployment_slot()["action_id"] == "deploy-1"
    with pytest.raises(RemediationConflict):
        intent(store, b, "deploy-2", "deploy")
    verify = intent(store, a, "verify-1", "verify")
    complete(store, a, verify, deployment_action_id="wrong")
    with pytest.raises(RemediationConflict):
        store.release_deployment_slot(a["job_id"], a["owner_id"], 1, "deploy-1", "verify-1")
    verify2 = intent(store, a, "verify-2", "verify")
    complete(store, a, verify2, deployment_action_id="deploy-1")
    store.release_deployment_slot(a["job_id"], a["owner_id"], 1, "deploy-1", "verify-2")
    assert store.deployment_slot() is None
    assert intent(store, b, "deploy-2", "deploy")["state"] == "INTENDED"


def test_failed_verification_requires_same_job_rollback_and_new_verification(tmp_path):
    now = [1000.0]
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        clock=lambda: now[0],
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    job = owned(store, lease=1)
    deploy = intent(store, job, "deploy-1", "deploy")
    complete(store, job, deploy)
    failed_verify = intent(store, job, "verify-1", "verify")
    complete(store, job, failed_verify, "failed", deployment_action_id="deploy-1")
    now[0] += 2
    successor = store.claim(job["job_id"], "worker-2", 60)
    assert store.deployment_slot()["action_id"] == "deploy-1"
    assert any(e["kind"] == "deployment_owner_transferred" for e in store.events(job["job_id"]))
    with pytest.raises(RemediationConflict):
        store.close_job(job["job_id"], successor["owner_id"], 2, "REPAIR_FAILED")
    rollback = intent(store, successor, "rollback-1", "rollback")
    complete(store, successor, rollback)
    assert store.deployment_slot()["action_id"] == "rollback-1"
    verify = intent(store, successor, "verify-2", "verify")
    complete(store, successor, verify, deployment_action_id="rollback-1")
    store.release_deployment_slot(job["job_id"], successor["owner_id"], 2, "rollback-1", "verify-2")
    assert (
        store.close_job(job["job_id"], successor["owner_id"], 2, "DEPLOYMENT_FAILED_ROLLED_BACK")[
            "status"
        ]
        == "DEPLOYMENT_FAILED_ROLLED_BACK"
    )


def test_attempt_and_action_and_stage_bounds(tmp_path):
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        max_attempts=1,
        max_actions=1,
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    job = owned(store)
    action = intent(store, job)
    with pytest.raises(RemediationLimit):
        intent(store, job, "action-2")
    for x in range(8):
        store.append_stage(job["job_id"], job["owner_id"], 1, "observation", {"index": x})
    with pytest.raises(RemediationLimit):
        store.append_stage(job["job_id"], job["owner_id"], 1, "observation", {})
    complete(store, job, action)
    store.release(job["job_id"], job["owner_id"], 1)
    with pytest.raises(RemediationLimit):
        store.claim(job["job_id"], "worker-2", 60)


def test_terminal_job_cannot_recursively_restart_and_passing_stage_is_not_repaired(tmp_path):
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    job = owned(store)
    store.append_stage(job["job_id"], job["owner_id"], 1, "tests_passed", {})
    with pytest.raises(RemediationConflict):
        store.close_job(job["job_id"], job["owner_id"], 1, "REPAIRED_AND_VERIFIED")
    store.close_job(job["job_id"], job["owner_id"], 1, "HUMAN_REVIEW_REQUIRED")
    repeated = store.register_incident("incident-2", incident("incident-2"), HASH)
    assert repeated["job_id"] == job["job_id"] and repeated["status"] == "HUMAN_REVIEW_REQUIRED"
    with pytest.raises(RemediationConflict):
        store.claim(job["job_id"], "worker-2", 60)


@pytest.mark.parametrize(
    "mutation",
    [
        "UPDATE jobs SET owner_generation=9",
        "UPDATE jobs SET lease_until=99999999999",
        "UPDATE events SET digest='substituted' WHERE sequence=1",
        "UPDATE reports SET original=X'00'",
        "DELETE FROM events WHERE sequence=1",
        "UPDATE actions SET owner_id='different'",
    ],
)
def test_projection_or_chain_substitution_fails_closed(tmp_path, mutation):
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    job = owned(store)
    intent(store, job)
    with sqlite3.connect(store.path) as conn:
        conn.execute(mutation)
    with pytest.raises((RemediationConflict, ValueError)):
        store.snapshot(job["job_id"])


def test_actual_process_death_after_intent_reopen_never_repeats_effect(tmp_path):
    path = tmp_path / "registry.sqlite"
    store = RemediationStore(path, writer_lock=generation_writer_lock(path))
    job = store.register_incident("incident-1", incident(), HASH)
    desc_file = tmp_path / "descriptor.json"
    child_job = {**job, "owner_id": "child-worker", "owner_generation": 1}
    desc_file.write_bytes(canonical(descriptor(child_job)))
    script = """
import sys,json,os
from pathlib import Path
from gov_webui.remediation_store import RemediationStore
s=RemediationStore(Path(sys.argv[1]),writer_lock=__import__("writer_fixtures").generation_writer_lock(Path(sys.argv[1])))
j=s.claim(sys.argv[2],'child-worker',1)
s.record_action_intent(j['job_id'],'child-worker',1,'action-1','agent',json.loads(Path(sys.argv[3]).read_bytes()))
os._exit(17)
"""
    child = subprocess.run(
        [sys.executable, "-c", script, str(path), job["job_id"], str(desc_file)],
        timeout=5,
        capture_output=True,
    )
    assert child.returncode == 17, child.stderr.decode()
    reopened = RemediationStore(
        path, clock=lambda: 9999999999, writer_lock=generation_writer_lock(path)
    )
    action = reopened.action("action-1")
    with pytest.raises(RemediationConflict):
        reopened.claim(job["job_id"], "new-worker", 60)
    reopened.reconcile_action(
        "action-1", "independent-terminal-receipt", result(action, "cancelled")
    )
    successor = reopened.claim(job["job_id"], "new-worker", 60)
    assert successor["owner_generation"] == 2
    assert len(reopened.actions(job["job_id"])) == 1
    assert reopened.original_incident("incident-1") == incident()


def test_sqlite_connections_release_without_gc(tmp_path):
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    job = owned(store)
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(300):
        store.snapshot(job["job_id"])
        store.jobs()
        store.owner_active(job["job_id"], job["owner_id"], 1)
    assert len(os.listdir("/proc/self/fd")) <= before + 1


def test_global_coding_slot_two_concurrent_incidents_exactly_one_intent(tmp_path):
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    a = owned(store)
    b = owned(store, report="incident-2", occurrence="gen-2", owner="worker-2")

    def start(job):
        try:
            return intent(store, job, "agent-" + job["owner_id"], "agent")
        except RemediationConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(start, [a, b]))
    assert sum(x is not None for x in results) == 1
    winner = next(x for x in results if x)
    winner_job = a if winner["job_id"] == a["job_id"] else b
    other = b if winner_job == a else a
    assert store.coding_slot()["action_id"] == winner["action_id"]
    assert intent(store, winner_job, winner["action_id"], "agent") == winner
    completed = complete(store, winner_job, winner)
    assert completed["state"] == "TERMINAL" and store.coding_slot() is None
    later = intent(store, other, "agent-later", "agent")
    assert store.coding_slot()["action_id"] == later["action_id"]
    # A lost-ack terminal duplicate cannot reserve/release somebody else's slot.
    assert intent(store, winner_job, winner["action_id"], "agent")["state"] == "TERMINAL"
    assert store.coding_slot()["action_id"] == later["action_id"]


def test_native_unproven_work_retains_coding_slot_after_owner_process_dead(tmp_path):
    now = [1000.0]
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        clock=lambda: now[0],
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    a = owned(store, lease=1)
    b = owned(store, report="incident-2", occurrence="gen-2", owner="worker-2")
    action = intent(store, a)
    complete(store, a, action, "uncertain", pending_provider_dispatch=HASH)
    now[0] += 2
    assert not store.owner_active(a["job_id"], a["owner_id"], 1)
    with pytest.raises(RemediationConflict):
        intent(store, b, "agent-b", "agent")
    with pytest.raises(RemediationConflict):
        store.reconcile_action(
            action["action_id"],
            "process-only-terminal",
            result(action, "cancelled", provider_executions_closed=False),
        )
    assert store.coding_slot()["action_id"] == action["action_id"]
    store.reconcile_action(
        action["action_id"],
        "exact-native-closure",
        result(action, "cancelled", provider_executions_closed=True),
    )
    assert store.coding_slot() is None
    assert intent(store, b, "agent-b", "agent")["state"] == "INTENDED"


def repaired_chain(store, job, *, missing_agent=False, substitute=None):
    common = {"candidate_inventory_digest": HASH}
    facts = {
        "reproduce": {"baseline_reproduced": True, "fixed_reproducer_digest": HASH},
        "agent": {
            **common,
            "witness_digest": HASH,
            "new_regression_witness": True,
            "baseline_witness_failed": True,
        },
        "qualify": {
            **common,
            "witness_digest": HASH,
            "regression_passed": True,
            "frozen_suites_passed": True,
            "baseline_witness_failed": True,
        },
        "build": {**common, "source_revision": "c" * 40, "image": HASH},
        "deploy": {},
        "verify": {"deployment_action_id": "deploy-1"},
    }
    if substitute:
        kind, key, value = substitute
        facts[kind][key] = value
    for kind in ["reproduce", "agent", "qualify", "build", "deploy", "verify"]:
        if kind == "agent" and missing_agent:
            continue
        action = intent(store, job, kind + "-1", kind)
        complete(store, job, action, **facts[kind])
    # Direct release correctly refuses substituted deployed bindings. For other
    # faults, closure still independently checks the whole chain after release.
    store.release_deployment_slot(job["job_id"], job["owner_id"], 1, "deploy-1", "verify-1")


def test_no_agent_or_regression_artifact_receipts_cannot_close_repaired(tmp_path):
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    job = owned(store)
    repaired_chain(store, job, missing_agent=True)
    with pytest.raises(RemediationConflict):
        store.close_job(job["job_id"], job["owner_id"], 1, "REPAIRED_AND_VERIFIED")


@pytest.mark.parametrize(
    "substitute",
    [
        ("reproduce", "fixed_reproducer_digest", None),
        ("agent", "new_regression_witness", False),
        ("agent", "baseline_witness_failed", False),
        ("qualify", "frozen_suites_passed", False),
        ("qualify", "witness_digest", "sha256:" + "d" * 64),
        ("build", "candidate_inventory_digest", "sha256:" + "d" * 64),
        ("build", "image", "sha256:" + "d" * 64),
        ("verify", "source_revision", "d" * 40),
        ("verify", "image", "sha256:" + "d" * 64),
        ("verify", "target_id", "different-target"),
        (
            "verify",
            "verification",
            {
                "identity_matches": True,
                "ready": True,
                "history_preserved": True,
                "input_preserved": True,
                "reproducer_passed": True,
                "unrelated_project_passed": False,
            },
        ),
    ],
)
def test_repaired_closure_requires_exact_receipt_chain(tmp_path, substitute):
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    job = owned(store)
    with pytest.raises((RemediationConflict, ValueError)):
        repaired_chain(store, job, substitute=substitute)
        store.close_job(job["job_id"], job["owner_id"], 1, "REPAIRED_AND_VERIFIED")


def test_exact_independent_receipt_chain_closes_once_and_expected_behavior_is_terminal(tmp_path):
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    job = owned(store)
    repaired_chain(store, job)
    assert (
        store.close_job(job["job_id"], job["owner_id"], 1, "REPAIRED_AND_VERIFIED")["status"]
        == "REPAIRED_AND_VERIFIED"
    )
    other = owned(store, report="incident-2", occurrence="gen-2", owner="worker-2")
    assert (
        store.close_job(other["job_id"], other["owner_id"], 1, "EXPECTED_BEHAVIOR")["status"]
        == "EXPECTED_BEHAVIOR"
    )


def test_exhausted_attempts_without_effects_become_durable_human_review(tmp_path):
    now = [1000.0]
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        max_attempts=1,
        clock=lambda: now[0],
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    job = owned(store)
    original = store.original_incident("incident-1")
    now[0] += 61
    with pytest.raises(RemediationLimit):
        store.claim(job["job_id"], "worker-2", 60)
    reviewed = store.require_budget_review(job["job_id"], "operator-budget-review")
    assert reviewed["status"] == "HUMAN_REVIEW_REQUIRED" and reviewed["owner_id"] is None
    assert reviewed["attempts"] == reviewed["owner_generation"] == 1
    assert store.actions(job["job_id"]) == [] and store.original_incident("incident-1") == original
    events = store.events(job["job_id"])
    assert events[-1]["kind"] == "attempt_budget_review_required"
    assert events[-1]["facts"]["reviewer_id"] == "operator-budget-review"
    assert events[-1]["facts"]["attempts"] == events[-1]["facts"]["max_attempts"] == 1
    assert store.require_budget_review(job["job_id"], "operator-budget-review") == reviewed
    assert store.events(job["job_id"]) == events
    reopened = RemediationStore(
        store.path,
        max_attempts=1,
        clock=lambda: now[0],
        writer_lock=generation_writer_lock(store.path),
    )
    assert reopened.snapshot(job["job_id"]) == reviewed
    with pytest.raises(RemediationConflict):
        reopened.claim(job["job_id"], "worker-3", 60)


@pytest.mark.parametrize(
    "case", ["active-owner", "unused-budget", "released-under-budget", "different-terminal"]
)
def test_budget_review_refuses_wrong_admission_state_without_mutation(tmp_path, case):
    now = [1000.0]
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        max_attempts=2 if case == "released-under-budget" else 1,
        clock=lambda: now[0],
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    job = (
        store.register_incident("incident-1", incident(), HASH)
        if case == "unused-budget"
        else owned(store)
    )
    if case == "released-under-budget":
        store.release(job["job_id"], "worker-1", 1)
    if case == "different-terminal":
        store.close_job(job["job_id"], "worker-1", 1, "NOT_REPRODUCED")
    if case != "active-owner":
        now[0] += 61
    before, events = store.snapshot(job["job_id"]), store.events(job["job_id"])
    with pytest.raises(RemediationConflict):
        store.require_budget_review(job["job_id"], "operator-review")
    assert store.snapshot(job["job_id"]) == before and store.events(job["job_id"]) == events


@pytest.mark.parametrize("state", ["INTENDED", "UNCERTAIN", "TERMINAL_DEPLOY"])
def test_budget_review_never_drops_unsettled_action_or_deployment_custody(tmp_path, state):
    now = [1000.0]
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        max_attempts=1,
        clock=lambda: now[0],
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    job = owned(store)
    action = intent(store, job, kind="deploy" if state == "TERMINAL_DEPLOY" else "agent")
    if state == "UNCERTAIN":
        complete(store, job, action, "uncertain")
    if state == "TERMINAL_DEPLOY":
        complete(store, job, action)
    now[0] += 61
    before, events = store.snapshot(job["job_id"]), store.events(job["job_id"])
    old_action = store.action(action["action_id"])
    coding, deploy = store.coding_slot(), store.deployment_slot()
    with pytest.raises(RemediationConflict):
        store.require_budget_review(job["job_id"], "operator-review")
    assert store.snapshot(job["job_id"]) == before and store.events(job["job_id"]) == events
    assert store.action(action["action_id"]) == old_action
    assert store.coding_slot() == coding and store.deployment_slot() == deploy


def test_budget_review_preserves_other_job_coding_slot(tmp_path):
    now = [1000.0]
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        max_attempts=1,
        clock=lambda: now[0],
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    empty = owned(store)
    other = owned(store, report="incident-2", occurrence="gen-2", owner="worker-2")
    action = intent(store, other, "other-agent")
    now[0] += 61
    assert (
        store.require_budget_review(empty["job_id"], "operator-review")["status"]
        == "HUMAN_REVIEW_REQUIRED"
    )
    assert store.coding_slot() == store.action(action["action_id"])
    assert store.snapshot(other["job_id"])["status"] == "OPEN"


def test_budget_review_uses_immutable_store_limit_and_rejects_conflicting_reviewer(tmp_path):
    now = [1000.0]
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        max_attempts=1,
        clock=lambda: now[0],
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    job = owned(store)
    now[0] += 61
    before = store.events(job["job_id"])
    store.max_attempts = 2
    with pytest.raises(RemediationConflict):
        store.require_budget_review(job["job_id"], "reviewer-1")
    store.max_attempts = 1
    assert store.events(job["job_id"]) == before
    store.require_budget_review(job["job_id"], "reviewer-1")
    closed_events = store.events(job["job_id"])
    with pytest.raises(RemediationConflict):
        store.require_budget_review(job["job_id"], "reviewer-2")
    assert store.events(job["job_id"]) == closed_events


def test_concurrent_identical_budget_reviews_close_once(tmp_path):
    now = [1000.0]
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        max_attempts=1,
        clock=lambda: now[0],
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    job = owned(store)
    now[0] += 61
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda _: store.require_budget_review(job["job_id"], "reviewer-1"), range(2))
        )
    assert results[0] == results[1]
    assert (
        sum(
            event["kind"] == "attempt_budget_review_required"
            for event in store.events(job["job_id"])
        )
        == 1
    )
    assert results[0]["attempts"] == results[0]["owner_generation"] == 1


def test_budget_review_survives_child_loss_after_commit_before_acknowledgement(tmp_path):
    now = [1000.0]
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        max_attempts=1,
        clock=lambda: now[0],
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    job = owned(store)
    script = """import os,sys
from pathlib import Path
from gov_webui.remediation_store import RemediationStore
store=RemediationStore(Path(sys.argv[1]),max_attempts=1,clock=lambda:1061.0,writer_lock=__import__("writer_fixtures").generation_writer_lock(Path(sys.argv[1])))
store.require_budget_review(sys.argv[2],"reviewer-1")
os._exit(73)
"""
    child = subprocess.run(
        [sys.executable, "-c", script, str(store.path), job["job_id"]],
        capture_output=True,
        timeout=5,
    )
    assert child.returncode == 73
    now[0] += 61
    reopened = RemediationStore(
        store.path,
        max_attempts=1,
        clock=lambda: now[0],
        writer_lock=generation_writer_lock(store.path),
    )
    snapshot = reopened.snapshot(job["job_id"])
    events = reopened.events(job["job_id"])
    assert snapshot["status"] == "HUMAN_REVIEW_REQUIRED"
    assert reopened.require_budget_review(job["job_id"], "reviewer-1") == snapshot
    assert reopened.events(job["job_id"]) == events


def test_budget_review_audit_rejects_altered_budget_receipt(tmp_path):
    now = [1000.0]
    store = RemediationStore(
        tmp_path / "registry.sqlite",
        max_attempts=1,
        clock=lambda: now[0],
        writer_lock=generation_writer_lock(tmp_path / "registry.sqlite"),
    )
    job = owned(store)
    now[0] += 61
    store.require_budget_review(job["job_id"], "reviewer-1")
    event = store.events(job["job_id"])[-1]
    event["facts"]["max_attempts"] = 2
    raw = canonical(event)
    with store._connect() as connection:
        connection.execute(
            "UPDATE events SET record=?,digest=? WHERE job_id=? AND sequence=?",
            (raw, content_digest(raw), job["job_id"], event["sequence"]),
        )
    with pytest.raises(RemediationConflict):
        store.snapshot(job["job_id"])
