# SPDX-License-Identifier: Apache-2.0
"""Operational provenance, migration preflight, and recovery CLI."""

from __future__ import annotations

from gov_webui.writer_lock import WriterLock, WriterLockRequired

import argparse
import hashlib
import importlib.metadata
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from gov_webui.session_store import ChatSession, SessionStore
from gov_webui.context_ops import ContextOperations, run_build
from gov_webui.context_summary import ContextSummaryError, ContextSummaryStore

from gov_webui.artifact_store import ArtifactIndex
from gov_webui.ag_provider_gateway import AgProviderGateway
from gov_webui.backup_store import BackupError, WorkspaceBackupManager
from gov_webui.canon_context import read_context
from gov_webui.canon_promotion import CanonPromotionJournal
from gov_webui.canon_review_store import CanonAuthorityState, CanonReviewState
from gov_webui.creative_project import CreativeProjectConfig
from gov_webui.generation_schema import schema_connection
from gov_webui.generation_executor import (
    ExecutorAttemptStore,
    ExecutorError,
    ProviderDefinitiveFailure,
    ProviderOutcomeUnknown,
    ProviderRefusedBeforeSend,
)
from gov_webui.generation_store import (
    DispatchStatus,
    GenerationStore,
    GenerationTransitionError,
    LogicalStatus,
)
from gov_webui.library_store import LibraryStore, resolve_context_id
from gov_webui.manuscript_store import ManuscriptState
from gov_webui.snapshot_store import SnapshotIndex
from gov_webui.state_layout import contexts_root, discovered_contexts_root, discovered_shared_root


def application_version() -> str:
    try:
        return importlib.metadata.version("marginalia")
    except importlib.metadata.PackageNotFoundError:
        return "0.1.0"


def deployment_metadata() -> dict[str, str]:
    return {
        "version": application_version(),
        "build_sha": os.environ.get("MARGINALIA_BUILD_SHA", "unknown"),
        "build_time": os.environ.get("MARGINALIA_BUILD_TIME", "unknown"),
        "image_ref": os.environ.get("MARGINALIA_IMAGE_REF", "unknown"),
        "deployment_id": os.environ.get("MARGINALIA_DEPLOYMENT_ID", "unknown"),
    }


def schema_versions() -> dict[str, int]:
    return {
        "library": 2,
        "creative_project": 1,
        "artifact_index": 1,
        "manuscript": 1,
        "canon_review": 1,
        "snapshot_index": 1,
        "workspace_backup": 1,
        "context_policy": 1,
        "context_summary": 1,
    }


_GENERATION_LEGACY_COLUMNS = {
    "generation_settings": {"project_id", "dispatch_enabled", "updated_at"},
    "logical_request": {
        "id",
        "client_request_id",
        "project_id",
        "session_id",
        "expected_revision",
        "canon_fingerprint",
        "guidance_fingerprint",
        "original_model",
        "original_route",
        "fallback_policy_json",
        "request_digest",
        "request_json",
        "status",
        "candidate_id",
        "accepted_candidate_id",
        "last_error",
        "created_at",
        "updated_at",
    },
    "dispatch": {
        "id",
        "logical_request_id",
        "ordinal",
        "actual_model",
        "actual_route",
        "request_digest",
        "status",
        "provider_execution_id",
        "candidate_id",
        "created_at",
        "updated_at",
    },
    "generation_candidate": {
        "id",
        "logical_request_id",
        "dispatch_id",
        "response_digest",
        "evidence_ref",
        "accepted_message_id",
        "created_at",
    },
    "generation_event": {
        "sequence",
        "logical_request_id",
        "dispatch_id",
        "candidate_id",
        "event_type",
        "detail_json",
        "created_at",
    },
    "generation_usage": {
        "dispatch_id",
        "basis_json",
        "candidate_id",
        "response_digest",
        "projection_json",
        "created_at",
    },
}

_ATTEMPT_LEGACY_COLUMNS = {
    "executor_attempt": {
        "attempt",
        "marker",
        "dispatch_json",
        "dispatch_digest",
        "state",
        "outcome_json",
        "evidence_ref",
        "created_at",
        "updated_at",
    }
}


