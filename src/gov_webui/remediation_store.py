# SPDX-License-Identifier: Apache-2.0
"""Durable remediation ownership and exact action custody, never authority law.

Only trusted controllers use this API. Reports and model proposals cannot select
policy, declare execution dead, or release an uncertain deployment slot. C1 and
Docket authorization/custody remain separate requirements at the effect boundary.
"""

from __future__ import annotations

import sqlite3
import re
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from gov_webui.writer_lock import WriterLock, writer_transaction, writer_scope

from gov_webui.remediation_policy import canonical, content_digest, identity, strict_json
from gov_webui.sqlite_connection import ScopedConnection


class RemediationConflict(ValueError):
    """Identity, ownership, transition or immutable receipt disagrees."""


class RemediationLimit(RemediationConflict):
    pass


ACTION_KINDS = frozenset({"agent", "reproduce", "qualify", "build", "deploy", "verify", "rollback"})
TERMINAL_STATES = frozenset(
    {
        "REPAIRED_AND_VERIFIED",
        "REPAIR_FAILED",
        "DEPLOYMENT_FAILED_ROLLED_BACK",
        "NOT_REPRODUCED",
        "EXTERNAL_FAILURE",
        "EXPECTED_BEHAVIOR",
        "HUMAN_REVIEW_REQUIRED",
        "INDETERMINATE",
    }
)
PLAN_FIELDS = {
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


def _digest(value: Any) -> str:
    if not isinstance(value, str) or not value.startswith("sha256:") or len(value) != 71:
        raise RemediationConflict("expected exact SHA256 digest")
    try:
        int(value[7:], 16)
    except ValueError as exc:
        raise RemediationConflict("invalid digest") from exc
    if value != value.lower():
        raise RemediationConflict("noncanonical digest")
    return value


def _int(value: Any, maximum: int = 1_000_000) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise RemediationConflict("invalid positive integer")
    return value


class RemediationStore:
    writer_path_attributes = ("path",)

    def __init__(
        self,
        path: Path,
        *,
        max_attempts: int = 3,
        max_actions: int = 64,
        max_event_bytes: int = 64_000,
        max_incident_bytes: int = 64_000,
        clock: Callable[[], float] = time.time,
        writer_lock: WriterLock | None = None,
    ):
        self.path = Path(path)
        from gov_webui.writer_placement import validate_captured_lock

        validate_captured_lock(self.path, writer_lock)
        self.writer_lock = writer_lock
        self.max_attempts = _int(max_attempts)
        self.max_actions = _int(max_actions)
        self.max_event_bytes = _int(max_event_bytes, 64_000)
        self.max_incident_bytes = _int(max_incident_bytes, 64_000)
        self.clock = clock
        self._initialize()

    @writer_transaction
    def _initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY, occurrence_key TEXT NOT NULL UNIQUE,
                    project_id TEXT NOT NULL, session_id TEXT NOT NULL, occurrence_id TEXT NOT NULL,
                    incident_digest TEXT NOT NULL, original_report_id TEXT NOT NULL,
                    policy_digest TEXT NOT NULL, status TEXT NOT NULL,
                    owner_id TEXT, owner_generation INTEGER NOT NULL DEFAULT 0,
                    lease_until REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS reports (
                    report_id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(job_id),
                    original BLOB NOT NULL, digest TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (
                    job_id TEXT NOT NULL REFERENCES jobs(job_id), sequence INTEGER NOT NULL,
                    record BLOB NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(job_id, sequence));
                CREATE TABLE IF NOT EXISTS actions (
                    action_id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(job_id),
                    owner_id TEXT NOT NULL, owner_generation INTEGER NOT NULL, kind TEXT NOT NULL,
                    descriptor BLOB NOT NULL, detail_digest TEXT NOT NULL, plan_digest TEXT NOT NULL,
                    state TEXT NOT NULL, result BLOB, result_digest TEXT);
                CREATE TABLE IF NOT EXISTS reconciliations (
                    reconciliation_id TEXT PRIMARY KEY, action_id TEXT NOT NULL REFERENCES actions(action_id),
                    result BLOB NOT NULL, digest TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS deploy_slot (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    action_id TEXT NOT NULL UNIQUE REFERENCES actions(action_id));
                CREATE TABLE IF NOT EXISTS coding_slot (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    action_id TEXT NOT NULL UNIQUE REFERENCES actions(action_id));
            """)
            conn.execute("BEGIN IMMEDIATE")
            settings = canonical(
                {
                    "schema": "marginalia.remediation-store/v1",
                    "max_attempts": self.max_attempts,
                    "max_actions": self.max_actions,
                    "max_event_bytes": self.max_event_bytes,
                    "max_incident_bytes": self.max_incident_bytes,
                }
            ).decode()
            conn.execute("INSERT OR IGNORE INTO metadata VALUES ('settings', ?)", (settings,))
            if (
                conn.execute("SELECT value FROM metadata WHERE key='settings'").fetchone()[0]
                != settings
            ):
                raise RemediationConflict("existing store bound to different limits/schema")
        self.path.chmod(0o600)

    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        database = self.path.resolve().as_uri() + "?mode=ro" if read_only else self.path
        conn = sqlite3.connect(
            database, uri=read_only, isolation_level=None, timeout=2, factory=ScopedConnection
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            if read_only:
                conn.execute("PRAGMA query_only=ON")
            else:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=FULL")
            return conn
        except BaseException:
            conn.close()
            raise

    @contextmanager
    def _transaction(self):
        from gov_webui.writer_lock import WriterLockRequired

        if self.writer_lock is None:
            raise WriterLockRequired("RemediationStore transaction requires writer_lock")
        with writer_scope(self), self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def _time(self) -> str:
        return datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()

    def _bounded(self, value: Any) -> bytes:
        encoded = canonical(value)
        if len(encoded) > self.max_event_bytes:
            raise RemediationLimit("event/detail size limit")
        strict_json(encoded, self.max_event_bytes)
        return encoded

    @staticmethod
    def _job(conn, job_id: str) -> dict:
        row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (identity(job_id),)).fetchone()
        if row is None:
            raise RemediationConflict("unknown job")
        return dict(row)

    def _owner(self, conn, job_id: str, owner_id: str, generation: int) -> dict:
        job = self._job(conn, job_id)
        _int(generation)
        identity(owner_id)
        if (
            job["status"] != "OPEN"
            or job["owner_id"] != owner_id
            or job["owner_generation"] != generation
            or job["lease_until"] <= self.clock()
        ):
            raise RemediationConflict("inactive or stale owner fence")
        self._audit(conn, job_id)
        return job

    @staticmethod
    def _action(conn, action_id: str) -> dict:
        row = conn.execute(
            "SELECT * FROM actions WHERE action_id=?", (identity(action_id),)
        ).fetchone()
        if row is None:
            raise RemediationConflict("unknown action")
        result = dict(row)
        result["descriptor"] = strict_json(bytes(result["descriptor"]))
        result["result"] = (
            strict_json(bytes(result["result"])) if result["result"] is not None else None
        )
        if (
            content_digest(canonical(result["descriptor"]["plan"])) != result["plan_digest"]
            or content_digest(canonical(result["descriptor"]["plan"]["detail"]))
            != result["detail_digest"]
        ):
            raise RemediationConflict("action identity digest mismatch")
        if (
            result["result"] is not None
            and content_digest(canonical(result["result"])) != result["result_digest"]
        ):
            raise RemediationConflict("action result digest mismatch")
        return result

    @writer_transaction
    def _append(
        self, conn, job_id: str, kind: str, facts: dict, generation: int | None = None
    ) -> None:
        job = self._job(conn, job_id)
        previous = conn.execute(
            "SELECT sequence,digest FROM events WHERE job_id=? ORDER BY sequence DESC LIMIT 1",
            (job_id,),
        ).fetchone()
        sequence = previous["sequence"] + 1 if previous else 1
        event = {
            "schema": "marginalia.remediation-event/v1",
            "job_id": job_id,
            "sequence": sequence,
            "previous": previous["digest"] if previous else None,
            "kind": identity(kind),
            "facts": facts,
            "owner_generation": generation,
            "incident_digest": job["incident_digest"],
            "policy_digest": job["policy_digest"],
            "observed_at": self._time(),
        }
        encoded = self._bounded(event)
        conn.execute(
            "INSERT INTO events VALUES (?,?,?,?)",
            (job_id, sequence, encoded, content_digest(encoded)),
        )
        conn.execute("UPDATE jobs SET updated_at=? WHERE job_id=?", (event["observed_at"], job_id))

    def _audit(self, conn, job_id: str) -> None:
        job = self._job(conn, job_id)
        previous = None
        rows = conn.execute(
            "SELECT * FROM events WHERE job_id=? ORDER BY sequence", (job_id,)
        ).fetchall()
        projection = {
            "owner_id": None,
            "owner_generation": 0,
            "lease_until": 0,
            "attempts": 0,
            "status": "OPEN",
        }
        expected_actions = {}
        expected_slot = None
        expected_coding_slot = None
        report_ids = set()
        for sequence, row in enumerate(rows, 1):
            encoded = bytes(row["record"])
            event = strict_json(encoded, self.max_event_bytes)
            if (
                row["sequence"] != sequence
                or event["sequence"] != sequence
                or event["previous"] != previous
                or event["job_id"] != job_id
                or event["incident_digest"] != job["incident_digest"]
                or event["policy_digest"] != job["policy_digest"]
                or canonical(event) != encoded
                or content_digest(encoded) != row["digest"]
            ):
                raise RemediationConflict("append-only event chain disagrees")
            previous = row["digest"]
            facts = event["facts"]
            kind = event["kind"]
            generation = event["owner_generation"]
            if kind == "incident_registered":
                report_ids.add(facts["report_id"])
                if sequence == 1 and (
                    facts["report_id"] != job["original_report_id"]
                    or facts["report_digest"] != job["incident_digest"]
                ):
                    raise RemediationConflict("original incident binding disagrees")
            elif kind == "user_repair_requested":
                request = facts["request"]
                _digest(facts["request_sha256"])
                report = conn.execute(
                    "SELECT * FROM reports WHERE report_id=? AND job_id=?",
                    (request["incident_id"], job_id),
                ).fetchone()
                if (
                    set(facts) != {"request_sha256", "request"}
                    or report is None
                    or request["report_sha256"] != report["digest"].removeprefix("sha256:")
                    or request["disposition"] != "REQUESTED"
                    or (request["project_id"], request["session_id"], request["occurrence_id"])
                    != (job["project_id"], job["session_id"], job["occurrence_id"])
                    or request["initiator"]
                    != {
                        "kind": "household_session",
                        "id": job["session_id"],
                        "channel": "household_ui",
                    }
                ):
                    raise RemediationConflict("user request provenance differs")
            elif kind == "source_reconciliation_prepared":
                self._validate_source_reconciliation(conn, job_id, facts)
            elif kind == "owner_claimed":
                if generation != projection["owner_generation"] + 1:
                    raise RemediationConflict("ownership generation chain disagrees")
                projection.update(
                    owner_id=facts["owner_id"],
                    owner_generation=generation,
                    lease_until=facts["lease_until"],
                    attempts=projection["attempts"] + 1,
                )
            elif kind == "owner_renewed":
                if (
                    generation != projection["owner_generation"]
                    or facts["owner_id"] != projection["owner_id"]
                ):
                    raise RemediationConflict("lease renewal fence chain disagrees")
                projection["lease_until"] = facts["lease_until"]
            elif kind in ("owner_released", "job_closed"):
                if (
                    generation != projection["owner_generation"]
                    or facts["owner_id"] != projection["owner_id"]
                ):
                    raise RemediationConflict("owner closure fence chain disagrees")
                projection.update(owner_id=None, lease_until=0)
                if kind == "job_closed":
                    projection["status"] = facts["status"]
            elif kind == "attempt_budget_review_required":
                settings = strict_json(
                    conn.execute("SELECT value FROM metadata WHERE key='settings'")
                    .fetchone()[0]
                    .encode()
                )
                fields = {
                    "reviewer_id",
                    "attempts",
                    "max_attempts",
                    "previous_owner_id",
                    "previous_lease_until",
                    "lease_checked_at",
                    "status",
                    "unresolved_effects",
                }
                identity(facts.get("reviewer_id"))
                if (
                    set(facts) != fields
                    or projection["status"] != "OPEN"
                    or generation != projection["owner_generation"]
                    or facts["previous_owner_id"] != projection["owner_id"]
                    or facts["previous_lease_until"] != projection["lease_until"]
                    or type(facts["attempts"]) is not int
                    or facts["attempts"] != projection["attempts"]
                    or type(facts["max_attempts"]) is not int
                    or facts["max_attempts"] != settings["max_attempts"]
                    or facts["attempts"] < facts["max_attempts"]
                    or type(facts["lease_checked_at"]) not in {int, float}
                    or projection["lease_until"] > facts["lease_checked_at"]
                    or facts["status"] != "HUMAN_REVIEW_REQUIRED"
                    or facts["unresolved_effects"] is not False
                    or any(a["state"] != "TERMINAL" for a in expected_actions.values())
                    or expected_slot is not None
                    or expected_coding_slot is not None
                ):
                    raise RemediationConflict("attempt budget review receipt disagrees")
                projection.update(status="HUMAN_REVIEW_REQUIRED", owner_id=None, lease_until=0)
            elif kind == "action_intended":
                expected_actions[facts["action_id"]] = {
                    "descriptor_digest": facts["descriptor_digest"],
                    "state": "INTENDED",
                    "result": None,
                    "owner_generation": generation,
                    "owner_id": projection["owner_id"],
                    "kind": facts["kind"],
                }
                if facts["kind"] in ("deploy", "rollback"):
                    expected_slot = facts["action_id"]
                elif facts["kind"] == "agent":
                    expected_coding_slot = facts["action_id"]
            elif kind in ("action_result", "action_reconciled"):
                action_projection = expected_actions.get(facts["action_id"])
                if action_projection is None or action_projection["owner_generation"] != generation:
                    raise RemediationConflict("action receipt lacks exact intent")
                action_projection.update(
                    result=facts["result"],
                    state="UNCERTAIN" if facts["result"]["outcome"] == "uncertain" else "TERMINAL",
                )
                if (
                    action_projection["kind"] == "agent"
                    and action_projection["state"] == "TERMINAL"
                ):
                    expected_coding_slot = None
            elif kind in {"deployment_slot_released", "pre_effect_deployment_slot_released"}:
                if expected_slot != facts["action_id"]:
                    raise RemediationConflict("deployment slot release lacks exact intent")
                expected_slot = None
        if not rows:
            raise RemediationConflict("job has no creation evidence")
        if any(job[key] != value for key, value in projection.items()):
            raise RemediationConflict("job projection disagrees with immutable events")
        stored_reports = conn.execute(
            "SELECT report_id,original,digest FROM reports WHERE job_id=?", (job_id,)
        ).fetchall()
        if {r["report_id"] for r in stored_reports} != report_ids:
            raise RemediationConflict("report membership disagrees with immutable events")
        for report in stored_reports:
            if content_digest(bytes(report["original"])) != report["digest"]:
                raise RemediationConflict("immutable incident bytes disagree")
        stored_actions = conn.execute(
            "SELECT action_id FROM actions WHERE job_id=?", (job_id,)
        ).fetchall()
        if {r[0] for r in stored_actions} != set(expected_actions):
            raise RemediationConflict("action membership disagrees with immutable events")
        for row in stored_actions:
            action = self._action(conn, row[0])
            expected = expected_actions[row[0]]
            if content_digest(canonical(action["descriptor"])) != expected[
                "descriptor_digest"
            ] or any(
                action[k] != expected[k]
                for k in ("state", "result", "owner_generation", "owner_id", "kind")
            ):
                raise RemediationConflict("action projection disagrees with immutable events")
        slot = conn.execute(
            "SELECT action_id FROM deploy_slot WHERE action_id IN (SELECT action_id FROM actions WHERE job_id=?)",
            (job_id,),
        ).fetchone()
        if (slot[0] if slot else None) != expected_slot:
            raise RemediationConflict("deployment slot disagrees with immutable events")
        coding_slot = conn.execute(
            "SELECT action_id FROM coding_slot WHERE action_id IN (SELECT action_id FROM actions WHERE job_id=?)",
            (job_id,),
        ).fetchone()
        if (coding_slot[0] if coding_slot else None) != expected_coding_slot:
            raise RemediationConflict("coding slot disagrees with immutable events")

    @writer_transaction
    def register_incident(self, report_id: str, original_bytes: bytes, policy_digest: str) -> dict:
        identity(report_id)
        _digest(policy_digest)
        envelope = strict_json(original_bytes, self.max_incident_bytes)
        if (
            not isinstance(envelope, dict)
            or envelope.get("schema") != "marginalia.incident/v1"
            or envelope.get("incident_id") != report_id
        ):
            raise RemediationConflict("invalid immutable incident identity/schema")
        expected = envelope.get("envelope_sha256")
        without = {k: v for k, v in envelope.items() if k != "envelope_sha256"}
        if expected != content_digest(canonical(without)).removeprefix("sha256:"):
            raise RemediationConflict("incident envelope hash mismatch")
        source = envelope.get("source")
        if not isinstance(source, dict):
            raise RemediationConflict("incident source absent")
        project, session, occurrence = (
            identity(envelope.get("project_id")),
            identity(source.get("session_id")),
            identity(source.get("occurrence_id")),
        )
        if source.get("project_id") != project:
            raise RemediationConflict("incident project scope disagrees")
        occurrence_key = content_digest(canonical([project, session, occurrence]))
        job_id = "remediation-" + occurrence_key[7:]
        digest = content_digest(original_bytes)
        with self._transaction() as conn:
            prior = conn.execute("SELECT * FROM reports WHERE report_id=?", (report_id,)).fetchone()
            if prior:
                if bytes(prior["original"]) != original_bytes or prior["digest"] != digest:
                    raise RemediationConflict("report identity has different immutable bytes")
                job = self._job(conn, prior["job_id"])
                if job["policy_digest"] != policy_digest:
                    raise RemediationConflict("occurrence enrolled under different policy")
                self._audit(conn, job["job_id"])
                return job
            job = conn.execute(
                "SELECT * FROM jobs WHERE occurrence_key=?", (occurrence_key,)
            ).fetchone()
            if job and job["policy_digest"] != policy_digest:
                raise RemediationConflict("occurrence enrolled under different policy")
            if not job:
                now = self._time()
                conn.execute(
                    "INSERT INTO jobs (job_id,occurrence_key,project_id,session_id,occurrence_id,incident_digest,original_report_id,policy_digest,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        job_id,
                        occurrence_key,
                        project,
                        session,
                        occurrence,
                        digest,
                        report_id,
                        policy_digest,
                        "OPEN",
                        now,
                        now,
                    ),
                )
            else:
                self._audit(conn, job_id)
            conn.execute(
                "INSERT INTO reports VALUES (?,?,?,?)", (report_id, job_id, original_bytes, digest)
            )
            self._append(
                conn,
                job_id,
                "incident_registered",
                {"report_id": report_id, "report_digest": digest},
            )
            return self._job(conn, job_id)

    def original_incident(self, report_id: str) -> bytes:
        with self._connect(read_only=True) as conn:
            row = conn.execute(
                "SELECT * FROM reports WHERE report_id=?", (identity(report_id),)
            ).fetchone()
            if row is None:
                raise RemediationConflict("unknown report")
            self._audit(conn, row["job_id"])
            return bytes(row["original"])

    @writer_transaction
    def record_user_request(self, job_id: str, request: dict, digest: str) -> None:
        """Bind explicit initiation to the existing audited job, once per report."""
        _digest(digest)
        with self._transaction() as conn:
            job = self._job(conn, job_id)
            self._audit(conn, job_id)
            if (request["project_id"], request["session_id"], request["occurrence_id"]) != (
                job["project_id"],
                job["session_id"],
                job["occurrence_id"],
            ) or request["disposition"] != "REQUESTED":
                raise RemediationConflict("user request differs from enrolled job")
            facts = {"request_sha256": digest, "request": request}
            for row in conn.execute("SELECT record FROM events WHERE job_id=?", (job_id,)):
                event = strict_json(bytes(row[0]), self.max_event_bytes)
                if (
                    event["kind"] == "user_repair_requested"
                    and event["facts"]["request"]["incident_id"] == request["incident_id"]
                ):
                    if event["facts"] != facts:
                        raise RemediationConflict("user repair request changed")
                    return
            self._append(conn, job_id, "user_repair_requested", facts)

    @staticmethod
    def _validate_source_reconciliation(conn, job_id: str, value: dict):
        if (
            value.get("classification")
            not in {"already_canonical", "upstream_candidate", "local_exception"}
            or value.get("automatic_promotion") is not False
        ):
            raise RemediationConflict("source reconciliation classification invalid")
        actions = [
            RemediationStore._action(conn, r[0])
            for r in conn.execute(
                "SELECT action_id FROM actions WHERE job_id=? ORDER BY rowid", (job_id,)
            )
        ]
        builds = [
            a
            for a in actions
            if a["kind"] == "build"
            and a["state"] == "TERMINAL"
            and a["result"]["outcome"] == "succeeded"
        ]
        qualifications = [
            a
            for a in actions
            if a["kind"] == "qualify"
            and a["state"] == "TERMINAL"
            and a["result"]["outcome"] == "succeeded"
        ]
        if not builds or not qualifications:
            raise RemediationConflict("source reconciliation lacks qualified build")
        build, qualification = builds[-1], qualifications[-1]
        if (
            value.get("deployed_source") != build["result"]["facts"].get("source_revision")
            or value.get("build_receipt") != build["result_digest"]
            or value.get("qualification_receipt") != qualification["result_digest"]
            or value.get("witness_digest") != qualification["result"]["facts"].get("witness_digest")
            or value.get("candidate_inventory_digest")
            != qualification["result"]["facts"].get("candidate_inventory_digest")
            or not value.get("reason")
            or value.get("classification") == "upstream_candidate"
            and not value.get("review_patch")
        ):
            raise RemediationConflict("source reconciliation differs from exact qualified build")

    @writer_transaction
    def record_source_reconciliation(self, job_id: str, value: dict):
        with self._transaction() as conn:
            self._audit(conn, job_id)
            self._validate_source_reconciliation(conn, job_id, value)
            for row in conn.execute("SELECT record FROM events WHERE job_id=?", (job_id,)):
                event = strict_json(bytes(row[0]), self.max_event_bytes)
                if event["kind"] == "source_reconciliation_prepared":
                    if event["facts"] != value:
                        raise RemediationConflict("source reconciliation changed")
                    return
            self._append(conn, job_id, "source_reconciliation_prepared", value)

    @writer_transaction
    def claim(self, job_id: str, owner_id: str, lease_seconds: int) -> dict:
        identity(owner_id)
        _int(lease_seconds, 86400)
        with self._transaction() as conn:
            job = self._job(conn, job_id)
            self._audit(conn, job_id)
            if job["status"] != "OPEN":
                raise RemediationConflict("terminal job cannot restart")
            if job["owner_id"] is not None and job["lease_until"] > self.clock():
                if job["owner_id"] == owner_id:
                    return job  # lost claim acknowledgement, not a new attempt
                raise RemediationConflict("job already owned")
            if conn.execute(
                "SELECT 1 FROM actions WHERE job_id=? AND state IN ('INTENDED','UNCERTAIN')",
                (job_id,),
            ).fetchone():
                raise RemediationConflict("expired lease does not establish execution closure")
            if job["attempts"] >= self.max_attempts:
                raise RemediationLimit("remediation attempt budget exhausted")
            generation = job["owner_generation"] + 1
            lease = self.clock() + lease_seconds
            conn.execute(
                "UPDATE jobs SET owner_id=?,owner_generation=?,lease_until=?,attempts=attempts+1 WHERE job_id=?",
                (owner_id, generation, lease, job_id),
            )
            self._append(
                conn,
                job_id,
                "owner_claimed",
                {"owner_id": owner_id, "lease_until": lease},
                generation,
            )
            slot = conn.execute(
                "SELECT action_id FROM deploy_slot WHERE action_id IN (SELECT action_id FROM actions WHERE job_id=?)",
                (job_id,),
            ).fetchone()
            if slot:
                self._append(
                    conn,
                    job_id,
                    "deployment_owner_transferred",
                    {
                        "action_id": slot[0],
                        "previous_owner_generation": job["owner_generation"],
                        "owner_id": owner_id,
                        "uncertain_effects_repeated": False,
                    },
                    generation,
                )
            return self._job(conn, job_id)

    @writer_transaction
    def renew(self, job_id: str, owner_id: str, generation: int, lease_seconds: int) -> dict:
        _int(lease_seconds, 86400)
        with self._transaction() as conn:
            self._owner(conn, job_id, owner_id, generation)
            lease = self.clock() + lease_seconds
            conn.execute("UPDATE jobs SET lease_until=? WHERE job_id=?", (lease, job_id))
            self._append(
                conn,
                job_id,
                "owner_renewed",
                {"owner_id": owner_id, "lease_until": lease},
                generation,
            )
            return self._job(conn, job_id)

    @writer_transaction
    def require_budget_review(self, job_id: str, reviewer_id: str) -> dict:
        """Record exhausted admission without releasing uncertain effect custody.

        The trusted worker can request review after attempts are spent. Lease
        expiry supplies no effect-death proof: every original action and slot
        must already be settled. This transition grants no new execution.
        """
        identity(reviewer_id)
        with self._transaction() as conn:
            job = self._job(conn, job_id)
            self._audit(conn, job_id)
            settings = strict_json(
                conn.execute("SELECT value FROM metadata WHERE key='settings'")
                .fetchone()[0]
                .encode()
            )
            maximum = settings["max_attempts"]
            if type(maximum) is not int or maximum != self.max_attempts:
                raise RemediationConflict("attempt review differs from immutable store budget")
            if job["status"] != "OPEN":
                if job["status"] == "HUMAN_REVIEW_REQUIRED":
                    events = conn.execute(
                        "SELECT record FROM events WHERE job_id=? ORDER BY sequence DESC", (job_id,)
                    )
                    for row in events:
                        event = strict_json(bytes(row[0]), self.max_event_bytes)
                        if event["kind"] == "attempt_budget_review_required":
                            if event["facts"]["reviewer_id"] == reviewer_id:
                                return job  # same saved review; no new transition
                            break
                raise RemediationConflict("terminal job does not accept a budget review")
            observed = self.clock()
            if job["attempts"] < maximum or job["lease_until"] > observed:
                raise RemediationConflict("attempt budget is not exhausted or owner remains active")
            if conn.execute(
                "SELECT 1 FROM actions WHERE job_id=? AND state!='TERMINAL'", (job_id,)
            ).fetchone():
                raise RemediationConflict("budget review cannot drop unresolved action custody")
            for table in ("coding_slot", "deploy_slot"):
                if conn.execute(
                    f"SELECT 1 FROM {table} WHERE action_id IN (SELECT action_id FROM actions WHERE job_id=?)",
                    (job_id,),
                ).fetchone():
                    raise RemediationConflict("budget review cannot drop an occupied effect slot")
            facts = {
                "reviewer_id": reviewer_id,
                "attempts": job["attempts"],
                "max_attempts": maximum,
                "previous_owner_id": job["owner_id"],
                "previous_lease_until": job["lease_until"],
                "lease_checked_at": observed,
                "status": "HUMAN_REVIEW_REQUIRED",
                "unresolved_effects": False,
            }
            conn.execute(
                "UPDATE jobs SET status='HUMAN_REVIEW_REQUIRED',owner_id=NULL,lease_until=0 WHERE job_id=?",
                (job_id,),
            )
            self._append(
                conn, job_id, "attempt_budget_review_required", facts, job["owner_generation"]
            )
            return self._job(conn, job_id)

    @writer_transaction
    def release(self, job_id: str, owner_id: str, generation: int) -> dict:
        with self._transaction() as conn:
            self._owner(conn, job_id, owner_id, generation)
            if conn.execute(
                "SELECT 1 FROM actions WHERE job_id=? AND state IN ('INTENDED','UNCERTAIN')",
                (job_id,),
            ).fetchone():
                raise RemediationConflict("unresolved action must retain ownership")
            conn.execute("UPDATE jobs SET owner_id=NULL,lease_until=0 WHERE job_id=?", (job_id,))
            self._append(conn, job_id, "owner_released", {"owner_id": owner_id}, generation)
            return self._job(conn, job_id)

    def owner_active(self, job_id: str, owner_id: str, generation: int) -> bool:
        with self._connect(read_only=True) as conn:
            try:
                self._owner(conn, job_id, owner_id, generation)
                return True
            except RemediationConflict:
                return False

    @writer_transaction
    def append_stage(
        self, job_id: str, owner_id: str, generation: int, kind: str, facts: dict
    ) -> None:
        if not isinstance(facts, dict):
            raise RemediationConflict("stage facts must be an object")
        with self._transaction() as conn:
            self._owner(conn, job_id, owner_id, generation)
            stages = sum(
                strict_json(bytes(row[0]), self.max_event_bytes)["kind"].startswith("stage_")
                for row in conn.execute("SELECT record FROM events WHERE job_id=?", (job_id,))
            )
            if stages >= self.max_actions * 8:
                raise RemediationLimit("stage count budget exhausted")
            self._append(conn, job_id, "stage_" + identity(kind), facts, generation)

    @writer_transaction
    def record_action_intent(
        self,
        job_id: str,
        owner_id: str,
        generation: int,
        action_id: str,
        kind: str,
        descriptor: dict,
    ) -> dict:
        identity(action_id)
        if (
            kind not in ACTION_KINDS
            or not isinstance(descriptor, dict)
            or set(descriptor) != {"plan", "producer"}
        ):
            raise RemediationConflict("unrecognized exact action descriptor")
        plan = descriptor["plan"]
        if (
            not isinstance(plan, dict)
            or set(plan) != PLAN_FIELDS
            or plan["schema"] != "marginalia.remediation-action-plan/v1"
        ):
            raise RemediationConflict("unrecognized action plan schema")
        if (
            not isinstance(plan["detail"], dict)
            or not isinstance(descriptor["producer"], dict)
            or not descriptor["producer"]
        ):
            raise RemediationConflict("action detail and exact producer required")
        encoded = self._bounded(descriptor)
        with self._transaction() as conn:
            job = self._owner(conn, job_id, owner_id, generation)
            if (
                plan["job_id"] != job_id
                or plan["action_id"] != action_id
                or plan["action_kind"] != kind
                or type(plan["owner_generation"]) is not int
                or plan["owner_generation"] != generation
                or plan["incident_digest"] != job["incident_digest"]
                or plan["policy_digest"] != job["policy_digest"]
            ):
                raise RemediationConflict("action does not bind exact job/owner/incident/policy")
            for key in (
                "admission_digest",
                "incident_digest",
                "policy_digest",
                "executor_profile_digest",
                "limits_digest",
            ):
                _digest(plan[key])
            identity(plan["subject"])
            identity(plan["scope"])
            prior = conn.execute("SELECT * FROM actions WHERE action_id=?", (action_id,)).fetchone()
            if prior:
                if (
                    bytes(prior["descriptor"]) != encoded
                    or prior["job_id"] != job_id
                    or prior["owner_id"] != owner_id
                    or prior["owner_generation"] != generation
                    or prior["kind"] != kind
                ):
                    raise RemediationConflict("action identity already bound differently")
                return self._action(conn, action_id)
            if (
                conn.execute("SELECT COUNT(*) FROM actions WHERE job_id=?", (job_id,)).fetchone()[0]
                >= self.max_actions
            ):
                raise RemediationLimit("action count budget exhausted")
            slot = conn.execute("SELECT action_id FROM deploy_slot").fetchone()
            if kind in ("deploy", "rollback") and slot:
                predecessor = self._action(conn, slot[0])
                if (
                    kind != "rollback"
                    or predecessor["job_id"] != job_id
                    or predecessor["state"] != "TERMINAL"
                    or predecessor["kind"] != "deploy"
                ):
                    raise RemediationConflict("global deployment slot remains occupied")
            if kind == "agent" and conn.execute("SELECT 1 FROM coding_slot").fetchone():
                raise RemediationConflict("global coding slot remains occupied")
            conn.execute(
                "INSERT INTO actions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    action_id,
                    job_id,
                    owner_id,
                    generation,
                    kind,
                    encoded,
                    content_digest(canonical(plan["detail"])),
                    content_digest(canonical(plan)),
                    "INTENDED",
                    None,
                    None,
                ),
            )
            if kind in ("deploy", "rollback"):
                conn.execute(
                    "INSERT INTO deploy_slot VALUES (1,?) ON CONFLICT(singleton) DO UPDATE SET action_id=excluded.action_id",
                    (action_id,),
                )
            elif kind == "agent":
                conn.execute("INSERT INTO coding_slot VALUES (1,?)", (action_id,))
            self._append(
                conn,
                job_id,
                "action_intended",
                {
                    "action_id": action_id,
                    "kind": kind,
                    "descriptor_digest": content_digest(encoded),
                    "producer": descriptor["producer"],
                },
                generation,
            )
            return self._action(conn, action_id)

    def validate_action(self, plan: dict) -> dict:
        if not isinstance(plan, dict) or set(plan) != PLAN_FIELDS:
            raise RemediationConflict("invalid action plan")
        with self._connect(read_only=True) as conn:
            action = self._action(conn, plan["action_id"])
            self._owner(conn, action["job_id"], action["owner_id"], action["owner_generation"])
            if canonical(plan) != canonical(action["descriptor"]["plan"]):
                raise RemediationConflict("proposed action differs from durable intent")
            return action

    @writer_transaction
    def _record_result(self, conn, action: dict, result: dict, *, reconciled: bool = False) -> dict:
        if (
            not isinstance(result, dict)
            or set(result) != {"outcome", "producer", "receipt_digest", "facts"}
            or result["outcome"] not in ("succeeded", "failed", "cancelled", "uncertain")
            or not isinstance(result["facts"], dict)
        ):
            raise RemediationConflict("invalid typed action result")
        _digest(result["receipt_digest"])
        if result["producer"] != action["descriptor"]["producer"]:
            raise RemediationConflict("result is not from exact intended producer")
        if (
            result["outcome"] != "uncertain"
            and result["facts"].get("execution_terminal") is not True
        ):
            raise RemediationConflict("terminal result requires an exact execution-terminal fact")
        if (
            action["kind"] == "agent"
            and result["outcome"] != "uncertain"
            and result["facts"].get("provider_executions_closed") is not True
        ):
            raise RemediationConflict(
                "terminal coding result must reconcile every provider execution"
            )
        encoded = self._bounded(result)
        if action["state"] == "TERMINAL":
            if action["result"] != result:
                raise RemediationConflict("terminal action receipt immutable")
            return action
        if action["state"] == "UNCERTAIN" and not reconciled:
            if action["result"] == result:
                return action
            raise RemediationConflict("uncertain effect requires independent reconciliation")
        if reconciled and result["outcome"] == "uncertain":
            raise RemediationConflict("uncertainty is not terminal reconciliation")
        state = "UNCERTAIN" if result["outcome"] == "uncertain" else "TERMINAL"
        conn.execute(
            "UPDATE actions SET state=?,result=?,result_digest=? WHERE action_id=?",
            (state, encoded, content_digest(encoded), action["action_id"]),
        )
        self._append(
            conn,
            action["job_id"],
            "action_reconciled" if reconciled else "action_result",
            {
                "action_id": action["action_id"],
                "result": result,
                "result_digest": content_digest(encoded),
            },
            action["owner_generation"],
        )
        if state == "TERMINAL" and action["kind"] == "agent":
            conn.execute("DELETE FROM coding_slot WHERE action_id=?", (action["action_id"],))
        return self._action(conn, action["action_id"])

    @writer_transaction
    def release_pre_effect_deployment_slot(
        self,
        job_id: str,
        owner_id: str,
        generation: int,
        action_id: str,
        *,
        target_id: str,
        predecessor_image: str,
        predecessor_source_revision: str,
    ) -> None:
        """Release only an independently proved terminal pre-effect refusal.

        The trusted workflow supplies the enrolled predecessor identities. The
        observer proves the original execution closed without target mutation;
        this is never candidate deployment verification or permission to replay.
        """
        identity(target_id)
        _digest(predecessor_image)
        if not isinstance(predecessor_source_revision, str) or not re.fullmatch(
            r"[0-9a-f]{40}", predecessor_source_revision
        ):
            raise RemediationConflict("pre-effect predecessor source invalid")
        with self._transaction() as conn:
            self._owner(conn, job_id, owner_id, generation)
            action = self._action(conn, action_id)
            if (
                action["job_id"] != job_id
                or action["kind"] != "deploy"
                or action["state"] != "TERMINAL"
                or action["result"]["outcome"] != "failed"
                or action["owner_generation"] > generation
            ):
                raise RemediationConflict("pre-effect release lacks exact failed deployment")
            facts = action["result"]["facts"]
            _digest(facts.get("image"))
            _digest(facts.get("candidate_inventory_digest"))
            if not isinstance(facts.get("source_revision"), str) or not re.fullmatch(
                r"[0-9a-f]{40}", facts["source_revision"]
            ):
                raise RemediationConflict("pre-effect requested source invalid")
            proof = facts.get("proof")
            if (
                facts.get("execution_terminal") is not True
                or facts.get("pre_effect_refusal_verified") is not True
                or facts.get("target_id") != target_id
                or facts.get("predecessor_image") != predecessor_image
                or facts.get("predecessor_source_revision") != predecessor_source_revision
                or not isinstance(proof, dict)
                or set(proof)
                != {
                    "schema",
                    "target_id",
                    "image",
                    "source_revision",
                    "requested_image",
                    "requested_source_revision",
                    "no_target_mutation",
                    "ready",
                }
                or proof["schema"] != "marginalia.remediation-pre-effect-refusal/v1"
                or proof["target_id"] != target_id
                or proof["image"] != predecessor_image
                or proof["source_revision"] != predecessor_source_revision
                or proof["requested_image"] != facts.get("image")
                or proof["requested_source_revision"] != facts.get("source_revision")
                or proof["no_target_mutation"] is not True
                or proof["ready"] is not True
                or facts.get("proof_digest") != content_digest(canonical(proof))
            ):
                raise RemediationConflict("pre-effect refusal proof differs from enrolled effect")
            builds = [
                self._action(conn, row[0])
                for row in conn.execute(
                    "SELECT action_id FROM actions WHERE job_id=? AND kind='build'", (job_id,)
                )
            ]
            if (
                len(builds) != 1
                or builds[0]["state"] != "TERMINAL"
                or builds[0]["result"]["outcome"] != "succeeded"
                or any(
                    not facts.get(key) or facts[key] != builds[0]["result"]["facts"].get(key)
                    for key in ("image", "source_revision", "candidate_inventory_digest")
                )
            ):
                raise RemediationConflict("pre-effect refusal differs from original build")
            release_facts = {
                "action_id": action_id,
                "refusal_receipt_digest": action["result"]["receipt_digest"],
                "proof_digest": facts["proof_digest"],
            }
            for row in conn.execute("SELECT record FROM events WHERE job_id=?", (job_id,)):
                event = strict_json(bytes(row[0]), self.max_event_bytes)
                if (
                    event["kind"] == "pre_effect_deployment_slot_released"
                    and event["facts"] == release_facts
                ):
                    return  # Exact replay never releases a later owner's slot.
            slot = conn.execute("SELECT action_id FROM deploy_slot").fetchone()
            if not slot or slot[0] != action_id:
                raise RemediationConflict("pre-effect release lacks exact occupied slot")
            conn.execute("DELETE FROM deploy_slot WHERE action_id=?", (action_id,))
            self._append(
                conn, job_id, "pre_effect_deployment_slot_released", release_facts, generation
            )

    @writer_transaction
    def release_deployment_slot(
        self,
        job_id: str,
        owner_id: str,
        generation: int,
        action_id: str,
        verification_action_id: str,
    ) -> None:
        with self._transaction() as conn:
            self._owner(conn, job_id, owner_id, generation)
            action = self._action(conn, action_id)
            verification = self._action(conn, verification_action_id)
            slot = conn.execute("SELECT action_id FROM deploy_slot").fetchone()
            if (
                action["job_id"] != job_id
                or action["kind"] not in ("deploy", "rollback")
                or action["state"] != "TERMINAL"
            ):
                raise RemediationConflict("no exact completed deployment slot to release")
            if (
                verification["job_id"] != job_id
                or verification["kind"] != "verify"
                or verification["state"] != "TERMINAL"
                or verification["result"]["outcome"] != "succeeded"
                or verification["result"]["facts"].get("deployment_action_id") != action_id
            ):
                raise RemediationConflict("deployment release lacks exact succeeding verification")
            deployed = action["result"]["facts"]
            verified = verification["result"]["facts"]
            if action["kind"] == "deploy":
                for key in ("candidate_inventory_digest", "source_revision", "image", "target_id"):
                    if not deployed.get(key) or deployed.get(key) != verified.get(key):
                        raise RemediationConflict(
                            "deployment verification source/artifact/target mismatch"
                        )
            elif (
                not deployed.get("rollback_image")
                or deployed.get("rollback_image") != verified.get("image")
                or not deployed.get("target_id")
                or deployed.get("target_id") != verified.get("target_id")
            ):
                raise RemediationConflict("rollback verification predecessor/target mismatch")
            verification_fields = verified.get("verification")
            required = ("identity_matches", "ready", "history_preserved", "input_preserved")
            if not isinstance(verification_fields, dict) or any(
                verification_fields.get(k) is not True for k in required
            ):
                raise RemediationConflict(
                    "deployment release lacks independent identity/state verification"
                )
            release_facts = {
                "action_id": action_id,
                "verification_action_id": verification_action_id,
                "verification_receipt_digest": verification["result"]["receipt_digest"],
            }
            if not slot or slot[0] != action_id:
                # A saved release can precede owner loss before job closure.
                # An exact replay changes neither the journal nor another job's
                # newly acquired slot. Different release receipts fail closed.
                for row in conn.execute("SELECT record FROM events WHERE job_id=?", (job_id,)):
                    event = strict_json(bytes(row[0]), self.max_event_bytes)
                    if (
                        event["kind"] == "deployment_slot_released"
                        and event["facts"] == release_facts
                    ):
                        return
                raise RemediationConflict("no exact completed deployment slot to release")
            # Only a first release needs a verification from this effect's
            # original generation or the current fenced owner. An exact saved
            # release above performs no mutation and survives further owners.
            if verification["owner_generation"] not in (action["owner_generation"], generation):
                raise RemediationConflict("deployment release lacks exact succeeding verification")
            conn.execute("DELETE FROM deploy_slot WHERE action_id=?", (action_id,))
            self._append(conn, job_id, "deployment_slot_released", release_facts, generation)

    @writer_transaction
    def record_action_result(
        self, job_id: str, owner_id: str, generation: int, action_id: str, result: dict
    ) -> dict:
        with self._transaction() as conn:
            self._owner(conn, job_id, owner_id, generation)
            action = self._action(conn, action_id)
            if (
                action["job_id"] != job_id
                or action["owner_id"] != owner_id
                or action["owner_generation"] != generation
            ):
                raise RemediationConflict("action result owner fence mismatch")
            return self._record_result(conn, action, result)

    @writer_transaction
    def reconcile_action(self, action_id: str, reconciliation_id: str, result: dict) -> dict:
        """Trusted independent observer supplies exact terminal producer receipt.

        This API records an independently established fact, not a model claim or
        inference from lease expiry. It authorizes no effect and never repeats it.
        """
        identity(reconciliation_id)
        encoded = self._bounded(result)
        with self._transaction() as conn:
            action = self._action(conn, action_id)
            self._audit(conn, action["job_id"])
            prior = conn.execute(
                "SELECT * FROM reconciliations WHERE reconciliation_id=?", (reconciliation_id,)
            ).fetchone()
            if prior:
                if (
                    prior["action_id"] != action_id
                    or bytes(prior["result"]) != encoded
                    or prior["digest"] != content_digest(encoded)
                ):
                    raise RemediationConflict("reconciliation identity already bound differently")
                return action
            settled = self._record_result(conn, action, result, reconciled=True)
            conn.execute(
                "INSERT INTO reconciliations VALUES (?,?,?,?)",
                (reconciliation_id, action_id, encoded, content_digest(encoded)),
            )
            return settled

    @writer_transaction
    def close_job(self, job_id: str, owner_id: str, generation: int, status: str) -> dict:
        if status not in TERMINAL_STATES:
            raise RemediationConflict("unknown terminal remediation state")
        with self._transaction() as conn:
            self._owner(conn, job_id, owner_id, generation)
            rows = conn.execute(
                "SELECT action_id FROM actions WHERE job_id=?", (job_id,)
            ).fetchall()
            actions = [self._action(conn, r[0]) for r in rows]
            if any(a["state"] != "TERMINAL" for a in actions):
                raise RemediationConflict("unresolved actions prevent terminal closure")
            if conn.execute(
                "SELECT 1 FROM deploy_slot WHERE action_id IN (SELECT action_id FROM actions WHERE job_id=?)",
                (job_id,),
            ).fetchone():
                raise RemediationConflict("deployment slot cannot be abandoned before verification")
            if status == "REPAIRED_AND_VERIFIED":
                self._require_repaired_chain(actions)
                events = [
                    strict_json(bytes(r[0]), self.max_event_bytes)
                    for r in conn.execute("SELECT record FROM events WHERE job_id=?", (job_id,))
                ]
                if any(e["kind"] == "user_repair_requested" for e in events) and not any(
                    e["kind"] == "source_reconciliation_prepared" for e in events
                ):
                    raise RemediationConflict(
                        "verified user repair lacks canonical source reconciliation"
                    )
            if status == "DEPLOYMENT_FAILED_ROLLED_BACK":
                effects = [a for a in actions if a["kind"] in ("deploy", "rollback")]
                verifiers = [a for a in actions if a["kind"] == "verify"]
                if not effects or effects[-1]["kind"] != "rollback" or not verifiers:
                    raise RemediationConflict("rollback closure lacks latest rollback/verification")
                rollback, verify = effects[-1], verifiers[-1]
                rf, vf = rollback["result"]["facts"], verify["result"]["facts"]
                if (
                    rollback["result"]["outcome"] != "succeeded"
                    or rf.get("rollback_verified") is not True
                    or verify["result"]["outcome"] != "succeeded"
                    or vf.get("deployment_action_id") != rollback["action_id"]
                    or not rf.get("rollback_image")
                    or rf.get("rollback_image") != vf.get("image")
                    or rf.get("target_id") != vf.get("target_id")
                ):
                    raise RemediationConflict("rollback closure lacks exact verified predecessor")
            conn.execute(
                "UPDATE jobs SET status=?,owner_id=NULL,lease_until=0 WHERE job_id=?",
                (status, job_id),
            )
            self._append(
                conn, job_id, "job_closed", {"status": status, "owner_id": owner_id}, generation
            )
            return self._job(conn, job_id)

    @staticmethod
    def _require_repaired_chain(actions: list[dict]) -> None:
        """Check correspondence of independently produced facts, not their truth.

        Fixed C1 executors verify witness meaning, exact enrolled restoration,
        artifact build and target state. These mechanical links prevent a kind
        label or unrelated successful verifier from becoming a repaired verdict.
        """
        ordered = ("reproduce", "agent", "qualify", "build", "deploy", "verify")
        selected = {}
        positions = []
        for kind in ordered:
            matching = [(index, a) for index, a in enumerate(actions) if a["kind"] == kind]
            if not matching or matching[-1][1]["result"]["outcome"] != "succeeded":
                raise RemediationConflict(
                    "repair closure lacks latest successful independent action"
                )
            index, action = matching[-1]
            selected[kind] = action
            positions.append(index)
        if positions != sorted(positions):
            raise RemediationConflict("repair facts do not form an ordered execution chain")
        effect_actions = [a for a in actions if a["kind"] in ("deploy", "rollback")]
        if not effect_actions or effect_actions[-1]["action_id"] != selected["deploy"]["action_id"]:
            raise RemediationConflict("repair closure follows a different latest deployment")
        facts = {kind: a["result"]["facts"] for kind, a in selected.items()}
        if facts["reproduce"].get("baseline_reproduced") is not True:
            raise RemediationConflict("original fixed reproduction absent")
        _digest(facts["reproduce"].get("fixed_reproducer_digest"))
        if (
            facts["agent"].get("new_regression_witness") is not True
            or facts["agent"].get("baseline_witness_failed") is not True
        ):
            raise RemediationConflict(
                "coding agent lacks independently failed new baseline witness"
            )
        for key in ("regression_passed", "frozen_suites_passed", "baseline_witness_failed"):
            if facts["qualify"].get(key) is not True:
                raise RemediationConflict(
                    "candidate qualification lacks independent regression/frozen gates"
                )
        inventory = _digest(facts["agent"].get("candidate_inventory_digest"))
        witness = _digest(facts["agent"].get("witness_digest"))
        if facts["qualify"].get("witness_digest") != witness:
            raise RemediationConflict("qualified witness differs from coding agent witness")
        for kind in ("qualify", "build", "deploy", "verify"):
            if facts[kind].get("candidate_inventory_digest") != inventory:
                raise RemediationConflict("candidate inventory differs between action receipts")
        image = _digest(facts["build"].get("image"))
        source = facts["build"].get("source_revision")
        if not isinstance(source, str) or not re.fullmatch(r"[0-9a-f]{40}", source):
            raise RemediationConflict("built source revision missing")
        for kind in ("deploy", "verify"):
            if facts[kind].get("image") != image or facts[kind].get("source_revision") != source:
                raise RemediationConflict("deployed/verified source artifact differs from build")
        target = identity(facts["deploy"].get("target_id"))
        _digest(facts["deploy"].get("predecessor_image"))
        if (
            facts["verify"].get("target_id") != target
            or facts["verify"].get("deployment_action_id") != selected["deploy"]["action_id"]
        ):
            raise RemediationConflict("verification is not of exact deployed target/action")
        verified = facts["verify"].get("verification")
        required = (
            "identity_matches",
            "ready",
            "reproducer_passed",
            "unrelated_project_passed",
            "history_preserved",
            "input_preserved",
        )
        if not isinstance(verified, dict) or any(verified.get(key) is not True for key in required):
            raise RemediationConflict(
                "repair closure lacks independent live continuity/state verification"
            )

    def snapshot(self, job_id: str) -> dict:
        with self._connect(read_only=True) as conn:
            self._audit(conn, job_id)
            return self._job(conn, job_id)

    def jobs(self) -> list[dict]:
        with self._connect(read_only=True) as conn:
            rows = conn.execute("SELECT job_id FROM jobs ORDER BY created_at,job_id").fetchall()
            for row in rows:
                self._audit(conn, row[0])
            return [self._job(conn, row[0]) for row in rows]

    def action(self, action_id: str) -> dict:
        with self._connect(read_only=True) as conn:
            action = self._action(conn, action_id)
            self._audit(conn, action["job_id"])
            return action

    def actions(self, job_id: str) -> list[dict]:
        with self._connect(read_only=True) as conn:
            self._audit(conn, job_id)
            rows = conn.execute(
                "SELECT action_id FROM actions WHERE job_id=? ORDER BY rowid", (job_id,)
            ).fetchall()
            return [self._action(conn, row[0]) for row in rows]

    def events(self, job_id: str) -> list[dict]:
        with self._connect(read_only=True) as conn:
            self._audit(conn, job_id)
            return [
                strict_json(bytes(r[0]), self.max_event_bytes)
                for r in conn.execute(
                    "SELECT record FROM events WHERE job_id=? ORDER BY sequence", (job_id,)
                )
            ]

    def audit_chain(self, job_id: str) -> dict:
        with self._connect(read_only=True) as conn:
            self._audit(conn, job_id)
            row = conn.execute(
                "SELECT sequence,digest FROM events WHERE job_id=? ORDER BY sequence DESC LIMIT 1",
                (job_id,),
            ).fetchone()
            return {"job_id": job_id, "events": row["sequence"], "head_digest": row["digest"]}

    def deployment_slot(self) -> dict | None:
        with self._connect(read_only=True) as conn:
            row = conn.execute("SELECT action_id FROM deploy_slot").fetchone()
            return self._action(conn, row[0]) if row else None

    def coding_slot(self) -> dict | None:
        with self._connect(read_only=True) as conn:
            row = conn.execute("SELECT action_id FROM coding_slot").fetchone()
            if row:
                action = self._action(conn, row[0])
                self._audit(conn, action["job_id"])
                return action
            return None
