# SPDX-License-Identifier: Apache-2.0
"""Startup migration checks and scheduled-backup regressions."""

from __future__ import annotations

from writer_fixtures import generation_writer_lock

from gov_webui.writer_lock import WriterLock

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from gov_webui.artifact_store import ArtifactStore
from gov_webui.backup_worker import run_once
from gov_webui.library_store import LibraryStore
from gov_webui.ops import migration_preflight
from gov_webui.state_layout import contexts_root, shared_root


def _write_v1_library(path: Path) -> None:
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "default_project_id": "default",
                "projects": {
                    "default": {
                        "id": "default",
                        "name": "Existing novel",
                        "context_id": "novel-writing",
                        "archived": False,
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "updated_at": "2026-01-01T00:00:00+00:00",
                    }
                },
                "conversations": {},
                "updated_at": "2026-01-01T00:00:00+00:00",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def test_preflight_requires_explicit_supported_migration(tmp_path):
    library_path = shared_root(tmp_path) / "library.json"
    _write_v1_library(library_path)

    blocked = migration_preflight(
        data_root=tmp_path,
        default_context_id="novel-writing",
        apply_migrations=False,
    )
    applied = migration_preflight(
        data_root=tmp_path,
        default_context_id="novel-writing",
        apply_migrations=True,
        writer_lock=WriterLock(tmp_path, create=True),
    )

    assert blocked["ready"] is False
    assert blocked["migration_required"] is True
    assert json.loads(library_path.read_text())["schema_version"] == 2
    assert applied["ready"] is True
    assert applied["migration_applied"] is True
    assert applied["workspaces"] == 1


def test_preflight_rejects_a_future_schema_without_rewriting_it(tmp_path):
    path = shared_root(tmp_path) / "library.json"
    path.parent.mkdir(parents=True)
    original = '{"schema_version":99}\n'
    path.write_text(original)

    result = migration_preflight(
        data_root=tmp_path,
        default_context_id="novel-writing",
        apply_migrations=True,
        writer_lock=WriterLock(tmp_path, create=True),
    )

    assert result["ready"] is False
    assert "newer" in result["errors"][0]
    assert path.read_text() == original


def test_daily_worker_runs_once_per_utc_day_and_manual_policy_never_runs(tmp_path):
    data_root = tmp_path / "data"
    backup_root = tmp_path / "backups"
    library = LibraryStore(
        shared_root(data_root) / "library.json",
        default_context_id="novel-writing",
        writer_lock=generation_writer_lock(shared_root(data_root) / "library.json", create=True),
    )
    library.update_workspace(
        "default",
        backup_enabled=True,
        backup_schedule="daily",
        backup_hour_utc=4,
    )
    now = datetime(2026, 8, 20, 5, tzinfo=timezone.utc)

    first = run_once(
        data_root=data_root,
        backup_root=backup_root,
        default_context_id="novel-writing",
        now=now,
    )
    duplicate = run_once(
        data_root=data_root,
        backup_root=backup_root,
        default_context_id="novel-writing",
        now=now,
    )
    library.update_workspace("default", backup_schedule="manual")
    manual = run_once(
        data_root=data_root,
        backup_root=backup_root,
        default_context_id="novel-writing",
        now=datetime(2026, 8, 21, 5, tzinfo=timezone.utc),
    )

    assert len(first) == 1
    assert first[0]["ok"] is True
    assert duplicate == []
    assert manual == []