def _sqlite_preflight(
    path: Path,
    *,
    label: str,
    supported_version: int,
    required_tables: set[str],
    required_columns: dict[str, set[str]] | None = None,
    legacy_columns: dict[str, set[str]] | None = None,
    legacy_anchor_tables: set[str] | None = None,
) -> tuple[list[str], bool, bool]:
    if not path.exists():
        return [], False, False
    errors: list[str] = []
    try:
        with schema_connection(path) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > supported_version:
                return [f"{label} database has unsupported future schema {version}"], False, False
            integrity = connection.execute("PRAGMA integrity_check").fetchall()
            if [tuple(row) for row in integrity] != [("ok",)]:
                errors.append(f"{label} database failed SQLite integrity_check")
            foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
            if foreign_keys:
                errors.append(f"{label} database has foreign-key violations")
            if version < supported_version:
                if version < 0:
                    errors.append(f"{label} database has unsupported schema {version}")
                elif legacy_columns is None or not legacy_anchor_tables:
                    errors.append(f"{label} schema {version} has no supported migration")
                else:
                    tables = {
                        row[0]
                        for row in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        )
                    }
                    if not legacy_anchor_tables.intersection(tables):
                        errors.append(f"{label} database has no supported legacy anchor table")
                    for table, expected in legacy_columns.items():
                        if table not in tables:
                            continue
                        columns = {
                            row[1] for row in connection.execute(f"PRAGMA table_info({table})")
                        }
                        missing = expected - columns
                        if missing:
                            errors.append(
                                f"{label} legacy table {table} is missing columns: "
                                f"{', '.join(sorted(missing))}"
                            )
                migration_safe = not errors
                errors.append(f"{label} schema {version} requires migration to {supported_version}")
                return errors, True, migration_safe
            tables = {
                row[0]
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            missing_tables = required_tables - tables
            if missing_tables:
                errors.append(
                    f"{label} database is missing tables: {', '.join(sorted(missing_tables))}"
                )
            for table, expected in (required_columns or {}).items():
                columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
                missing = expected - columns
                if missing:
                    errors.append(
                        f"{label} database {table} is missing columns: {', '.join(sorted(missing))}"
                    )
    except (OSError, sqlite3.DatabaseError, WriterLockRequired) as exc:
        errors.append(f"invalid {label} database {path}: {exc}")
    return errors, False, False


def _active_record_preflight(
    *,
    context_root: Path,
    project: Any,
    reviews: CanonReviewState | None,
) -> tuple[list[str], int]:
    from gov_webui.prompt_draft_store import PromptDraftState, PromptDraftStore
    from gov_webui.writer_continuity import Anchor, AnchorRegistry

    errors: list[str] = []
    checked_files = 0
    anchors: dict[str, Anchor] = {}
    registry_available = False
    registry_path = context_root / ".governor" / "continuity" / "anchors.json"
    if registry_path.exists():
        checked_files += 1
        try:
            payload = json.loads(registry_path.read_text(encoding="utf-8"))
            records = payload["anchors"]
            if not isinstance(records, list):
                raise ValueError("canon anchors must be a list")
            registry = AnchorRegistry.from_dict(payload)
            if len(registry.all()) != len(records):
                raise ValueError("duplicate canon anchor identifiers")
            anchors = {anchor.id: anchor for anchor in registry.all()}
            registry_available = True
        except (OSError, ValueError, TypeError, KeyError) as exc:
            errors.append(f"invalid canon anchors {registry_path}: {exc}")

    if reviews is not None:
        for item in reviews.items.values():
            if item.status != "accepted":
                continue
            if not item.promoted_to:
                errors.append(f"accepted canon review {item.id} has no promoted anchor")
            elif not registry_available or item.promoted_to not in anchors:
                errors.append(
                    f"accepted canon review {item.id} references missing anchor {item.promoted_to}"
                )

    context_path = context_root / "marginalia" / "canon-context.json"
    if context_path.exists():
        checked_files += 1
        try:
            read_context(context_root)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            errors.append(f"invalid canon context {context_path}: {exc}")

    authority_path = context_root / "marginalia" / "canon-authority.json"
    if authority_path.exists():
        checked_files += 1
        try:
            authority = CanonAuthorityState.model_validate_json(
                authority_path.read_text(encoding="utf-8")
            )
            for prefix, sequence in authority.anchor_sequences.items():
                if not prefix or sequence < 1:
                    errors.append(f"invalid canon anchor sequence: {prefix!r}")
            for anchor_id, category in authority.explicit_closures.items():
                cleaned = " ".join(category.split())
                if not cleaned or cleaned != category:
                    errors.append(f"invalid canon authority category for {anchor_id}")
                if not registry_available or anchor_id not in anchors:
                    errors.append(f"canon authority references missing anchor {anchor_id}")
        except (OSError, ValueError, TypeError, KeyError) as exc:
            errors.append(f"invalid canon authority {authority_path}: {exc}")

    promotion_path = context_root / "marginalia" / "canon-promotions.json"
    if promotion_path.exists():
        checked_files += 1
        try:
            journal = CanonPromotionJournal.model_validate_json(
                promotion_path.read_text(encoding="utf-8")
            )
            for capture_id, intent in journal.intents.items():
                if capture_id != intent.capture_id:
                    errors.append(f"canon promotion key mismatch: {capture_id}")
                if intent.project_id != project.id:
                    errors.append(f"canon promotion belongs to another project: {capture_id}")
                try:
                    expected = Anchor.from_dict(intent.anchor)
                    if intent.base_anchor is not None:
                        Anchor.from_dict(intent.base_anchor)
                except (ValueError, TypeError, KeyError) as exc:
                    errors.append(f"invalid canon promotion anchor {capture_id}: {exc}")
                    continue
                capture = reviews.items.get(capture_id) if reviews is not None else None
                if capture is None:
                    errors.append(f"canon promotion capture is missing: {capture_id}")
                    continue
                if (
                    capture.project_id != intent.project_id
                    or capture.fingerprint() != intent.capture_fingerprint
                ):
                    errors.append(f"canon promotion capture changed: {capture_id}")
                if capture.status == "dismissed":
                    errors.append(f"canon promotion capture was dismissed: {capture_id}")
                if capture.status == "accepted" and capture.promoted_to != expected.id:
                    errors.append(f"canon promotion accepted with another anchor: {capture_id}")
                if intent.closes_category != " ".join(intent.closes_category.split()):
                    errors.append(f"invalid canon promotion category: {capture_id}")
        except (OSError, ValueError, TypeError, KeyError) as exc:
            errors.append(f"invalid canon promotion journal {promotion_path}: {exc}")

    draft_path = context_root / "marginalia" / "prompt-drafts.json"
    if draft_path.exists():
        checked_files += 1
        try:
            drafts = PromptDraftState.model_validate_json(draft_path.read_text(encoding="utf-8"))
            if drafts.schema_version != 1 or drafts.context_id != project.context_id:
                errors.append("prompt drafts have an unsupported schema or another context")
            for draft_id, draft in drafts.drafts.items():
                if draft_id != draft.id:
                    errors.append(f"prompt draft key mismatch: {draft_id}")
                if draft.project_id != project.id:
                    errors.append(f"prompt draft belongs to another project: {draft_id}")
                if len(draft.content) > PromptDraftStore.MAX_CONTENT:
                    errors.append(f"prompt draft is too long: {draft_id}")
                linked = (draft.session_id, draft.client_request_id)
                if (draft.state == "submitted") != all(linked):
                    errors.append(f"prompt draft submission is inconsistent: {draft_id}")
        except (OSError, ValueError, TypeError, KeyError) as exc:
            errors.append(f"invalid prompt drafts {draft_path}: {exc}")

    return errors, checked_files


def migration_preflight(
    *,
    data_root: Path,
    default_context_id: str,
    apply_migrations: bool = False,
    writer_lock: WriterLock | None = None,
) -> dict[str, Any]:
    """Read without authority; apply as one explicitly coordinated transaction."""
    if apply_migrations:
        from gov_webui.writer_placement import require_root_lock

        lock = require_root_lock(data_root, writer_lock)
        with lock.shared():
            return _migration_preflight(
                data_root=data_root,
                default_context_id=default_context_id,
                apply_migrations=True,
                writer_lock=lock,
            )
    return _migration_preflight(
        data_root=data_root,
        default_context_id=default_context_id,
        apply_migrations=False,
        writer_lock=None,
    )


def _migration_preflight(
    *,
    data_root: Path,
    default_context_id: str,
    apply_migrations: bool,
    writer_lock: WriterLock | None,
) -> dict[str, Any]:
    root = data_root.resolve()
    shared = discovered_shared_root(root)
    library_path = shared / "library.json"
    migration_required = False
    source_schema: int | None = None
    if library_path.exists():
        try:
            raw = json.loads(library_path.read_text(encoding="utf-8"))
            source_schema = int(raw.get("schema_version", 1))
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            return {
                "ready": False,
                "errors": [f"cannot read library schema: {exc}"],
                "migration_required": False,
                "schemas": schema_versions(),
            }
        if source_schema > schema_versions()["library"]:
            return {
                "ready": False,
                "errors": [f"library schema {source_schema} is newer than this application"],
                "migration_required": False,
                "schemas": schema_versions(),
            }
        migration_required = source_schema < schema_versions()["library"]
        if migration_required and not apply_migrations:
            return {
                "ready": False,
                "errors": [
                    f"library schema {source_schema} requires migration to "
                    f"{schema_versions()['library']}"
                ],
                "migration_required": True,
                "schemas": schema_versions(),
            }

    errors: list[str] = []
    checked_files = 0
    sessions = 0
    messages = 0
    loaded_session_ids: set[str] = set()
    try:
        library = LibraryStore(
            library_path,
            default_context_id=default_context_id,
            writer_lock=writer_lock,
        )
        state = library.snapshot()
    except Exception as exc:
        return {
            "ready": False,
            "errors": [f"library validation failed: {exc}"],
            "migration_required": migration_required,
            "schemas": schema_versions(),
        }

    migration_applied = migration_required and apply_migrations
    context_base = discovered_contexts_root(root)
    for project in state.projects.values():
        context_root = context_base / project.context_id
        for (
            label,
            filename,
            supported_version,
            tables,
            columns,
            legacy_columns,
            legacy_anchor_tables,
        ) in (
            (
                "generation",
                "generation.sqlite",
                GenerationStore.SCHEMA_VERSION,
                {
                    "generation_settings",
                    "logical_request",
                    "dispatch",
                    "generation_candidate",
                    "generation_event",
                    "generation_usage",
                },
                None,
                _GENERATION_LEGACY_COLUMNS,
                {"generation_settings", "logical_request"},
            ),
            (
                "executor attempt",
                "executor-attempts.sqlite",
                ExecutorAttemptStore.SCHEMA_VERSION,
                {"executor_attempt"},
                {
                    "executor_attempt": {
                        "attempt",
                        "marker",
                        "dispatch_json",
                        "dispatch_digest",
                        "state",
                        "outcome_json",
                        "evidence_ref",
                        "provider_transaction_json",
                        "provider_dispatch",
                        "exact_event_stream",
                        "response_digest",
                        "created_at",
                        "updated_at",
                    }
                },
                _ATTEMPT_LEGACY_COLUMNS,
                {"executor_attempt"},
            ),
        ):
            database_path = context_root / "marginalia" / filename
            database_errors, database_migration, migration_safe = _sqlite_preflight(
                database_path,
                label=label,
                supported_version=supported_version,
                required_tables=tables,
                required_columns=columns,
                legacy_columns=legacy_columns,
                legacy_anchor_tables=legacy_anchor_tables,
            )
            if apply_migrations and migration_safe:
                try:
                    store_type = GenerationStore if label == "generation" else ExecutorAttemptStore
                    store_type(database_path, writer_lock=writer_lock)
                except (
                    OSError,
                    sqlite3.DatabaseError,
                    WriterLockRequired,
                    GenerationTransitionError,
                    ExecutorError,
                ) as exc:
                    database_errors.append(f"{label} schema migration failed: {exc}")
                else:
                    migration_applied = True
                    database_errors, remaining_migration, _ = _sqlite_preflight(
                        database_path,
                        label=label,
                        supported_version=supported_version,
                        required_tables=tables,
                        required_columns=columns,
                        legacy_columns=legacy_columns,
                        legacy_anchor_tables=legacy_anchor_tables,
                    )
                    if remaining_migration:
                        database_errors.append(f"{label} schema migration did not complete")
            errors.extend(database_errors)
            migration_required = migration_required or database_migration
            checked_files += int(database_path.exists())

        sessions_dir = context_root / "sessions"
        session_store = SessionStore(sessions_dir)
        project_sessions: list[ChatSession] = []
        for path in sessions_dir.glob("*.json"):
            checked_files += 1
            try:
                session = ChatSession.from_dict(json.loads(path.read_text(encoding="utf-8")))
                if session.context_id != project.context_id:
                    errors.append(f"session project context mismatch: {session.id}")
                    continue
                if path != session_store._session_path(session.id):
                    errors.append(f"session filename does not match its identity: {session.id}")
                    continue
                if session.id in loaded_session_ids:
                    errors.append(f"duplicate session identity: {session.id}")
                    continue
                if session_store.get(session.id) is None:
                    errors.append(f"session cannot be reopened: {session.id}")
                    continue
                sessions += 1
                messages += len(session.messages)
                loaded_session_ids.add(session.id)
                project_sessions.append(session)
                lifecycle = state.conversations.get(session.id)
                if lifecycle is None or lifecycle.project_id != project.id:
                    errors.append(f"session lifecycle mismatch: {session.id}")
            except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                errors.append(f"invalid session {path}: {exc}")

        validators = {
            "creative project": (
                context_root / "marginalia" / "project.json",
                CreativeProjectConfig,
            ),
            "artifact index": (
                context_root / ".governor" / ".governor" / "artifacts" / "index.json",
                ArtifactIndex,
            ),
            "manuscript": (context_root / "marginalia" / "manuscript.json", ManuscriptState),
            "canon review": (context_root / "marginalia" / "canon-review.json", CanonReviewState),
            "snapshot index": (
                shared / "snapshots" / project.id / "index.json",
                SnapshotIndex,
            ),
        }
        for label, (path, model) in validators.items():
            if not path.exists():
                continue
            checked_files += 1
            try:
                model.model_validate_json(path.read_text(encoding="utf-8"))
            except (OSError, ValidationError, json.JSONDecodeError) as exc:
                errors.append(f"invalid {label} {path}: {exc}")

        artifact_ids: set[str] = set()

        context_store = ContextSummaryStore(context_root)
        if context_store.policy_path.exists():
            checked_files += 1
            try:
                context_store.policy()
            except ContextSummaryError as exc:
                errors.append(f"invalid context policy: {exc}")
        for session in project_sessions:
            for label, path, loader in (
                ("context summary", context_store.summary_path(session.id), context_store.load),
                (
                    "context summary work",
                    context_store.work_path(session.id),
                    context_store.load_work,
                ),
            ):
                if not path.exists():
                    continue
                checked_files += 1
                try:
                    loader(session if label == "context summary" else session.id)
                except ContextSummaryError as exc:
                    errors.append(f"invalid {label} for session {session.id}: {exc}")
        artifact_index_path = validators["artifact index"][0]
        if artifact_index_path.exists():
            try:
                artifact_state = ArtifactIndex.model_validate_json(
                    artifact_index_path.read_text(encoding="utf-8")
                )
                artifact_ids = set(artifact_state.artifacts)
                content_root = artifact_index_path.parent / "content"
                for artifact in artifact_state.artifacts.values():
                    if artifact.current_version not in {
                        version.version for version in artifact.versions
                    }:
                        errors.append(
                            f"artifact {artifact.id} current version is not in its history"
                        )
                    for version in artifact.versions:
                        content_path = content_root / artifact.id / f"v{version.version}.txt"
                        checked_files += 1
                        content = content_path.read_text(encoding="utf-8")
                        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
                        if digest != version.content_hash:
                            errors.append(
                                f"artifact content hash mismatch: {artifact.id} v{version.version}"
                            )
            except (OSError, ValidationError, json.JSONDecodeError) as exc:
                errors.append(f"artifact content validation failed: {exc}")

        manuscript_path = validators["manuscript"][0]
        if manuscript_path.exists():
            try:
                manuscript_state = ManuscriptState.model_validate_json(
                    manuscript_path.read_text(encoding="utf-8")
                )
                for node in manuscript_state.nodes.values():
                    if node.artifact_id and node.artifact_id not in artifact_ids:
                        errors.append(
                            f"manuscript node {node.id} references missing artifact "
                            f"{node.artifact_id}"
                        )
            except (OSError, ValidationError, json.JSONDecodeError) as exc:
                errors.append(f"manuscript linkage validation failed: {exc}")

        project_path = validators["creative project"][0]
        if project_path.exists():
            try:
                config = CreativeProjectConfig.model_validate_json(
                    project_path.read_text(encoding="utf-8")
                )
                if config.context_id != project.context_id:
                    errors.append(f"creative project context mismatch: {project.id}")
            except (OSError, ValidationError, json.JSONDecodeError) as exc:
                errors.append(f"creative project ownership validation failed: {exc}")

        review_path = validators["canon review"][0]
        reviews: CanonReviewState | None = None
        if review_path.exists():
            try:
                reviews = CanonReviewState.model_validate_json(
                    review_path.read_text(encoding="utf-8")
                )
                for item in reviews.items.values():
                    if item.project_id != project.id:
                        errors.append(f"canon review {item.id} belongs to another project")
            except (OSError, ValidationError, json.JSONDecodeError) as exc:
                errors.append(f"canon review ownership validation failed: {exc}")

        active_errors, active_checked = _active_record_preflight(
            context_root=context_root,
            project=project,
            reviews=reviews,
        )
        errors.extend(active_errors)
        checked_files += active_checked

        snapshot_path = validators["snapshot index"][0]
        if snapshot_path.exists():
            try:
                snapshot_state = SnapshotIndex.model_validate_json(
                    snapshot_path.read_text(encoding="utf-8")
                )
                for snapshot in snapshot_state.snapshots.values():
                    content_path = snapshot_path.parent / "content" / f"{snapshot.id}.json"
                    checked_files += 1
                    encoded = content_path.read_text(encoding="utf-8")
                    json.loads(encoded)
                    if hashlib.sha256(encoded.encode("utf-8")).hexdigest() != snapshot.content_hash:
                        errors.append(f"snapshot content hash mismatch: {snapshot.id}")
            except (OSError, ValidationError, json.JSONDecodeError) as exc:
                errors.append(f"snapshot content validation failed: {exc}")

    for record in state.conversations.values():
        if record.project_id not in state.projects:
            errors.append(
                f"conversation {record.session_id} references missing project {record.project_id}"
            )
        elif record.session_id not in loaded_session_ids:
            errors.append(f"conversation content is missing: {record.session_id}")
    return {
        "ready": not errors,
        "errors": errors,
        "migration_required": migration_required,
        "migration_applied": migration_applied,
        "source_library_schema": source_schema,
        "schemas": schema_versions(),
        "workspaces": len(state.workspaces),
        "projects": len(state.projects),
        "sessions": sessions,
        "messages": messages,
        "checked_files": checked_files,
    }


SETTLE_UNKNOWN_GROUNDS = (
    "providerd_refused_before_send",
    "providerd_transport_connect_predispatch",
    "operator_attested_no_send",
)

# The live providerd phase that remains consistent with each typed ground. A
# completed response held by providerd is never consistent: settling would
# discard candidate-grade custody.
_GROUND_CONSISTENT_PHASES = {
    "providerd_refused_before_send": (ProviderOutcomeUnknown, ProviderRefusedBeforeSend),
    "providerd_transport_connect_predispatch": (ProviderRefusedBeforeSend,),
    "operator_attested_no_send": (ProviderOutcomeUnknown, ProviderRefusedBeforeSend),
}


def settle_unknown_dispatch(
    *,
    data_root: Path,
    request_id: str,
    dispatch_id: str,
    expected_updated_at: str,
    ground: str,
    apply: bool = False,
    providerctl: Path | None = None,
    providerctl_config: Path | None = None,
    model_config: Path | None = None,
    gateway: Any | None = None,
) -> dict[str, Any]:
    """Apply an operator disposition to exactly one unknown dispatch.

    Unknown custody settles only against typed evidence, never elapsed time.
    The live providerd phase is verified against the claimed ground before
    anything is written; the store's compare-and-set then re-proves every
    precondition inside one immediate transaction. Dry run is the default.
    """
    if ground not in SETTLE_UNKNOWN_GROUNDS:
        return {"ready": False, "applied": False, "errors": [f"unsupported ground: {ground}"]}
    located: list[tuple[Path, Any]] = []
    for store_path in sorted(contexts_root(data_root).glob("*/marginalia/generation.sqlite")):
        candidate = GenerationStore(store_path).get_request(request_id)
        if candidate is not None:
            located.append((store_path, candidate))
    if len(located) != 1:
        return {
            "ready": False,
            "applied": False,
            "errors": [
                f"request {request_id} must resolve to exactly one generation store; "
                f"found {len(located)}"
            ],
        }
    store_path, request = located[0]
    store = GenerationStore(store_path, writer_lock=WriterLock(data_root, create=True))
    dispatch = store.get_dispatch(dispatch_id)
    errors: list[str] = []
    if dispatch is None:
        errors.append(f"dispatch {dispatch_id} does not exist")
    elif dispatch.logical_request_id != request_id:
        errors.append(f"dispatch {dispatch_id} does not belong to request {request_id}")
    if request.status is not LogicalStatus.UNKNOWN:
        errors.append(f"request is {request.status}, not unknown")
    if dispatch is not None and dispatch.status is not DispatchStatus.UNKNOWN:
        errors.append(f"dispatch is {dispatch.status}, not unknown")
    if dispatch is not None and dispatch.candidate_id is not None:
        errors.append("dispatch holds a candidate and can never be settled as failed")
    if dispatch is not None and (
        request.updated_at != expected_updated_at or dispatch.updated_at != expected_updated_at
    ):
        errors.append("updated_at no longer matches the operator's evidence snapshot")
    provider_dispatch = dispatch.provider_execution_id if dispatch is not None else None
    if dispatch is not None and not provider_dispatch:
        errors.append("dispatch records no provider execution to verify against providerd")
    if errors:
        return {"ready": False, "applied": False, "errors": errors}

    assert dispatch is not None and provider_dispatch is not None
    if gateway is None:
        if providerctl is None or providerctl_config is None or model_config is None:
            return {
                "ready": False,
                "applied": False,
                "errors": [
                    "providerctl, providerctl config, and model config are required "
                    "to verify the live providerd phase"
                ],
            }
        gateway = AgProviderGateway(providerctl, providerctl_config, model_config)
    try:
        gateway.fetch(provider_dispatch, selected_model=dispatch.actual_model)
    except _GROUND_CONSISTENT_PHASES[ground] as exc:
        live_phase = type(exc).__name__
    except ProviderDefinitiveFailure:
        return {
            "ready": False,
            "applied": False,
            "errors": [
                "providerd holds a terminal provider response; this is not a "
                "no-send settlement and must be reconciled as execution evidence"
            ],
        }
    except ExecutorError as exc:
        return {
            "ready": False,
            "applied": False,
            "errors": [f"live providerd phase could not be verified: {exc}"],
        }
    else:
        return {
            "ready": False,
            "applied": False,
            "errors": [
                "providerd holds a completed response for this dispatch; reconcile "
                "it as a candidate instead of settling it as failed"
            ],
        }

    reason = f"operator-settled unknown dispatch; ground: {ground}"
    result: dict[str, Any] = {
        "ready": True,
        "applied": False,
        "request_id": request_id,
        "dispatch_id": dispatch_id,
        "context": store_path.parent.parent.name,
        "provider_dispatch": provider_dispatch,
        "ground": ground,
        "live_provider_phase": live_phase,
        "failure_type": "provider_unavailable",
    }
    if not apply:
        return result
    try:
        store.settle_unknown_dispatch(
            request_id,
            dispatch_id,
            reason,
            failure_type="provider_unavailable",
            disposition="operator_settlement",
            ground=ground,
            expected_updated_at=expected_updated_at,
        )
    except (GenerationTransitionError, KeyError) as exc:
        return {**result, "ready": False, "errors": [str(exc)]}
    result["applied"] = True
    result["reason"] = reason
    return result


def _manager(args: argparse.Namespace) -> WorkspaceBackupManager:
    return WorkspaceBackupManager(
        data_root=Path(args.data_root),
        backup_root=Path(args.backup_root),
        default_context_id=args.context_id,
        deployment=deployment_metadata(),
        require_remote=os.environ.get("MARGINALIA_BACKUP_REQUIRE_REMOTE", "false").lower()
        in {"true", "1", "yes"},
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m gov_webui.ops")
    parser.add_argument("--data-root", default=os.environ.get("MARGINALIA_DATA_ROOT", "/data"))
    parser.add_argument(
        "--backup-root", default=os.environ.get("MARGINALIA_BACKUP_ROOT", "/backups")
    )
    parser.add_argument(
        "--context-id",
        default=os.environ.get("GOVERNOR_CONTEXT_ID"),
        help="default project context; omitted, the existing library's own value is used",
    )
    parser.add_argument("--model-config", default=os.environ.get("MARGINALIA_MODEL_CONFIG", ""))
    parser.add_argument(
        "--maintenance-model",
        default=os.environ.get("MARGINALIA_CONTEXT_MAINTENANCE_MODEL", "claude-context-summary"),
    )
    parser.add_argument("--governor-socket", default=os.environ.get("GOVERNOR_SOCKET", ""))
    commands = parser.add_subparsers(dest="command", required=True)
    preflight = commands.add_parser("preflight")
    preflight.add_argument("--apply-migrations", action="store_true")
    backup = commands.add_parser("backup")
    backup.add_argument("--workspace-id", required=True)
    verify = commands.add_parser("verify")
    verify.add_argument("archive")
    restore_test = commands.add_parser("restore-test")
    restore_test.add_argument("archive")
    restore = commands.add_parser("restore")
    restore.add_argument("archive")
    restore.add_argument("--target-data-root", required=True)
    settle = commands.add_parser("settle-unknown-dispatch")
    settle.add_argument("--request-id", required=True)
    settle.add_argument("--dispatch-id", required=True)
    settle.add_argument("--expected-updated-at", required=True)
    settle.add_argument("--ground", required=True, choices=SETTLE_UNKNOWN_GROUNDS)
    settle.add_argument("--apply", action="store_true")
    settle.add_argument("--providerctl", default=os.environ.get("MARGINALIA_AG_PROVIDERCTL", ""))
    settle.add_argument(
        "--providerctl-config",
        default=os.environ.get("MARGINALIA_AG_PROVIDERCTL_CONFIG", ""),
    )
    for name in ("context-plan", "context-build", "context-validate"):
        command = commands.add_parser(name)
        command.add_argument("--workspace-id")
        command.add_argument("--project-id")
        command.add_argument("--session-id")
    for name in ("context-activate", "context-deactivate"):
        command = commands.add_parser(name)
        command.add_argument("--workspace-id")
        command.add_argument("--project-id")
    return parser


def _context_operations(args: argparse.Namespace) -> ContextOperations:
    socket = Path(args.governor_socket) if args.governor_socket else None
    return ContextOperations(
        data_root=Path(args.data_root),
        default_context_id=args.context_id,
        model_config=Path(args.model_config) if args.model_config else None,
        maintenance_model=args.maintenance_model,
        socket_path=socket,
    )


def main() -> int:
    args = _parser().parse_args()
    args.context_id = resolve_context_id(Path(args.data_root), args.context_id)
    try:
        if args.command == "preflight":
            result = migration_preflight(
                data_root=Path(args.data_root),
                default_context_id=args.context_id,
                apply_migrations=args.apply_migrations,
                writer_lock=WriterLock(Path(args.data_root), create=True)
                if args.apply_migrations
                else None,
            )
        elif args.command == "backup":
            result = _manager(args).create(args.workspace_id)
        elif args.command == "verify":
            result = _manager(args).verify(Path(args.archive))
        elif args.command == "restore-test":
            result = _manager(args).restore_test(Path(args.archive))
        elif args.command == "restore":
            result = _manager(args).restore(
                Path(args.archive), target_data_root=Path(args.target_data_root)
            )
        elif args.command == "settle-unknown-dispatch":
            result = settle_unknown_dispatch(
                data_root=Path(args.data_root),
                request_id=args.request_id,
                dispatch_id=args.dispatch_id,
                expected_updated_at=args.expected_updated_at,
                ground=args.ground,
                apply=args.apply,
                providerctl=Path(args.providerctl) if args.providerctl else None,
                providerctl_config=Path(args.providerctl_config)
                if args.providerctl_config
                else None,
                model_config=Path(args.model_config) if args.model_config else None,
            )
        else:
            operations = _context_operations(args)
            filters = {
                "workspace_id": getattr(args, "workspace_id", None),
                "project_id": getattr(args, "project_id", None),
            }
            if args.command in {"context-plan", "context-build", "context-validate"}:
                filters["session_id"] = args.session_id
            if args.command == "context-plan":
                result = operations.plan(**filters)
            elif args.command == "context-build":
                result = run_build(operations, **filters)
            elif args.command == "context-validate":
                result = operations.validate(**filters)
            else:
                result = operations.activate(
                    enabled=args.command == "context-activate",
                    **filters,
                )
    except (BackupError, ContextSummaryError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0 if result.get("ready", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
