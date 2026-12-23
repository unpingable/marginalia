# SPDX-License-Identifier: Apache-2.0
"""Durable identities and custody state for asynchronous generations.

This store deliberately separates one writer request from each provider
dispatch and from each returned candidate.  It records facts; AG authorizes
exact work, Docket owns attempt custody, and session/canon code decides whether
a candidate is still applicable.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any, Iterable

from gov_webui.sqlite_connection import ScopedConnection
from gov_webui.generation_schema import schema_connection
from gov_webui.writer_lock import WriterLock, writer_transaction
from gov_webui.usage_observations import numeric_projection, validated_observation
from gov_webui.usage_accounting import observed_from_normalized_usage


class GenerationStoreError(RuntimeError):
    """Base generation-store error."""


class IdempotencyConflict(GenerationStoreError):
    """A client request ID was reused for different frozen work."""


class GenerationTransitionError(GenerationStoreError):
    """The requested transition is not legal from durable state."""


class GenerationDisabled(GenerationStoreError):
    """New dispatches are disabled for this project."""


class GenerationSessionOccupied(GenerationStoreError):
    """An existing conversation request retains active or unproven custody."""

    def __init__(self, request_id: str) -> None:
        self.request_id = request_id
        super().__init__("this conversation already holds an unresolved generation")


class GenerationSettingsVersionConflict(GenerationStoreError):
    """A concurrent writer changed generation policy before this update."""

    def __init__(self, expected_version: int, current_version: int) -> None:
        self.expected_version = expected_version
        self.current_version = current_version
        super().__init__(
            f"expected generation settings version {expected_version}, "
            f"current version is {current_version}"
        )


GENERATION_POLICY_SEMANTICS = "generation-enabled/v1"
LEGACY_GENERATION_POLICY_SEMANTICS = "durable-generation-opt-in/v1"
LEGACY_GENERATION_POLICY_DISPOSITION = (
    "legacy durable-generation preference retired; generation enabled"
)

# The single source of truth for a project that has never written a generation
# policy row.  Reporting (`settings`) and enforcement (`_read_dispatch_enabled`,
# consulted by dispatch reservation) MUST derive the default from this one
# constant.  They disagreed before: reporting defaulted enabled while the
# reservation path defaulted disabled, so every project created after the
# policy migration showed "Generation enabled" and refused every dispatch.
DEFAULT_DISPATCH_ENABLED = True
DEFAULT_GENERATION_POLICY_DISPOSITION = "generation enabled by default; no legacy setting existed"
MAX_PROVIDER_EVENT_STREAM_BYTES = 64 * 1024 * 1024


class LogicalStatus(StrEnum):
    QUEUED = "queued"
    DISPATCHING = "dispatching"
    CANDIDATE = "candidate"
    ACCEPTED = "accepted"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"
    FAILED = "failed"


class DispatchStatus(StrEnum):
    RESERVED = "reserved"
    EXECUTING = "executing"
    CANDIDATE = "candidate"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"
    FAILED = "failed"


@dataclass(frozen=True)
class LogicalRequest:
    id: str
    client_request_id: str
    project_id: str
    session_id: str
    purpose: str
    expected_revision: int
    canon_fingerprint: str
    guidance_fingerprint: str
    original_model: str
    original_route: str
    fallback_policy: tuple[tuple[str, str], ...]
    delivery_digest: str | None
    estimated_prompt_tokens: int | None
    request_digest: str
    status: LogicalStatus
    candidate_id: str | None
    accepted_candidate_id: str | None
    last_error: str | None
    failure_type: str | None
    created_at: str
    updated_at: str
    next_reconcile_at: str | None = None
    reconcile_attempts: int = 0


@dataclass(frozen=True)
class Dispatch:
    id: str
    logical_request_id: str
    ordinal: int
    actual_model: str
    actual_route: str
    request_digest: str
    status: DispatchStatus
    provider_execution_id: str | None
    candidate_id: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Candidate:
    id: str
    logical_request_id: str
    dispatch_id: str
    response_digest: str
    evidence_ref: str
    accepted_message_id: str | None
    created_at: str


@dataclass(frozen=True)
class CreateResult:
    request: LogicalRequest
    created: bool


@dataclass(frozen=True)
class GenerationSettings:
    dispatch_enabled: bool
    fallback_policy: tuple[tuple[str, str], ...]
    updated_at: str | None
    version: int
    policy_semantics: str
    migration_disposition: str | None
    migrated_at: str | None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _digest(domain: str, value: Any) -> str:
    material = domain.encode("ascii") + b"\0" + _canonical(value)
    return "sha256:" + hashlib.sha256(material).hexdigest()


def delivery_digest(
    *,
    project_id: str,
    session_id: str,
    model: str,
    messages: list[dict[str, str]],
    turn: dict[str, Any] | None = None,
) -> str:
    """Identify the exact browser delivery before mutable state is consulted."""
    return _digest(
        "marginalia.generation-delivery/v1",
        {
            "project_id": project_id,
            "session_id": session_id,
            "model": model,
            "messages": messages,
            **({"turn": turn} if turn else {}),
        },
    )


class GenerationStore:
    """SQLite custody index shared by the web and worker processes."""

    writer_path_attributes = ("path",)

    SCHEMA_VERSION = 6

    def __init__(self, path: Path, *, writer_lock: WriterLock | None = None) -> None:
        self.writer_lock = writer_lock
        self.path = path
        if not self._schema_current():
            self._initialize()

    def _schema_current(self) -> bool:
        if not self.path.exists():
            return False
        with schema_connection(self.path) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > self.SCHEMA_VERSION:
                raise GenerationTransitionError("unsupported future generation schema")
            return version == self.SCHEMA_VERSION

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path.absolute().as_uri() + "?mode=ro" if readonly else self.path,
            uri=readonly,
            timeout=10,
            isolation_level=None,
            factory=ScopedConnection,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 10000")
        except BaseException:
            connection.close()
            raise
        return connection

    @writer_transaction
    def _initialize(self) -> None:
        if self._schema_current():
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("PRAGMA user_version").fetchone()[0] > self.SCHEMA_VERSION:
                raise GenerationTransitionError("unsupported future generation schema")
            connection.rollback()
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("PRAGMA user_version").fetchone()[0] > self.SCHEMA_VERSION:
                raise GenerationTransitionError("unsupported future generation schema")
            schema = """
                CREATE TABLE IF NOT EXISTS generation_settings (
                    project_id TEXT PRIMARY KEY,
                    dispatch_enabled INTEGER NOT NULL CHECK(dispatch_enabled IN (0, 1)),
                    fallback_policy_json TEXT NOT NULL DEFAULT '[]',
                    updated_at TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1 CHECK(version >= 1),
                    policy_semantics TEXT NOT NULL DEFAULT 'generation-enabled/v1',
                    migration_disposition TEXT,
                    migrated_at TEXT
                );

                CREATE TABLE IF NOT EXISTS logical_request (
                    id TEXT PRIMARY KEY,
                    client_request_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    purpose TEXT NOT NULL DEFAULT 'conversation' CHECK(purpose IN
                        ('conversation','context-maintenance','synthetic')),
                    expected_revision INTEGER NOT NULL CHECK(expected_revision >= 0),
                    canon_fingerprint TEXT NOT NULL,
                    guidance_fingerprint TEXT NOT NULL,
                    original_model TEXT NOT NULL,
                    original_route TEXT NOT NULL,
                    fallback_policy_json TEXT NOT NULL,
                    delivery_digest TEXT,
                    estimated_prompt_tokens INTEGER,
                    request_digest TEXT NOT NULL,
                    request_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN
                        ('queued','dispatching','candidate','accepted','blocked','unknown','failed')),
                    candidate_id TEXT,
                    accepted_candidate_id TEXT,
                    last_error TEXT,
                    failure_type TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(project_id, client_request_id)
                );

                CREATE TABLE IF NOT EXISTS dispatch (
                    id TEXT PRIMARY KEY,
                    logical_request_id TEXT NOT NULL REFERENCES logical_request(id),
                    ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
                    actual_model TEXT NOT NULL,
                    actual_route TEXT NOT NULL,
                    request_digest TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN
                        ('reserved','executing','candidate','blocked','unknown','failed')),
                    provider_execution_id TEXT,
                    candidate_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(logical_request_id, ordinal),
                    UNIQUE(logical_request_id, request_digest)
                );

                CREATE TABLE IF NOT EXISTS generation_candidate (
                    id TEXT PRIMARY KEY,
                    logical_request_id TEXT NOT NULL REFERENCES logical_request(id),
                    dispatch_id TEXT NOT NULL REFERENCES dispatch(id),
                    response_digest TEXT NOT NULL,
                    evidence_ref TEXT NOT NULL,
                    accepted_message_id TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(dispatch_id, response_digest)
                );

                CREATE TABLE IF NOT EXISTS generation_event (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    logical_request_id TEXT NOT NULL REFERENCES logical_request(id),
                    dispatch_id TEXT,
                    candidate_id TEXT,
                    event_type TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                -- Derived optional accounting, never generation authority.
                -- Raw provider metadata stays in encrypted response custody.
                CREATE TABLE IF NOT EXISTS generation_usage (
                    dispatch_id TEXT PRIMARY KEY REFERENCES dispatch(id),
                    basis_json TEXT,
                    candidate_id TEXT REFERENCES generation_candidate(id),
                    response_digest TEXT,
                    projection_json TEXT,
                    created_at TEXT NOT NULL
                );
                """
            for statement in schema.split(";"):
                if statement.strip():
                    connection.execute(statement)
            # Re-read column preconditions inside the same immediate transaction
            # as schema creation and additive migration.
            settings_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(generation_settings)")
            }
            if "fallback_policy_json" not in settings_columns:
                connection.execute(
                    """ALTER TABLE generation_settings ADD COLUMN fallback_policy_json
                       TEXT NOT NULL DEFAULT '[]'"""
                )
            legacy_generation_policy = "policy_semantics" not in settings_columns
            if "version" not in settings_columns:
                connection.execute(
                    "ALTER TABLE generation_settings ADD COLUMN version INTEGER NOT NULL DEFAULT 1"
                )
            if "policy_semantics" not in settings_columns:
                connection.execute(
                    "ALTER TABLE generation_settings ADD COLUMN policy_semantics "
                    f"TEXT NOT NULL DEFAULT '{LEGACY_GENERATION_POLICY_SEMANTICS}'"
                )
            if "migration_disposition" not in settings_columns:
                connection.execute(
                    "ALTER TABLE generation_settings ADD COLUMN migration_disposition TEXT"
                )
            if "migrated_at" not in settings_columns:
                connection.execute("ALTER TABLE generation_settings ADD COLUMN migrated_at TEXT")
            if legacy_generation_policy:
                migrated_at = _now()
                connection.execute(
                    """UPDATE generation_settings
                       SET dispatch_enabled=1,
                           version=version+1,
                           policy_semantics=?,
                           migration_disposition=?,
                           migrated_at=?,
                           updated_at=?
                       WHERE policy_semantics=?""",
                    (
                        GENERATION_POLICY_SEMANTICS,
                        LEGACY_GENERATION_POLICY_DISPOSITION,
                        migrated_at,
                        migrated_at,
                        LEGACY_GENERATION_POLICY_SEMANTICS,
                    ),
                )
            request_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(logical_request)")
            }
            if "delivery_digest" not in request_columns:
                connection.execute("ALTER TABLE logical_request ADD COLUMN delivery_digest TEXT")
            if "estimated_prompt_tokens" not in request_columns:
                connection.execute(
                    "ALTER TABLE logical_request ADD COLUMN estimated_prompt_tokens INTEGER"
                )
            if "purpose" not in request_columns:
                connection.execute(
                    "ALTER TABLE logical_request ADD COLUMN purpose TEXT NOT NULL "
                    "DEFAULT 'conversation'"
                )
            if "failure_type" not in request_columns:
                connection.execute("ALTER TABLE logical_request ADD COLUMN failure_type TEXT")
            if "next_reconcile_at" not in request_columns:
                connection.execute("ALTER TABLE logical_request ADD COLUMN next_reconcile_at TEXT")
            if "reconcile_attempts" not in request_columns:
                connection.execute(
                    "ALTER TABLE logical_request ADD COLUMN reconcile_attempts "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            connection.execute(f"PRAGMA user_version = {self.SCHEMA_VERSION}")
            connection.commit()

    def _require_schema(self, connection: sqlite3.Connection) -> None:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version > self.SCHEMA_VERSION:
            raise GenerationTransitionError("unsupported future generation schema")
        if version != self.SCHEMA_VERSION:
            raise GenerationTransitionError("generation schema changed; reopen the store")

    @staticmethod
    def _fallbacks(value: Iterable[dict[str, str]]) -> tuple[tuple[str, str], ...]:
        result: list[tuple[str, str]] = []
        for item in value:
            model = str(item.get("model", "")).strip()
            route = str(item.get("route", "")).strip()
            if not model or not route:
                raise ValueError("each fallback requires non-empty model and route")
            pair = (model, route)
            if pair not in result:
                result.append(pair)
        return tuple(result)

    @writer_transaction
    def set_dispatch_enabled(self, project_id: str, enabled: bool) -> None:
        """Set policy for internal fixtures and operators, preserving other fields."""
        now = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_schema(connection)
            connection.execute(
                """INSERT INTO generation_settings(
                       project_id,dispatch_enabled,updated_at,version,policy_semantics
                   ) VALUES(?,?,?,1,?) ON CONFLICT(project_id) DO UPDATE SET
                   dispatch_enabled=excluded.dispatch_enabled,
                   updated_at=excluded.updated_at,
                   version=generation_settings.version+1,
                   policy_semantics=excluded.policy_semantics""",
                (project_id, int(enabled), now, GENERATION_POLICY_SEMANTICS),
            )
            connection.commit()

    @writer_transaction
    def set_settings(
        self,
        project_id: str,
        *,
        dispatch_enabled: bool,
        expected_version: int,
        fallback_policy: Iterable[dict[str, str]] = (),
    ) -> GenerationSettings:
        fallbacks = self._fallbacks(fallback_policy)
        now = _now()
        encoded = _canonical(
            [{"model": model, "route": route} for model, route in fallbacks]
        ).decode()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_schema(connection)
            row = connection.execute(
                "SELECT version FROM generation_settings WHERE project_id=?",
                (project_id,),
            ).fetchone()
            current_version = int(row["version"]) if row is not None else 0
            if current_version != expected_version:
                connection.rollback()
                raise GenerationSettingsVersionConflict(expected_version, current_version)
            next_version = current_version + 1
            connection.execute(
                """INSERT INTO generation_settings(
                       project_id,dispatch_enabled,fallback_policy_json,updated_at,
                       version,policy_semantics
                   ) VALUES(?,?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET
                   dispatch_enabled=excluded.dispatch_enabled,
                   fallback_policy_json=excluded.fallback_policy_json,
                   updated_at=excluded.updated_at,
                   version=excluded.version,
                   policy_semantics=excluded.policy_semantics""",
                (
                    project_id,
                    int(dispatch_enabled),
                    encoded,
                    now,
                    next_version,
                    GENERATION_POLICY_SEMANTICS,
                ),
            )
            connection.commit()
        return self.settings(project_id)

    def settings(self, project_id: str) -> GenerationSettings:
        with self._connect(readonly=True) as connection:
            row = connection.execute(
                """SELECT dispatch_enabled,fallback_policy_json,updated_at,version,
                          policy_semantics,migration_disposition,migrated_at
                   FROM generation_settings WHERE project_id=?""",
                (project_id,),
            ).fetchone()
        if row is None:
            return GenerationSettings(
                DEFAULT_DISPATCH_ENABLED,
                (),
                None,
                0,
                GENERATION_POLICY_SEMANTICS,
                DEFAULT_GENERATION_POLICY_DISPOSITION,
                None,
            )
        fallbacks = self._fallbacks(json.loads(row["fallback_policy_json"]))
        return GenerationSettings(
            bool(row["dispatch_enabled"]),
            fallbacks,
            row["updated_at"],
            int(row["version"]),
            row["policy_semantics"],
            row["migration_disposition"],
            row["migrated_at"],
        )

    def dispatch_enabled(self, project_id: str) -> bool:
        """Report the effective dispatch policy.

        Shares `_read_dispatch_enabled` with the reservation path so reporting
        and enforcement cannot drift apart again.
        """
        with self._connect(readonly=True) as connection:
            return self._read_dispatch_enabled(connection, project_id)

    @writer_transaction
    def create_request(
        self,
        *,
        client_request_id: str,
        project_id: str,
        session_id: str,
        purpose: str = "conversation",
        expected_revision: int,
        canon_fingerprint: str,
        guidance_fingerprint: str,
        original_model: str,
        original_route: str,
        delivery_digest: str | None = None,
        estimated_prompt_tokens: int | None = None,
        fallback_policy: Iterable[dict[str, str]] = (),
        request: dict[str, Any],
    ) -> CreateResult:
        client_request_id = client_request_id.strip()
        if not client_request_id:
            raise ValueError("client_request_id must not be empty")
        if purpose not in {"conversation", "context-maintenance", "synthetic"}:
            raise ValueError("unsupported generation purpose")
        if estimated_prompt_tokens is not None and (
            isinstance(estimated_prompt_tokens, bool)
            or not isinstance(estimated_prompt_tokens, int)
            or estimated_prompt_tokens < 0
        ):
            raise ValueError("estimated_prompt_tokens must be a nonnegative integer")
        fallbacks = self._fallbacks(fallback_policy)
        frozen = {
            "schema": "marginalia.logical-generation/v1",
            "client_request_id": client_request_id,
            "project_id": project_id,
            "session_id": session_id,
            "purpose": purpose,
            "expected_revision": expected_revision,
            "canon_fingerprint": canon_fingerprint,
            "guidance_fingerprint": guidance_fingerprint,
            "original_selection": {"model": original_model, "route": original_route},
            "authorized_fallback_policy": [
                {"model": model, "route": route} for model, route in fallbacks
            ],
            "delivery_digest": delivery_digest,
            "estimated_prompt_tokens": estimated_prompt_tokens,
            "request": request,
        }
        request_digest = _digest("marginalia.logical-generation/v1", frozen)
        logical_id = "gen_" + uuid.uuid4().hex
        now = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_schema(connection)
            existing = connection.execute(
                "SELECT * FROM logical_request WHERE project_id=? AND client_request_id=?",
                (project_id, client_request_id),
            ).fetchone()
            if existing is not None:
                if existing["request_digest"] != request_digest:
                    connection.rollback()
                    raise IdempotencyConflict(
                        "client request ID is already bound to different frozen work"
                    )
                connection.commit()
                return CreateResult(self._logical(existing), False)
            if purpose == "conversation":
                occupied = self._blocking_conversation(connection, project_id, session_id)
                if occupied is not None:
                    connection.rollback()
                    raise GenerationSessionOccupied(occupied)
            connection.execute(
                """INSERT INTO logical_request(
                       id,client_request_id,project_id,session_id,purpose,expected_revision,
                       canon_fingerprint,guidance_fingerprint,original_model,original_route,
                       fallback_policy_json,delivery_digest,estimated_prompt_tokens,request_digest,
                       request_json,status,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    logical_id,
                    client_request_id,
                    project_id,
                    session_id,
                    purpose,
                    expected_revision,
                    canon_fingerprint,
                    guidance_fingerprint,
                    original_model,
                    original_route,
                    _canonical([{"model": m, "route": r} for m, r in fallbacks]).decode(),
                    delivery_digest,
                    estimated_prompt_tokens,
                    request_digest,
                    _canonical(request).decode(),
                    LogicalStatus.QUEUED,
                    now,
                    now,
                ),
            )
            self._event(connection, logical_id, "request_created", {"digest": request_digest})
            row = connection.execute(
                "SELECT * FROM logical_request WHERE id=?", (logical_id,)
            ).fetchone()
            connection.commit()
        assert row is not None
        return CreateResult(self._logical(row), True)

    def request_payload(self, logical_request_id: str) -> dict[str, Any]:
        with self._connect(readonly=True) as connection:
            row = connection.execute(
                "SELECT request_json FROM logical_request WHERE id=?", (logical_request_id,)
            ).fetchone()
        if row is None:
            raise KeyError(logical_request_id)
        return json.loads(row[0])

    @writer_transaction
    def block_undispatched(self, logical_request_id: str, reason: str) -> None:
        """Settle newly-created work that lost the kill-switch race.

        Existing queued work remains recoverable while dispatch is paused.  This
        transition is only for a caller that created a request and then learned
        that its first dispatch was not authorized.
        """
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_schema(connection)
            row = connection.execute(
                "SELECT status FROM logical_request WHERE id=?", (logical_request_id,)
            ).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError(logical_request_id)
            if LogicalStatus(row["status"]) is not LogicalStatus.QUEUED:
                connection.rollback()
                raise GenerationTransitionError("only queued work can be blocked before dispatch")
            dispatch_count = connection.execute(
                "SELECT COUNT(*) FROM dispatch WHERE logical_request_id=?",
                (logical_request_id,),
            ).fetchone()[0]
            if dispatch_count:
                connection.rollback()
                raise GenerationTransitionError("dispatched work cannot use undispatched blocking")
            now = _now()
            connection.execute(
                "UPDATE logical_request SET status=?,last_error=?,updated_at=? WHERE id=?",
                (LogicalStatus.BLOCKED, reason, now, logical_request_id),
            )
            self._event(
                connection,
                logical_request_id,
                "request_blocked_before_dispatch",
                {"reason": reason},
            )
            connection.commit()

    def dispatch_payload(self, dispatch_id: str) -> dict[str, Any]:
        """Return the frozen provider request with this dispatch's actual selection."""
        with self._connect(readonly=True) as connection:
            row = connection.execute(
                """SELECT l.request_json,d.actual_model
                   FROM dispatch d JOIN logical_request l ON l.id=d.logical_request_id
                   WHERE d.id=?""",
                (dispatch_id,),
            ).fetchone()
        if row is None:
            raise KeyError(dispatch_id)
        payload = json.loads(row["request_json"])
        payload.pop("turn", None)
        payload["model"] = row["actual_model"]
        return payload

    @writer_transaction
    def reserve_dispatch(
        self,
        logical_request_id: str,
        *,
        model: str | None = None,
        route: str | None = None,
    ) -> Dispatch:
        """Reserve one authorized route. Unknown attempts can never enter here."""
        return self._reserve_dispatch(logical_request_id, model=model, route=route, fallback=False)

    @writer_transaction
    def reserve_fallback(self, logical_request_id: str) -> Dispatch:
        """Reserve the next frozen fallback only after qualified terminal failure."""
        return self._reserve_dispatch(logical_request_id, model=None, route=None, fallback=True)

    @writer_transaction
    def _reserve_dispatch(
        self,
        logical_request_id: str,
        *,
        model: str | None,
        route: str | None,
        fallback: bool,
    ) -> Dispatch:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_schema(connection)
            row = connection.execute(
                "SELECT * FROM logical_request WHERE id=?", (logical_request_id,)
            ).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError(logical_request_id)
            request = self._logical(row)
            if not self._read_dispatch_enabled(connection, request.project_id):
                connection.rollback()
                raise GenerationDisabled("new dispatches are disabled for this project")
            required_status = LogicalStatus.FAILED if fallback else LogicalStatus.QUEUED
            if request.status is not required_status:
                connection.rollback()
                raise GenerationTransitionError(
                    f"cannot reserve {'a fallback' if fallback else 'a dispatch'} "
                    f"while request is {request.status}"
                )
            if request.purpose == "conversation":
                occupied = self._blocking_conversation(
                    connection, request.project_id, request.session_id, reservation=request
                )
                if occupied is not None:
                    connection.rollback()
                    raise GenerationSessionOccupied(occupied)
            prior = connection.execute(
                "SELECT COUNT(*) FROM dispatch WHERE logical_request_id=?",
                (logical_request_id,),
            ).fetchone()[0]
            authorized = (
                (request.original_model, request.original_route),
            ) + request.fallback_policy
            if fallback:
                if prior == 0:
                    connection.rollback()
                    raise GenerationTransitionError("fallback requires a prior dispatch")
                prior_row = connection.execute(
                    """SELECT status FROM dispatch WHERE logical_request_id=?
                       ORDER BY ordinal DESC LIMIT 1""",
                    (logical_request_id,),
                ).fetchone()
                if prior_row is None or DispatchStatus(prior_row[0]) is not DispatchStatus.FAILED:
                    connection.rollback()
                    raise GenerationTransitionError(
                        "fallback requires a qualified failed prior dispatch"
                    )
            if prior >= len(authorized):
                connection.rollback()
                raise GenerationTransitionError("frozen fallback policy is exhausted")
            selected = (
                (model, route) if model is not None and route is not None else authorized[prior]
            )
            if selected not in authorized or (prior == 0 and selected != authorized[0]):
                connection.rollback()
                raise GenerationTransitionError(
                    "dispatch route is outside the frozen fallback policy"
                )
            if selected != authorized[prior]:
                connection.rollback()
                raise GenerationTransitionError("dispatch route is out of authorized order")
            actual_request = json.loads(row["request_json"])
            actual_request.pop("turn", None)
            actual_request["model"] = selected[0]
            dispatch_digest = _digest(
                "marginalia.provider-dispatch/v1",
                {
                    "logical_request": request.request_digest,
                    "ordinal": prior,
                    "actual_model": selected[0],
                    "actual_route": selected[1],
                    "request": actual_request,
                },
            )
            dispatch_id = "dsp_" + uuid.uuid4().hex
            now = _now()
            connection.execute(
                """INSERT INTO dispatch(
                       id,logical_request_id,ordinal,actual_model,actual_route,request_digest,
                       status,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    dispatch_id,
                    logical_request_id,
                    prior,
                    selected[0],
                    selected[1],
                    dispatch_digest,
                    DispatchStatus.RESERVED,
                    now,
                    now,
                ),
            )
            connection.execute(
                """UPDATE logical_request
                   SET status=?,last_error=NULL,failure_type=NULL,updated_at=? WHERE id=?""",
                (LogicalStatus.DISPATCHING, now, logical_request_id),
            )
            self._event(
                connection,
                logical_request_id,
                "fallback_reserved" if fallback else "dispatch_reserved",
                {"dispatch": dispatch_id, "digest": dispatch_digest},
                dispatch_id=dispatch_id,
            )
            result = connection.execute(
                "SELECT * FROM dispatch WHERE id=?", (dispatch_id,)
            ).fetchone()
            connection.commit()
        assert result is not None
        return self._dispatch(result)

    @writer_transaction
    def mark_executing(self, dispatch_id: str, provider_execution_id: str | None = None) -> None:
        self._dispatch_transition(
            dispatch_id,
            expected=DispatchStatus.RESERVED,
            dispatch_status=DispatchStatus.EXECUTING,
            logical_status=LogicalStatus.DISPATCHING,
            event="provider_dispatch_started",
            provider_execution_id=provider_execution_id,
        )

    @writer_transaction
    def record_candidate(
        self,
        dispatch_id: str,
        *,
        response_digest: str,
        evidence_ref: str,
    ) -> Candidate:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_schema(connection)
            dispatch_row = connection.execute(
                "SELECT * FROM dispatch WHERE id=?", (dispatch_id,)
            ).fetchone()
            if dispatch_row is None:
                connection.rollback()
                raise KeyError(dispatch_id)
            dispatch = self._dispatch(dispatch_row)
            if self._execution_closure(connection, dispatch.logical_request_id) is not None:
                connection.rollback()
                raise GenerationTransitionError("closed incomplete execution must remain unknown")
            existing = connection.execute(
                "SELECT * FROM generation_candidate WHERE dispatch_id=? AND response_digest=?",
                (dispatch_id, response_digest),
            ).fetchone()
            if existing is not None:
                connection.commit()
                return self._candidate(existing)
            if dispatch.status not in {DispatchStatus.EXECUTING, DispatchStatus.UNKNOWN}:
                connection.rollback()
                raise GenerationTransitionError(
                    f"cannot attach a candidate while dispatch is {dispatch.status}"
                )
            conflicting = connection.execute(
                "SELECT id FROM generation_candidate WHERE dispatch_id=?", (dispatch_id,)
            ).fetchone()
            if conflicting is not None:
                connection.rollback()
                raise GenerationTransitionError("dispatch already has a different candidate")
            candidate_id = _digest(
                "marginalia.generation-candidate/v1",
                {"dispatch": dispatch.request_digest, "response": response_digest},
            )
            now = _now()
            connection.execute(
                "INSERT INTO generation_candidate VALUES(?,?,?,?,?,?,?)",
                (
                    candidate_id,
                    dispatch.logical_request_id,
                    dispatch_id,
                    response_digest,
                    evidence_ref,
                    None,
                    now,
                ),
            )
            connection.execute(
                "UPDATE dispatch SET status=?,candidate_id=?,updated_at=? WHERE id=?",
                (DispatchStatus.CANDIDATE, candidate_id, now, dispatch_id),
            )
            connection.execute(
                """UPDATE logical_request
                   SET status=?,candidate_id=?,next_reconcile_at=NULL,reconcile_attempts=0,
                       updated_at=?
                   WHERE id=?""",
                (LogicalStatus.CANDIDATE, candidate_id, now, dispatch.logical_request_id),
            )
            self._event(
                connection,
                dispatch.logical_request_id,
                "candidate_recorded",
                {"response_digest": response_digest, "evidence_ref": evidence_ref},
                dispatch_id=dispatch_id,
                candidate_id=candidate_id,
            )
            row = connection.execute(
                "SELECT * FROM generation_candidate WHERE id=?", (candidate_id,)
            ).fetchone()
            connection.commit()
        assert row is not None
        return self._candidate(row)

    @writer_transaction
    def record_usage_basis(self, dispatch_id: str, basis: dict[str, Any]) -> None:
        """Keep the first pre-execution accounting basis; never replace it on replay."""
        # Only trusted configured-model fields, not arbitrary provider text.
        keys = {
            "schema",
            "source",
            "provider_id",
            "configured_model_id",
            "model_id",
            "currency",
            "input_cost_per_million_usd",
            "output_cost_per_million_usd",
            "local_api_no_charge",
        }
        frozen = {key: value for key, value in basis.items() if key in keys}
        encoded = json.dumps(frozen, sort_keys=True, allow_nan=False)
        if len(encoded) > 4096:
            return
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_schema(connection)
            row = connection.execute("SELECT * FROM dispatch WHERE id=?", (dispatch_id,)).fetchone()
            dispatch = self._dispatch(row) if row is not None else None
            if (
                dispatch is None
                or basis.get("provider_id") != dispatch.actual_route
                or basis.get("configured_model_id") != dispatch.actual_model
            ):
                return
            connection.execute(
                "INSERT OR IGNORE INTO generation_usage(dispatch_id,basis_json,created_at) VALUES(?,?,?)",
                (dispatch_id, encoded, _now()),
            )

    def usage_basis(self, dispatch_id: str) -> dict[str, Any] | None:
        with self._connect(readonly=True) as connection:
            row = connection.execute(
                "SELECT basis_json FROM generation_usage WHERE dispatch_id=?", (dispatch_id,)
            ).fetchone()
        return json.loads(row[0]) if row is not None and row[0] is not None else None

    @writer_transaction
    def record_usage_observation(self, candidate_id: str, response: dict[str, Any]) -> None:
        """Index numeric facts from an already retained candidate, idempotently.

        This projection cannot create a candidate, acknowledge execution, accept
        a message, or change any historical generation outcome.
        """
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_schema(connection)
            row = connection.execute(
                "SELECT * FROM generation_candidate WHERE id=?", (candidate_id,)
            ).fetchone()
            candidate = self._candidate(row) if row is not None else None
            if candidate is None:
                return
            # Bind the projection to the exact retained response, not caller claims
            # about another candidate or an updated accounting configuration.
            encoded_response = json.dumps(
                response, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
            ).encode("utf-8")
            if (
                "sha256:" + hashlib.sha256(encoded_response).hexdigest()
                != candidate.response_digest
            ):
                return
            observation = validated_observation(response.get("usage_observation"))
            row = connection.execute(
                "SELECT basis_json FROM generation_usage WHERE dispatch_id=?",
                (candidate.dispatch_id,),
            ).fetchone()
            basis = json.loads(row[0]) if row is not None and row[0] is not None else None
            projection = numeric_projection(observation, basis)
            if projection is None:
                legacy = observed_from_normalized_usage(response.get("usage"))
                projection = {
                    "raw_status": "legacy_normalized",
                    "prompt_tokens": legacy.prompt_tokens,
                    "completion_tokens": legacy.completion_tokens,
                    "total_tokens": legacy.total_tokens,
                    "reasoning_tokens": legacy.reasoning_tokens,
                }
            encoded = json.dumps(projection, sort_keys=True, allow_nan=False)
            connection.execute(
                "INSERT OR IGNORE INTO generation_usage(dispatch_id,created_at) VALUES(?,?)",
                (candidate.dispatch_id, _now()),
            )
            connection.execute(
                """UPDATE generation_usage SET candidate_id=?,response_digest=?,projection_json=?
                   WHERE dispatch_id=? AND response_digest IS NULL""",
                (candidate.id, candidate.response_digest, encoded, candidate.dispatch_id),
            )
            connection.commit()

    def usage_attempts(
        self, project_id: str, session_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Read project-owned attempt facts, including unavailable observations."""
        return self.read_usage_attempts(self.path, project_id, session_id)

    @staticmethod
    def read_usage_attempts(
        path: Path, project_id: str, session_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Reporting does not create a store or migrate generation preferences."""
        if not path.exists():
            return []
        with sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True, factory=ScopedConnection
        ) as connection:
            connection.row_factory = sqlite3.Row
            indexed = (
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='generation_usage'"
                ).fetchone()
                is not None
            )
            fields = (
                "u.projection_json,u.response_digest"
                if indexed
                else "NULL AS projection_json,NULL AS response_digest"
            )
            join = "LEFT JOIN generation_usage u ON u.dispatch_id=d.id" if indexed else ""
            rows = connection.execute(
                f"""SELECT d.id,d.actual_model,d.actual_route,d.status,d.provider_execution_id,
                          d.logical_request_id,l.session_id,l.purpose,l.status AS logical_status,
                          {fields}
                   FROM dispatch d JOIN logical_request l ON l.id=d.logical_request_id
                   {join}
                   WHERE l.project_id=? AND (? IS NULL OR l.session_id=?)
                   ORDER BY d.created_at,d.id""",
                (project_id, session_id, session_id),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            try:
                item["projection"] = json.loads(item.pop("projection_json") or "null")
            except (TypeError, ValueError):
                item["projection"] = None
            result.append(item)
        return result

    @writer_transaction
    def mark_unknown(
        self,
        dispatch_id: str,
        reason: str,
        *,
        provider_diagnostics: dict[str, Any] | None = None,
    ) -> None:
        self._dispatch_transition(
            dispatch_id,
            expected=(DispatchStatus.RESERVED, DispatchStatus.EXECUTING),
            dispatch_status=DispatchStatus.UNKNOWN,
            logical_status=LogicalStatus.UNKNOWN,
            event="dispatch_outcome_unknown",
            error=reason,
            detail={"provider_diagnostics": provider_diagnostics} if provider_diagnostics else None,
        )

    @writer_transaction
    def mark_failed(
        self,
        dispatch_id: str,
        reason: str,
        *,
        failure_type: str = "provider_execution",
        provider_diagnostics: dict[str, Any] | None = None,
    ) -> None:
        """Record only a qualified terminal failure, never mere timeout/absence."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_schema(connection)
            row = connection.execute("SELECT * FROM dispatch WHERE id=?", (dispatch_id,)).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError(dispatch_id)
            dispatch = self._dispatch(row)
            if dispatch.status not in {DispatchStatus.RESERVED, DispatchStatus.EXECUTING}:
                connection.rollback()
                raise GenerationTransitionError(
                    f"dispatch {dispatch_id} cannot transition from {dispatch.status}"
                )
            now = _now()
            connection.execute(
                "UPDATE dispatch SET status=?,updated_at=? WHERE id=?",
                (DispatchStatus.FAILED, now, dispatch_id),
            )
            connection.execute(
                """UPDATE logical_request
                   SET status=?,last_error=?,failure_type=?,updated_at=? WHERE id=?""",
                (
                    LogicalStatus.FAILED,
                    reason,
                    failure_type,
                    now,
                    dispatch.logical_request_id,
                ),
            )
            self._event(
                connection,
                dispatch.logical_request_id,
                "dispatch_failed",
                {
                    "reason": reason,
                    "failure_type": failure_type,
                    **(
                        {"provider_diagnostics": provider_diagnostics}
                        if provider_diagnostics
                        else {}
                    ),
                },
                dispatch_id=dispatch_id,
            )
            connection.commit()

    @writer_transaction
    def record_provider_diagnostics(self, dispatch_id: str, diagnostics: dict[str, Any]) -> None:
        """Retain a newly inspected unknown receipt without changing custody.

        Reconciliation can first obtain exact receipt metadata after the request
        was already marked unknown. Repeated inspection of that same receipt
        carries no new evidence and must not grow the event log indefinitely.
        """
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_schema(connection)
            row = connection.execute("SELECT * FROM dispatch WHERE id=?", (dispatch_id,)).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError(dispatch_id)
            dispatch = self._dispatch(row)
            if dispatch.status is not DispatchStatus.UNKNOWN:
                connection.rollback()
                return
            prior = connection.execute(
                "SELECT detail_json FROM generation_event WHERE dispatch_id=? "
                "AND event_type IN ('dispatch_outcome_unknown','provider_diagnostics_observed') "
                "ORDER BY sequence DESC LIMIT 1",
                (dispatch_id,),
            ).fetchone()
            if prior is not None:
                previous = json.loads(prior["detail_json"]).get("provider_diagnostics")
                if isinstance(previous, dict) and (
                    previous.get("provider_event_digest")
                    == diagnostics.get("provider_event_digest")
                    and previous.get("provider_dispatch") == diagnostics.get("provider_dispatch")
                ):
                    connection.rollback()
                    return
            self._event(
                connection,
                dispatch.logical_request_id,
                "provider_diagnostics_observed",
                {"provider_diagnostics": diagnostics},
                dispatch_id=dispatch_id,
            )
            connection.commit()

    @staticmethod
    def _valid_available_closure(
        provider_dispatch: Any, exact_event_stream: Any, event_stream: bytes
    ) -> bool:
        def digest(value: Any) -> bool:
            return (
                isinstance(value, str)
                and value.startswith("sha256:")
                and len(value) == 71
                and all(c in "0123456789abcdef" for c in value[7:])
            )

        if (
            not digest(provider_dispatch)
            or not digest(exact_event_stream)
            or not isinstance(event_stream, bytes)
            or len(event_stream) > MAX_PROVIDER_EVENT_STREAM_BYTES
            or "sha256:" + hashlib.sha256(event_stream).hexdigest() != exact_event_stream
        ):
            return False
        try:
            event = json.loads(event_stream)
            # Native receipts are canonical. This also rejects duplicate keys,
            # noncanonical spellings, extra fields and ambiguous substitutions.
            if not isinstance(event, dict) or event_stream != _canonical(event):
                return False
            kind = event.get("event")
            if kind == "transport_failure":
                return set(event) == {"event", "class"} and event["class"] in {
                    "connect",
                    "timeout",
                    "body",
                    "other",
                }
            headers = event.get("headers")
            status = event.get("status")
            if (
                not isinstance(status, int)
                or isinstance(status, bool)
                or not 0 <= status <= 2**16 - 1
                or not isinstance(headers, dict)
                or any(
                    not isinstance(k, str) or not isinstance(v, str) or len(v) > 512
                    for k, v in headers.items()
                )
            ):
                return False
            if kind == "http_response":
                if set(event) != {"event", "status", "headers", "protocol_terminal", "body"}:
                    return False
                encoded = event["body"]
                return (
                    isinstance(event["protocol_terminal"], bool)
                    and isinstance(encoded, str)
                    and base64.b64encode(base64.b64decode(encoded, validate=True)).decode("ascii")
                    == encoded
                )
            if kind == "response_limit_exceeded":
                maximum = event.get("maximum_bytes")
                return (
                    set(event) == {"event", "status", "headers", "maximum_bytes"}
                    and isinstance(maximum, int)
                    and not isinstance(maximum, bool)
                    and 0 < maximum <= 2**64 - 1
                )
        except (ValueError, TypeError, UnicodeDecodeError):
            return False
        return False

    @writer_transaction
    def record_execution_closure(
        self,
        dispatch_id: str,
        *,
        provider_dispatch: str,
        exact_event_stream: str,
        event_stream: bytes,
    ) -> None:
        """Retain proven local closure, leaving upstream outcome UNKNOWN.

        The caller is the executor after exact native Available receipt
        verification and matching its own durable provider transaction. This
        transaction independently checks bytes/digest and exact row binding.
        It grants new-request admission, never old-request repeat authority.
        """
        if not self._valid_available_closure(provider_dispatch, exact_event_stream, event_stream):
            raise GenerationTransitionError("invalid exact native Available closure receipt")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_schema(connection)
            dispatch_row = connection.execute(
                "SELECT * FROM dispatch WHERE id=?", (dispatch_id,)
            ).fetchone()
            if dispatch_row is None:
                connection.rollback()
                raise KeyError(dispatch_id)
            dispatch = self._dispatch(dispatch_row)
            request_row = connection.execute(
                "SELECT * FROM logical_request WHERE id=?", (dispatch.logical_request_id,)
            ).fetchone()
            assert request_row is not None
            request = self._logical(request_row)
            latest = connection.execute(
                "SELECT id FROM dispatch WHERE logical_request_id=? ORDER BY ordinal DESC LIMIT 1",
                (request.id,),
            ).fetchone()
            if (
                request.status is not LogicalStatus.UNKNOWN
                or dispatch.status is not DispatchStatus.UNKNOWN
                or dispatch.provider_execution_id != provider_dispatch
                or latest["id"] != dispatch_id
                or request.candidate_id is not None
                or dispatch.candidate_id is not None
                or connection.execute(
                    "SELECT 1 FROM generation_candidate WHERE dispatch_id=?", (dispatch_id,)
                ).fetchone()
                is not None
            ):
                connection.rollback()
                raise GenerationTransitionError(
                    "provider closure does not bind candidate-free unknown custody"
                )
            existing = self._execution_closure(connection, request.id)
            if existing is not None:
                connection.rollback()
                if existing["provider_event_digest"] != exact_event_stream:
                    raise GenerationTransitionError(
                        "closed execution receipt cannot be substituted"
                    )
                return
            self._event(
                connection,
                request.id,
                "provider_execution_closed",
                {
                    "schema_version": 1,
                    "basis": "providerd_available_event",
                    "request_digest": request.request_digest,
                    "dispatch_request_digest": dispatch.request_digest,
                    "provider_dispatch": provider_dispatch,
                    "provider_event_digest": exact_event_stream,
                    "event_stream_base64": base64.b64encode(event_stream).decode("ascii"),
                },
                dispatch_id=dispatch_id,
            )
            # Do not rewrite UNKNOWN, its error, identities or update timestamps.
            connection.commit()

    def _execution_closure(
        self, connection: sqlite3.Connection, request_id: str
    ) -> dict[str, Any] | None:
        row = connection.execute(
            """SELECT e.detail_json,e.created_at,d.provider_execution_id,
                      d.request_digest AS dispatch_digest,l.request_digest
               FROM generation_event e JOIN dispatch d ON d.id=e.dispatch_id
               JOIN logical_request l ON l.id=e.logical_request_id
               WHERE e.logical_request_id=? AND e.event_type='provider_execution_closed'
                 AND d.logical_request_id=l.id AND l.status='unknown' AND d.status='unknown'
                 AND l.candidate_id IS NULL AND d.candidate_id IS NULL
                 AND d.ordinal=(SELECT MAX(ordinal) FROM dispatch WHERE logical_request_id=l.id)
                 AND NOT EXISTS(SELECT 1 FROM generation_candidate WHERE dispatch_id=d.id)
               ORDER BY e.sequence DESC LIMIT 1""",
            (request_id,),
        ).fetchone()
        if row is None:
            return None
        try:
            proof = json.loads(row["detail_json"])
            if not isinstance(proof, dict) or row["detail_json"].encode("utf-8") != _canonical(
                proof
            ):
                return None
            if set(proof) != {
                "schema_version",
                "basis",
                "request_digest",
                "dispatch_request_digest",
                "provider_dispatch",
                "provider_event_digest",
                "event_stream_base64",
            }:
                return None
            encoded = proof.get("event_stream_base64")
            if not isinstance(encoded, str) or len(encoded) > 4 * (
                (MAX_PROVIDER_EVENT_STREAM_BYTES + 2) // 3
            ):
                return None
            event = base64.b64decode(encoded, validate=True)
            if (
                type(proof.get("schema_version")) is not int
                or proof["schema_version"] != 1
                or proof.get("basis") != "providerd_available_event"
                or proof.get("request_digest") != row["request_digest"]
                or proof.get("dispatch_request_digest") != row["dispatch_digest"]
                or proof.get("provider_dispatch") != row["provider_execution_id"]
                or not self._valid_available_closure(
                    proof.get("provider_dispatch"), proof.get("provider_event_digest"), event
                )
            ):
                return None
        except (ValueError, TypeError):
            return None
        return {
            "basis": proof["basis"],
            "provider_dispatch": proof["provider_dispatch"],
            "provider_event_digest": proof["provider_event_digest"],
            "closed_at": row["created_at"],
            "interruption_reason": (
                "provider_response_body_incomplete"
                if json.loads(event) == {"event": "transport_failure", "class": "body"}
                else "provider_response_incomplete"
            ),
        }

    def execution_closure(self, request_id: str) -> dict[str, Any] | None:
        with self._connect(readonly=True) as connection:
            return self._execution_closure(connection, request_id)

    def _blocking_conversation(
        self,
        connection: sqlite3.Connection,
        project_id: str,
        session_id: str,
        *,
        reservation: LogicalRequest | None = None,
    ) -> str | None:
        rows = connection.execute(
            """SELECT id,status,created_at,fallback_policy_json FROM logical_request
               WHERE project_id=? AND session_id=? AND purpose='conversation'
                 AND status IN ('queued','dispatching','candidate','unknown','failed')
               ORDER BY created_at,id""",
            (project_id, session_id),
        ).fetchall()
        for row in rows:
            if reservation is not None and row["id"] == reservation.id:
                continue
            if (
                row["status"] == LogicalStatus.UNKNOWN
                and self._execution_closure(connection, row["id"]) is not None
            ):
                continue
            if row["status"] == LogicalStatus.FAILED:
                count = connection.execute(
                    "SELECT COUNT(*) FROM dispatch WHERE logical_request_id=?", (row["id"],)
                ).fetchone()[0]
                if count >= 1 + len(json.loads(row["fallback_policy_json"])):
                    continue
            if (
                reservation is not None
                and row["status"] in {LogicalStatus.QUEUED, LogicalStatus.FAILED}
                and (row["created_at"], row["id"]) >= (reservation.created_at, reservation.id)
            ):
                # Legacy queues can contain several same-session requests.
                # Let the oldest reserve; new rows cannot bypass active custody.
                continue
            return row["id"]
        return None

    def blocking_conversation(self, project_id: str, session_id: str) -> str | None:
        with self._connect(readonly=True) as connection:
            return self._blocking_conversation(connection, project_id, session_id)

    def conversation_admission_available(self, project_id: str, session_id: str) -> bool:
        return self.blocking_conversation(project_id, session_id) is None

    @writer_transaction
    def settle_unknown_dispatch(
        self,
        logical_request_id: str,
        dispatch_id: str,
        reason: str,
        *,
        failure_type: str = "provider_unavailable",
        disposition: str,
        ground: str,
        expected_updated_at: str | None = None,
        provider_diagnostics: dict[str, Any] | None = None,
    ) -> None:
        """Settle exactly one unknown dispatch as failed against typed evidence.

        UNKNOWN retains custody precisely because the provider outcome could
        not be proven. Leaving it is legal only with a typed evidence ``ground``
        (never elapsed time), under compare-and-set preconditions that prove
        the operator and this transaction saw the same rows. Every check runs
        inside one immediate transaction and each UPDATE must land on exactly
        one row.
        """
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_schema(connection)

            def refuse(message: str) -> None:
                connection.rollback()
                raise GenerationTransitionError(message)

            request_row = connection.execute(
                "SELECT * FROM logical_request WHERE id=?", (logical_request_id,)
            ).fetchone()
            if request_row is None:
                connection.rollback()
                raise KeyError(logical_request_id)
            dispatch_row = connection.execute(
                "SELECT * FROM dispatch WHERE id=?", (dispatch_id,)
            ).fetchone()
            if dispatch_row is None:
                connection.rollback()
                raise KeyError(dispatch_id)
            request = self._logical(request_row)
            dispatch = self._dispatch(dispatch_row)
            if self._execution_closure(connection, logical_request_id) is not None:
                refuse("closed incomplete execution must remain unknown")
            if dispatch.logical_request_id != logical_request_id:
                refuse(f"dispatch {dispatch_id} does not belong to {logical_request_id}")
            if (
                request.status is not LogicalStatus.UNKNOWN
                or dispatch.status is not DispatchStatus.UNKNOWN
            ):
                refuse("only a request and dispatch that are both unknown can be settled")
            if expected_updated_at is not None and (
                request.updated_at != expected_updated_at
                or dispatch.updated_at != expected_updated_at
            ):
                refuse("unknown custody changed since the caller's evidence snapshot")
            if dispatch.candidate_id is not None:
                refuse("a dispatch holding a candidate can never be settled as failed")
            candidate_rows = connection.execute(
                "SELECT COUNT(*) FROM generation_candidate WHERE dispatch_id=?",
                (dispatch_id,),
            ).fetchone()[0]
            if candidate_rows:
                refuse("a dispatch holding a candidate can never be settled as failed")
            now = _now()
            cursor = connection.execute(
                "UPDATE dispatch SET status=?,updated_at=? WHERE id=? AND status=?",
                (DispatchStatus.FAILED, now, dispatch_id, DispatchStatus.UNKNOWN),
            )
            if cursor.rowcount != 1:
                refuse("dispatch settlement did not land on exactly one row")
            cursor = connection.execute(
                """UPDATE logical_request
                   SET status=?,last_error=?,failure_type=?,next_reconcile_at=NULL,
                       reconcile_attempts=0,updated_at=?
                   WHERE id=? AND status=?""",
                (
                    LogicalStatus.FAILED,
                    reason,
                    failure_type,
                    now,
                    logical_request_id,
                    LogicalStatus.UNKNOWN,
                ),
            )
            if cursor.rowcount != 1:
                refuse("request settlement did not land on exactly one row")
            self._event(
                connection,
                logical_request_id,
                "dispatch_failed",
                {
                    "reason": reason,
                    "failure_type": failure_type,
                    "disposition": disposition,
                    "ground": ground,
                    **(
                        {"provider_diagnostics": provider_diagnostics}
                        if provider_diagnostics
                        else {}
                    ),
                },
                dispatch_id=dispatch_id,
            )
            connection.commit()

    @writer_transaction
    def schedule_reconciliation(
        self,
        logical_request_id: str,
        *,
        next_reconcile_at: str,
        reconcile_attempts: int,
    ) -> None:
        """Persist the next permitted reconcile instant for an unresolved unknown.

        ``updated_at`` deliberately stays put: it is the operator's
        compare-and-set token for custody settlement, and reconcile backoff is
        bookkeeping, not a custody change.
        """
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_schema(connection)
            row = connection.execute(
                "SELECT status FROM logical_request WHERE id=?", (logical_request_id,)
            ).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError(logical_request_id)
            if LogicalStatus(row["status"]) is not LogicalStatus.UNKNOWN:
                connection.rollback()
                raise GenerationTransitionError(
                    "reconcile backoff applies only while a request is unknown"
                )
            connection.execute(
                """UPDATE logical_request
                   SET next_reconcile_at=?,reconcile_attempts=? WHERE id=?""",
                (next_reconcile_at, reconcile_attempts, logical_request_id),
            )
            connection.commit()

    @writer_transaction
    def clear_reconciliation_backoff(self, logical_request_id: str) -> None:
        """Drop reconcile bookkeeping once a request has left unknown."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_schema(connection)
            connection.execute(
                """UPDATE logical_request
                   SET next_reconcile_at=NULL,reconcile_attempts=0
                   WHERE id=? AND (next_reconcile_at IS NOT NULL OR reconcile_attempts<>0)""",
                (logical_request_id,),
            )

    @writer_transaction
    def accept_candidate(self, candidate_id: str, message_id: str) -> None:
        """Record application acceptance idempotently after the session append."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_schema(connection)
            row = connection.execute(
                "SELECT * FROM generation_candidate WHERE id=?", (candidate_id,)
            ).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError(candidate_id)
            candidate = self._candidate(row)
            request_row = connection.execute(
                "SELECT * FROM logical_request WHERE id=?", (candidate.logical_request_id,)
            ).fetchone()
            assert request_row is not None
            request = self._logical(request_row)
            if candidate.accepted_message_id is not None:
                connection.commit()
                if candidate.accepted_message_id != message_id:
                    raise GenerationTransitionError("candidate is bound to another session message")
                return
            if request.accepted_candidate_id not in {None, candidate_id}:
                connection.rollback()
                raise GenerationTransitionError("logical request accepted another candidate")
            now = _now()
            connection.execute(
                "UPDATE generation_candidate SET accepted_message_id=? WHERE id=?",
                (message_id, candidate_id),
            )
            # A candidate may have been application-blocked and then explicitly
            # fixed or overridden by the author. Acceptance restores the
            # dispatch's evidence-bearing terminal state; BLOCKED describes an
            # unresolved application decision, not provider execution.
            connection.execute(
                "UPDATE dispatch SET status=?,updated_at=? WHERE id=?",
                (DispatchStatus.CANDIDATE, now, candidate.dispatch_id),
            )
            connection.execute(
                """UPDATE logical_request SET status=?,accepted_candidate_id=?,updated_at=?
                   WHERE id=?""",
                (LogicalStatus.ACCEPTED, candidate_id, now, candidate.logical_request_id),
            )
            self._event(
                connection,
                candidate.logical_request_id,
                "candidate_accepted",
                {"message_id": message_id},
                dispatch_id=candidate.dispatch_id,
                candidate_id=candidate_id,
            )
            connection.commit()

    @writer_transaction
    def block_candidate(
        self,
        candidate_id: str,
        reason: str,
        *,
        failure_type: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Record a current application refusal without erasing response custody.

        `failure_type` is the machine-readable classification from the shared
        generation failure taxonomy. Clients must be able to recognise a
        context race without matching on the human-readable `reason` prose.
        """
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_schema(connection)
            row = connection.execute(
                "SELECT * FROM generation_candidate WHERE id=?", (candidate_id,)
            ).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError(candidate_id)
            candidate = self._candidate(row)
            request_row = connection.execute(
                "SELECT * FROM logical_request WHERE id=?", (candidate.logical_request_id,)
            ).fetchone()
            assert request_row is not None
            request = self._logical(request_row)
            if request.accepted_candidate_id is not None:
                connection.rollback()
                raise GenerationTransitionError("accepted candidate cannot become blocked")
            now = _now()
            connection.execute(
                "UPDATE dispatch SET status=?,updated_at=? WHERE id=?",
                (DispatchStatus.BLOCKED, now, candidate.dispatch_id),
            )
            connection.execute(
                "UPDATE logical_request SET status=?,last_error=?,failure_type=?,updated_at=? "
                "WHERE id=?",
                (
                    LogicalStatus.BLOCKED,
                    reason,
                    failure_type,
                    now,
                    candidate.logical_request_id,
                ),
            )
            self._event(
                connection,
                candidate.logical_request_id,
                "candidate_blocked",
                {"reason": reason, "failure_type": failure_type, **(detail or {})},
                dispatch_id=candidate.dispatch_id,
                candidate_id=candidate_id,
            )
            connection.commit()

    @writer_transaction
    def record_candidate_resolution(
        self,
        candidate_id: str,
        action: str,
        *,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Append a body-free audit event for an explicit writer decision."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_schema(connection)
            row = connection.execute(
                "SELECT * FROM generation_candidate WHERE id=?", (candidate_id,)
            ).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError(candidate_id)
            candidate = self._candidate(row)
            self._event(
                connection,
                candidate.logical_request_id,
                "candidate_resolution",
                {"action": action, **(detail or {})},
                dispatch_id=candidate.dispatch_id,
                candidate_id=candidate_id,
            )
            connection.commit()

    def get_request(self, logical_request_id: str) -> LogicalRequest | None:
        with self._connect(readonly=True) as connection:
            row = connection.execute(
                "SELECT * FROM logical_request WHERE id=?", (logical_request_id,)
            ).fetchone()
        return self._logical(row) if row is not None else None

    def get_by_client_id(self, project_id: str, client_request_id: str) -> LogicalRequest | None:
        with self._connect(readonly=True) as connection:
            row = connection.execute(
                "SELECT * FROM logical_request WHERE project_id=? AND client_request_id=?",
                (project_id, client_request_id),
            ).fetchone()
        return self._logical(row) if row is not None else None

    def find_by_request_digest(self, request_digest: str) -> LogicalRequest | None:
        with self._connect(readonly=True) as connection:
            row = connection.execute(
                "SELECT * FROM logical_request WHERE request_digest=?", (request_digest,)
            ).fetchone()
        return self._logical(row) if row is not None else None

    def list_requests(self, statuses: Iterable[LogicalStatus] = ()) -> list[LogicalRequest]:
        selected = tuple(str(status) for status in statuses)
        with self._connect(readonly=True) as connection:
            if selected:
                placeholders = ",".join("?" for _ in selected)
                rows = connection.execute(
                    f"SELECT * FROM logical_request WHERE status IN ({placeholders}) "
                    "ORDER BY created_at,id",
                    selected,
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM logical_request ORDER BY created_at,id"
                ).fetchall()
        return [self._logical(row) for row in rows]

    def get_dispatch(self, dispatch_id: str) -> Dispatch | None:
        with self._connect(readonly=True) as connection:
            row = connection.execute("SELECT * FROM dispatch WHERE id=?", (dispatch_id,)).fetchone()
        return self._dispatch(row) if row is not None else None

    def list_dispatches(self, logical_request_id: str) -> list[Dispatch]:
        with self._connect(readonly=True) as connection:
            rows = connection.execute(
                "SELECT * FROM dispatch WHERE logical_request_id=? ORDER BY ordinal",
                (logical_request_id,),
            ).fetchall()
        return [self._dispatch(row) for row in rows]

    def get_candidate(self, candidate_id: str) -> Candidate | None:
        with self._connect(readonly=True) as connection:
            row = connection.execute(
                "SELECT * FROM generation_candidate WHERE id=?", (candidate_id,)
            ).fetchone()
        return self._candidate(row) if row is not None else None

    def events(self, logical_request_id: str) -> list[dict[str, Any]]:
        with self._connect(readonly=True) as connection:
            rows = connection.execute(
                """SELECT sequence,dispatch_id,candidate_id,event_type,detail_json,created_at
                   FROM generation_event WHERE logical_request_id=? ORDER BY sequence""",
                (logical_request_id,),
            ).fetchall()
        return [
            {
                "sequence": row["sequence"],
                "dispatch_id": row["dispatch_id"],
                "candidate_id": row["candidate_id"],
                "event_type": row["event_type"],
                "detail": json.loads(row["detail_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    @writer_transaction
    def _dispatch_transition(
        self,
        dispatch_id: str,
        *,
        expected: DispatchStatus | tuple[DispatchStatus, ...],
        dispatch_status: DispatchStatus,
        logical_status: LogicalStatus,
        event: str,
        provider_execution_id: str | None = None,
        error: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        allowed = (expected,) if isinstance(expected, DispatchStatus) else expected
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_schema(connection)
            row = connection.execute("SELECT * FROM dispatch WHERE id=?", (dispatch_id,)).fetchone()
            if row is None:
                connection.rollback()
                raise KeyError(dispatch_id)
            dispatch = self._dispatch(row)
            if dispatch.status not in allowed:
                connection.rollback()
                raise GenerationTransitionError(
                    f"cannot move dispatch from {dispatch.status} to {dispatch_status}"
                )
            now = _now()
            connection.execute(
                """UPDATE dispatch SET status=?,provider_execution_id=COALESCE(?,provider_execution_id),
                   updated_at=? WHERE id=?""",
                (dispatch_status, provider_execution_id, now, dispatch_id),
            )
            connection.execute(
                "UPDATE logical_request SET status=?,last_error=?,updated_at=? WHERE id=?",
                (logical_status, error, now, dispatch.logical_request_id),
            )
            self._event(
                connection,
                dispatch.logical_request_id,
                event,
                {**({"reason": error} if error else {}), **(detail or {})},
                dispatch_id=dispatch_id,
            )
            connection.commit()

    @staticmethod
    def _read_dispatch_enabled(connection: sqlite3.Connection, project_id: str) -> bool:
        """Resolve the effective dispatch policy for one project.

        This is the only place a stored row is interpreted, and the only place
        the no-row default is applied, so `settings`, `dispatch_enabled`, and
        dispatch reservation always agree.
        """
        row = connection.execute(
            "SELECT dispatch_enabled FROM generation_settings WHERE project_id=?", (project_id,)
        ).fetchone()
        if row is None:
            return DEFAULT_DISPATCH_ENABLED
        return bool(row[0])

    @staticmethod
    def _event(
        connection: sqlite3.Connection,
        logical_request_id: str,
        event_type: str,
        detail: dict[str, Any],
        *,
        dispatch_id: str | None = None,
        candidate_id: str | None = None,
    ) -> None:
        connection.execute(
            """INSERT INTO generation_event(
                   logical_request_id,dispatch_id,candidate_id,event_type,detail_json,created_at
               ) VALUES(?,?,?,?,?,?)""",
            (
                logical_request_id,
                dispatch_id,
                candidate_id,
                event_type,
                _canonical(detail).decode(),
                _now(),
            ),
        )

    @staticmethod
    def _logical(row: sqlite3.Row) -> LogicalRequest:
        return LogicalRequest(
            id=row["id"],
            client_request_id=row["client_request_id"],
            project_id=row["project_id"],
            session_id=row["session_id"],
            purpose=row["purpose"],
            expected_revision=row["expected_revision"],
            canon_fingerprint=row["canon_fingerprint"],
            guidance_fingerprint=row["guidance_fingerprint"],
            original_model=row["original_model"],
            original_route=row["original_route"],
            fallback_policy=tuple(
                (item["model"], item["route"]) for item in json.loads(row["fallback_policy_json"])
            ),
            delivery_digest=row["delivery_digest"],
            estimated_prompt_tokens=row["estimated_prompt_tokens"],
            request_digest=row["request_digest"],
            status=LogicalStatus(row["status"]),
            candidate_id=row["candidate_id"],
            accepted_candidate_id=row["accepted_candidate_id"],
            last_error=row["last_error"],
            failure_type=row["failure_type"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            next_reconcile_at=row["next_reconcile_at"],
            reconcile_attempts=int(row["reconcile_attempts"]),
        )

    @staticmethod
    def _dispatch(row: sqlite3.Row) -> Dispatch:
        return Dispatch(
            id=row["id"],
            logical_request_id=row["logical_request_id"],
            ordinal=row["ordinal"],
            actual_model=row["actual_model"],
            actual_route=row["actual_route"],
            request_digest=row["request_digest"],
            status=DispatchStatus(row["status"]),
            provider_execution_id=row["provider_execution_id"],
            candidate_id=row["candidate_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _candidate(row: sqlite3.Row) -> Candidate:
        return Candidate(
            id=row["id"],
            logical_request_id=row["logical_request_id"],
            dispatch_id=row["dispatch_id"],
            response_digest=row["response_digest"],
            evidence_ref=row["evidence_ref"],
            accepted_message_id=row["accepted_message_id"],
            created_at=row["created_at"],
        )