def test_preflight_checks_artifact_content_hashes(tmp_path):
    LibraryStore(
        shared_root(tmp_path) / "library.json",
        default_context_id="novel-writing",
        writer_lock=generation_writer_lock(shared_root(tmp_path) / "library.json", create=True),
    )
    context = contexts_root(tmp_path) / "novel-writing"
    artifacts = ArtifactStore(
        context / ".governor",
        writer_lock=generation_writer_lock(context / ".governor", create=True),
    )
    artifact, _, _ = artifacts.create(
        title="Exact draft",
        content="This content is hash-bound.",
        kind="markdown",
        language="",
    )
    healthy = migration_preflight(
        data_root=tmp_path,
        default_context_id="novel-writing",
    )

    content_path = (
        context / ".governor" / ".governor" / "artifacts" / "content" / artifact.id / "v1.txt"
    )
    content_path.write_text("tampered")
    damaged = migration_preflight(
        data_root=tmp_path,
        default_context_id="novel-writing",
    )

    assert healthy["ready"] is True
    assert damaged["ready"] is False
    assert any("artifact content hash mismatch" in item for item in damaged["errors"])


class _FakeGateway:
    def __init__(self, *, outcome: Exception | dict | None = None) -> None:
        self.outcome = outcome
        self.fetches: list[tuple[str, str]] = []

    def fetch(self, dispatch: str, *, selected_model: str):
        self.fetches.append((dispatch, selected_model))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _unknown_custody(data_root: Path):
    from gov_webui.generation_store import GenerationStore

    store = GenerationStore(
        contexts_root(data_root) / "novel-writing" / "marginalia" / "generation.sqlite",
        writer_lock=generation_writer_lock(
            contexts_root(data_root) / "novel-writing" / "marginalia" / "generation.sqlite"
        ),
    )
    request = store.create_request(
        client_request_id="stuck",
        project_id="project-a",
        session_id="session-a",
        expected_revision=0,
        canon_fingerprint="sha256:canon",
        guidance_fingerprint="sha256:guidance",
        original_model="writer-primary",
        original_route="provider-primary",
        request={"messages": [{"role": "user", "content": "Write"}]},
    ).request
    store.set_dispatch_enabled("project-a", True)
    dispatch = store.reserve_dispatch(request.id)
    provider_dispatch = "sha256:" + "a" * 64
    store.mark_executing(dispatch.id, provider_dispatch)
    store.mark_unknown(dispatch.id, "browser wait ended; provider outcome unavailable")
    return store, store.get_request(request.id), store.get_dispatch(dispatch.id), provider_dispatch


def test_settle_unknown_dispatch_dry_run_verifies_but_writes_nothing(tmp_path: Path) -> None:
    from gov_webui.generation_executor import ProviderOutcomeUnknown
    from gov_webui.ops import settle_unknown_dispatch

    data_root = tmp_path / "data"
    store, request, dispatch, provider_dispatch = _unknown_custody(data_root)
    gateway = _FakeGateway(outcome=ProviderOutcomeUnknown("provider custody is unresolved"))

    result = settle_unknown_dispatch(
        data_root=data_root,
        request_id=request.id,
        dispatch_id=dispatch.id,
        expected_updated_at=request.updated_at,
        ground="providerd_refused_before_send",
        gateway=gateway,
    )

    assert result["ready"] is True
    assert result["applied"] is False
    assert result["provider_dispatch"] == provider_dispatch
    assert result["live_provider_phase"] == "ProviderOutcomeUnknown"
    assert gateway.fetches == [(provider_dispatch, "writer-primary")]
    assert store.get_request(request.id).status.value == "unknown"
    assert store.get_dispatch(dispatch.id).status.value == "unknown"


def test_settle_unknown_dispatch_apply_is_terminal_and_replay_refused(tmp_path: Path) -> None:
    from gov_webui.generation_executor import ProviderOutcomeUnknown
    from gov_webui.ops import settle_unknown_dispatch

    data_root = tmp_path / "data"
    store, request, dispatch, _ = _unknown_custody(data_root)
    gateway = _FakeGateway(outcome=ProviderOutcomeUnknown("provider custody is unresolved"))

    applied = settle_unknown_dispatch(
        data_root=data_root,
        request_id=request.id,
        dispatch_id=dispatch.id,
        expected_updated_at=request.updated_at,
        ground="providerd_refused_before_send",
        apply=True,
        gateway=gateway,
    )

    assert applied["ready"] is True
    assert applied["applied"] is True
    settled = store.get_request(request.id)
    assert settled.status.value == "failed"
    assert settled.failure_type == "provider_unavailable"
    event = store.events(request.id)[-1]
    assert event["event_type"] == "dispatch_failed"
    assert event["detail"]["disposition"] == "operator_settlement"
    assert event["detail"]["ground"] == "providerd_refused_before_send"
    assert event["detail"]["failure_type"] == "provider_unavailable"

    replayed = settle_unknown_dispatch(
        data_root=data_root,
        request_id=request.id,
        dispatch_id=dispatch.id,
        expected_updated_at=request.updated_at,
        ground="providerd_refused_before_send",
        apply=True,
        gateway=gateway,
    )
    assert replayed["ready"] is False
    assert replayed["applied"] is False


def test_settle_unknown_dispatch_refuses_inconsistent_or_held_outcomes(
    tmp_path: Path,
) -> None:
    from gov_webui.generation_executor import (
        ProviderDefinitiveFailure,
        ProviderOutcomeUnknown,
        ProviderRefusedBeforeSend,
    )
    from gov_webui.ops import settle_unknown_dispatch

    data_root = tmp_path / "data"
    store, request, dispatch, _ = _unknown_custody(data_root)

    # The connect-class ground requires providerd to hold connect-class evidence.
    inconsistent = settle_unknown_dispatch(
        data_root=data_root,
        request_id=request.id,
        dispatch_id=dispatch.id,
        expected_updated_at=request.updated_at,
        ground="providerd_transport_connect_predispatch",
        gateway=_FakeGateway(outcome=ProviderOutcomeUnknown("unresolved: body")),
    )
    assert inconsistent["ready"] is False

    consistent = settle_unknown_dispatch(
        data_root=data_root,
        request_id=request.id,
        dispatch_id=dispatch.id,
        expected_updated_at=request.updated_at,
        ground="providerd_transport_connect_predispatch",
        gateway=_FakeGateway(
            outcome=ProviderRefusedBeforeSend("provider transport failed before send: connect")
        ),
    )
    assert consistent["ready"] is True
    assert consistent["applied"] is False

    # A completed response held by providerd is candidate-grade custody.
    held = settle_unknown_dispatch(
        data_root=data_root,
        request_id=request.id,
        dispatch_id=dispatch.id,
        expected_updated_at=request.updated_at,
        ground="operator_attested_no_send",
        gateway=_FakeGateway(outcome={"outcome": "authored", "content": "Held response"}),
    )
    assert held["ready"] is False
    assert "completed response" in held["errors"][0]

    terminal = settle_unknown_dispatch(
        data_root=data_root,
        request_id=request.id,
        dispatch_id=dispatch.id,
        expected_updated_at=request.updated_at,
        ground="operator_attested_no_send",
        gateway=_FakeGateway(outcome=ProviderDefinitiveFailure("provider returned status 400")),
    )
    assert terminal["ready"] is False

    stale = settle_unknown_dispatch(
        data_root=data_root,
        request_id=request.id,
        dispatch_id=dispatch.id,
        expected_updated_at="2026-01-01T00:00:00+00:00",
        ground="operator_attested_no_send",
        gateway=_FakeGateway(outcome=ProviderOutcomeUnknown("unresolved")),
    )
    assert stale["ready"] is False

    missing = settle_unknown_dispatch(
        data_root=data_root,
        request_id="gen_missing",
        dispatch_id=dispatch.id,
        expected_updated_at=request.updated_at,
        ground="operator_attested_no_send",
        gateway=_FakeGateway(outcome=ProviderOutcomeUnknown("unresolved")),
    )
    assert missing["ready"] is False
    assert store.get_request(request.id).status.value == "unknown"


def test_settle_unknown_dispatch_refuses_a_candidate_holding_dispatch(tmp_path: Path) -> None:
    from gov_webui.generation_executor import ProviderOutcomeUnknown
    from gov_webui.ops import settle_unknown_dispatch

    data_root = tmp_path / "data"
    store, request, dispatch, _ = _unknown_custody(data_root)
    store.record_candidate(
        dispatch.id,
        response_digest="sha256:response",
        evidence_ref="evidence:key-1:blob-1",
    )

    result = settle_unknown_dispatch(
        data_root=data_root,
        request_id=request.id,
        dispatch_id=dispatch.id,
        expected_updated_at=store.get_request(request.id).updated_at,
        ground="operator_attested_no_send",
        gateway=_FakeGateway(outcome=ProviderOutcomeUnknown("unresolved")),
    )

    assert result["ready"] is False
    assert any("candidate" in error for error in result["errors"])


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()
    }


def _complete_preflight_project(root: Path):
    from gov_webui.generation_executor import ExecutorAttemptStore
    from gov_webui.generation_store import GenerationStore

    lock = WriterLock(root, create=True)
    library = LibraryStore(
        shared_root(root) / "library.json",
        default_context_id="novel-writing",
        writer_lock=lock,
    )
    context = contexts_root(root) / "novel-writing"
    generation_path = context / "marginalia" / "generation.sqlite"
    attempt_path = context / "marginalia" / "executor-attempts.sqlite"
    GenerationStore(generation_path, writer_lock=lock)
    ExecutorAttemptStore(attempt_path, writer_lock=lock)
    return lock, library.snapshot().projects["default"], context, generation_path, attempt_path


def test_apply_preflight_migrates_supported_attempt_schema(tmp_path: Path) -> None:
    import sqlite3

    lock, _, _, _, attempt_path = _complete_preflight_project(tmp_path)
    with lock.exclusive():
        attempt_path.unlink()
        for suffix in ("-wal", "-shm"):
            attempt_path.with_name(attempt_path.name + suffix).unlink(missing_ok=True)
        with sqlite3.connect(attempt_path) as connection:
            connection.execute(
                """CREATE TABLE executor_attempt (
                       attempt TEXT PRIMARY KEY,
                       marker TEXT NOT NULL UNIQUE,
                       dispatch_json TEXT NOT NULL,
                       dispatch_digest TEXT NOT NULL,
                       state TEXT NOT NULL,
                       outcome_json TEXT,
                       evidence_ref TEXT,
                       created_at TEXT NOT NULL,
                       updated_at TEXT NOT NULL
                   )"""
            )
            connection.execute(
                "INSERT INTO executor_attempt VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    "attempt-1",
                    "marker-1",
                    "{}",
                    "sha256:dispatch",
                    "reserved",
                    None,
                    None,
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                ),
            )
    before = _tree_bytes(tmp_path)

    blocked = migration_preflight(data_root=tmp_path, default_context_id="novel-writing")

    assert blocked["ready"] is False
    assert _tree_bytes(tmp_path) == before

    applied = migration_preflight(
        data_root=tmp_path,
        default_context_id="novel-writing",
        apply_migrations=True,
        writer_lock=WriterLock(tmp_path, create=False),
    )

    assert applied["ready"] is True, applied["errors"]
    assert applied["migration_applied"] is True
    with sqlite3.connect(attempt_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert connection.execute(
            "SELECT attempt,marker,state FROM executor_attempt"
        ).fetchone() == ("attempt-1", "marker-1", "reserved")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(executor_attempt)")}
        assert "provider_transaction_json" in columns


@pytest.mark.parametrize("shape", ["empty", "negative_version", "missing_columns"])
def test_apply_preflight_refuses_unsupported_attempt_sources_without_mutation(
    shape: str, tmp_path: Path
) -> None:
    import sqlite3

    lock, _, _, _, attempt_path = _complete_preflight_project(tmp_path)
    with lock.exclusive():
        with sqlite3.connect(attempt_path) as connection:
            connection.execute("PRAGMA journal_mode=DELETE")
            if shape == "negative_version":
                connection.execute("PRAGMA user_version=-1")
            elif shape == "missing_columns":
                connection.execute("DROP TABLE executor_attempt")
                connection.execute("CREATE TABLE executor_attempt(attempt TEXT PRIMARY KEY)")
                connection.execute("PRAGMA user_version=0")
        if shape == "empty":
            attempt_path.write_bytes(b"")
    before = _tree_bytes(tmp_path)

    result = migration_preflight(
        data_root=tmp_path,
        default_context_id="novel-writing",
        apply_migrations=True,
        writer_lock=WriterLock(tmp_path, create=False),
    )

    assert result["ready"] is False
    assert result["migration_applied"] is False
    assert _tree_bytes(tmp_path) == before


def test_apply_preflight_migrates_a_supported_legacy_generation_store(tmp_path: Path) -> None:
    import sqlite3

    lock, _, _, generation_path, _ = _complete_preflight_project(tmp_path)
    with lock.exclusive():
        generation_path.unlink()
        for suffix in ("-wal", "-shm"):
            generation_path.with_name(generation_path.name + suffix).unlink(missing_ok=True)
        with sqlite3.connect(generation_path) as connection:
            connection.execute(
                """CREATE TABLE generation_settings(
                       project_id TEXT PRIMARY KEY,
                       dispatch_enabled INTEGER NOT NULL,
                       fallback_policy_json TEXT NOT NULL DEFAULT '[]',
                       updated_at TEXT NOT NULL
                   )"""
            )
            connection.execute(
                "INSERT INTO generation_settings VALUES(?,?,?,?)",
                ("project-a", 0, "[]", "2026-01-01T00:00:00+00:00"),
            )

    applied = migration_preflight(
        data_root=tmp_path,
        default_context_id="novel-writing",
        apply_migrations=True,
        writer_lock=WriterLock(tmp_path, create=False),
    )

    assert applied["ready"] is True, applied["errors"]
    with sqlite3.connect(generation_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 6
        assert (
            connection.execute(
                "SELECT dispatch_enabled FROM generation_settings WHERE project_id='project-a'"
            ).fetchone()[0]
            == 1
        )
    before = _tree_bytes(tmp_path)
    inspected = migration_preflight(data_root=tmp_path, default_context_id="novel-writing")
    assert inspected["ready"] is True, inspected["errors"]
    assert _tree_bytes(tmp_path) == before


def test_preflight_healthy_complete_project_is_read_only(tmp_path: Path) -> None:
    from gov_webui.canon_context import ContextInput, replace_context
    from gov_webui.canon_promotion import CanonPromotionJournal
    from gov_webui.canon_review_store import CanonReviewStore
    from gov_webui.prompt_draft_store import PromptDraftStore
    from gov_webui.writer_continuity import Anchor, AnchorRegistry, AnchorType, Severity

    lock, project, context, _, _ = _complete_preflight_project(tmp_path)
    registry = AnchorRegistry(writer_lock=lock)
    registry.register(
        Anchor(
            id="char-ada",
            anchor_type=AnchorType.CANON,
            description="Ada is present",
            severity=Severity.REJECT,
        )
    )
    registry.save(context / ".governor" / "continuity" / "anchors.json")
    replace_context(context, ContextInput(), 0, writer_lock=lock)
    reviews = CanonReviewStore(
        context / "marginalia" / "canon-review.json",
        project_id=project.id,
        writer_lock=lock,
    )
    reviews.record_explicit_closure("char-ada", "characters")
    journal_path = context / "marginalia" / "canon-promotions.json"
    journal_path.write_text(
        CanonPromotionJournal().model_dump_json(by_alias=True), encoding="utf-8"
    )
    PromptDraftStore(context, project.context_id, writer_lock=lock).create(project.id)
    before = _tree_bytes(tmp_path)

    result = migration_preflight(data_root=tmp_path, default_context_id="novel-writing")

    assert result["ready"] is True, result["errors"]
    assert _tree_bytes(tmp_path) == before


@pytest.mark.parametrize(
    "kind",
    [
        "generation",
        "attempt",
        "anchors",
        "context",
        "authority",
        "promotion",
        "drafts",
    ],
)
def test_preflight_malformed_active_records_fail_without_changing_bytes(
    kind: str, tmp_path: Path
) -> None:
    _, _, context, generation_path, attempt_path = _complete_preflight_project(tmp_path)
    paths = {
        "generation": generation_path,
        "attempt": attempt_path,
        "anchors": context / ".governor" / "continuity" / "anchors.json",
        "context": context / "marginalia" / "canon-context.json",
        "authority": context / "marginalia" / "canon-authority.json",
        "promotion": context / "marginalia" / "canon-promotions.json",
        "drafts": context / "marginalia" / "prompt-drafts.json",
    }
    paths[kind].parent.mkdir(parents=True, exist_ok=True)
    paths[kind].write_bytes(b"{not valid durable state")
    before = _tree_bytes(tmp_path)

    result = migration_preflight(data_root=tmp_path, default_context_id="novel-writing")

    assert result["ready"] is False
    assert any(kind in error or "canon" in error or "prompt" in error for error in result["errors"])
    assert _tree_bytes(tmp_path) == before


@pytest.mark.parametrize("kind", ["generation", "attempt"])
def test_preflight_future_sqlite_in_wal_is_not_migrated(kind: str, tmp_path: Path) -> None:
    import sqlite3

    _, _, _, generation_path, attempt_path = _complete_preflight_project(tmp_path)
    path = generation_path if kind == "generation" else attempt_path
    with sqlite3.connect(path, isolation_level=None) as keeper:
        keeper.execute("PRAGMA wal_autocheckpoint=0")
        keeper.execute("PRAGMA user_version=99")
        assert path.with_name(path.name + "-wal").read_bytes()
        before = _tree_bytes(tmp_path)

        result = migration_preflight(
            data_root=tmp_path,
            default_context_id="novel-writing",
            apply_migrations=True,
            writer_lock=WriterLock(tmp_path, create=False),
        )

        assert result["ready"] is False
        assert any("future" in error and kind in error for error in result["errors"])
        assert _tree_bytes(tmp_path) == before
        assert keeper.execute("PRAGMA user_version").fetchone()[0] == 99


def test_preflight_checks_active_record_cross_invariants(tmp_path: Path) -> None:
    from gov_webui.canon_promotion import CanonPromotionIntent, CanonPromotionJournal
    from gov_webui.canon_review_store import CanonReviewStore
    from gov_webui.prompt_draft_store import PromptDraftState
    from gov_webui.writer_continuity import Anchor, AnchorType, Severity

    lock, project, context, _, _ = _complete_preflight_project(tmp_path)
    reviews = CanonReviewStore(
        context / "marginalia" / "canon-review.json",
        project_id=project.id,
        writer_lock=lock,
    )
    capture = reviews.add(kind="character", subject="Ada", statement="Ada is present")
    intent = CanonPromotionIntent(
        project_id="another-project",
        capture_id=capture.id,
        capture_fingerprint=capture.fingerprint(),
        anchor=Anchor(
            id="char-ada",
            anchor_type=AnchorType.CANON,
            description="Ada is present",
            severity=Severity.REJECT,
        ).to_dict(),
        created_at="2026-11-04T00:00:00+00:00",
    )
    (context / "marginalia" / "canon-promotions.json").write_text(
        CanonPromotionJournal(intents={capture.id: intent}).model_dump_json(by_alias=True),
        encoding="utf-8",
    )
    draft_path = context / "marginalia" / "prompt-drafts.json"
    draft_path.write_text(
        PromptDraftState(context_id="another-context").model_dump_json(), encoding="utf-8"
    )

    result = migration_preflight(data_root=tmp_path, default_context_id="novel-writing")

    assert result["ready"] is False
    assert any("promotion" in error and "project" in error for error in result["errors"])
    assert any("prompt" in error and "context" in error for error in result["errors"])
