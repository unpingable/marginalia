#!/usr/bin/env python3
"""Run one isolated previous-image compatibility operation or current quiescence check."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def _fixture(root: Path) -> dict:
    return json.loads((root / "fixture.json").read_text(encoding="utf-8"))


def _context(root: Path, fixture: dict) -> Path:
    return root / ".governor" / fixture["context_id"]


def read_v2(root: Path) -> dict:
    import sqlite3

    from gov_webui.artifact_store import ArtifactStore
    from gov_webui.generation_store import GenerationStore
    from gov_webui.library_store import LibraryStore
    from gov_webui.session_store import SessionStore
    from gov_webui.snapshot_store import ProjectSnapshotStore

    fixture = _fixture(root)
    context = _context(root, fixture)
    exported = json.loads((root / "export-v2.json").read_text(encoding="utf-8"))
    snapshots = ProjectSnapshotStore(
        root / "marginalia" / "snapshots", project_id=fixture["project_id"]
    )
    snapshot, checkpoint = snapshots.get(fixture["snapshot_id"])
    assert checkpoint == exported
    assert checkpoint["schema"] == "marginalia.creative-project-export/v2"
    artifact = next(
        item for item in checkpoint["artifacts"] if item["id"] == fixture["artifact_id"]
    )
    assert artifact["working_copy"]["content"] == "Unsaved version two"
    draft = next(item for item in checkpoint["prompt_drafts"] if item["id"] == fixture["draft_id"])
    assert draft["content"] == "Draft before rollback"
    assert "capability" not in draft and "capability_hash" not in draft
    artifacts = ArtifactStore(context / ".governor")
    working, base = artifacts.get_working_copy(fixture["artifact_id"])
    assert (working, base) == ("Unsaved version two", 2)
    sessions = SessionStore(context / "sessions")
    library = LibraryStore(
        root / "marginalia" / "library.json", default_context_id=fixture["context_id"]
    )
    deleted_absent = sessions.get(fixture["deleted_session_id"]) is None
    assert deleted_absent and fixture["deleted_session_id"] not in library.snapshot().conversations
    generations = GenerationStore(context / "marginalia" / "generation.sqlite")
    assert generations.settings(fixture["project_id"]).dispatch_enabled is True
    with sqlite3.connect(generations.path.absolute().as_uri() + "?mode=ro", uri=True) as connection:
        generation_schema = connection.execute("PRAGMA user_version").fetchone()[0]
    return {
        "schema": checkpoint["schema"],
        "working_copy": working,
        "draft": draft["content"],
        "checkpoint": snapshot.name,
        "deleted_session_absent": deleted_absent,
        "generation_schema": generation_schema,
    }


def write_artifact(root: Path) -> dict:
    from gov_webui.artifact_store import ArtifactStore

    fixture = _fixture(root)
    store = ArtifactStore(_context(root, fixture) / ".governor")
    meta, _, _ = store.get(fixture["artifact_id"])
    assert meta.current_version == 2
    assert meta.working_copy_revision == 2
    assert store.get_working_copy(meta.id) == ("Unsaved version two", 2)
    updated, content, _ = store.update(
        meta.id,
        content="Old image committed version three",
        expected_current_version=2,
        expected_working_copy_revision=2,
        source="edit",
        discard_working_copy=True,
    )
    assert content == "Old image committed version three"
    return {"current_version": updated.current_version}


def write_canon(root: Path) -> dict:
    from gov_webui.canon_review_store import CanonReviewStore
    from gov_webui.writer_continuity import Anchor, AnchorType, Severity, create_registry

    fixture = _fixture(root)
    context = _context(root, fixture)
    registry = create_registry(context / ".governor")
    assert registry.get("rule-1").description == "Wren: Wren cannot sail again."
    registry.register(
        Anchor(
            id="rule-old",
            anchor_type=AnchorType.DEFINITION,
            description="Canon added by previous image",
            severity=Severity.WARN,
        )
    )
    registry.save(context / ".governor" / "continuity" / "anchors.json")
    reviews = CanonReviewStore(
        context / "marginalia" / "canon-review.json", project_id=fixture["project_id"]
    )
    assert reviews.get(fixture["capture_id"]).status == "accepted"
    reviews.add(
        kind="world_rule",
        subject="Previous suggestion",
        statement="Suggestion written by previous image",
    )
    reviews.record_explicit_closure("rule-old", "previous category")
    return {"anchor": "rule-old"}


def write_project(root: Path) -> dict:
    from gov_webui.creative_project import CreativeProjectStore
    from gov_webui.generation_executor import DocketDispatch, ExecutorAttemptStore
    from gov_webui.generation_store import GenerationStore
    from gov_webui.library_store import LibraryStore
    from gov_webui.prompt_draft_store import PromptDraftStore
    from gov_webui.session_store import SessionStore

    fixture = _fixture(root)
    context = _context(root, fixture)
    creative = CreativeProjectStore(context, fixture["context_id"])
    current = creative.get()
    creative.update(
        project_brief="Brief written by previous image",
        collaborator_stance=current.collaborator_stance,
        voice_style_guidance=current.voice_style_guidance,
        expected_version=current.version,
    )
    drafts = PromptDraftStore(context, fixture["context_id"])
    draft = drafts.get(fixture["draft_id"], fixture["project_id"], fixture["capability"])
    drafts.put(
        draft.id,
        fixture["project_id"],
        fixture["capability"],
        "Draft written by previous image",
        draft.revision,
    )
    sessions = SessionStore(context / "sessions")
    assert sessions.update_title(fixture["session_id"], "Title written by previous image")
    assert sessions.get(fixture["deleted_session_id"]) is None
    library = LibraryStore(
        root / "marginalia" / "library.json", default_context_id=fixture["context_id"]
    )
    library.update_project(fixture["project_id"], name="Name written by previous image")
    assert fixture["deleted_session_id"] not in library.snapshot().conversations
    generations = GenerationStore(context / "marginalia" / "generation.sqlite")
    generations.set_dispatch_enabled(fixture["project_id"], False)
    attempts = ExecutorAttemptStore(context / "marginalia" / "executor-attempts.sqlite")
    dispatch = DocketDispatch(
        attempt="sha256:" + "a" * 64,
        marker="sha256:" + "b" * 64,
        work_schema="marginalia.generation-dispatch/v1",
        work="sha256:" + "c" * 64,
        subject="sha256:" + "d" * 64,
        scope="sha256:" + "e" * 64,
    )
    attempts.reserve(dispatch)
    return {"attempt": dispatch.attempt, "attempt_state": attempts.state(dispatch.attempt).value}


def assert_quiescent_for_previous_image(fixture: Path) -> None:
    from gov_webui.canon_promotion import CanonPromotionStore
    from gov_webui.canon_review_store import CanonReviewStore
    from gov_webui.library_store import LibraryStore
    from gov_webui.native_writer import pending_native_intents
    from gov_webui.ops import migration_preflight
    from gov_webui.session_store import SessionStore
    from gov_webui.state_layout import contexts_root, shared_root
    from gov_webui.writer_lock import WriterLock

    root = Path(fixture)
    lock = WriterLock(root, create=False)
    with lock.exclusive():
        library = LibraryStore(
            shared_root(root) / "library.json",
            default_context_id="novel-writing",
            writer_lock=lock,
        )
        for project in library.snapshot().projects.values():
            context = contexts_root(root) / project.context_id
            journal_path = context / "marginalia" / "canon-promotions.json"
            if journal_path.exists():
                reviews = CanonReviewStore(
                    context / "marginalia" / "canon-review.json",
                    project_id=project.id,
                    writer_lock=lock,
                )
                CanonPromotionStore(context, reviews, lock).reconcile()
            SessionStore(context / "sessions", writer_lock=lock).reconcile_deletions(
                library.has_conversation
            )
        result = migration_preflight(
            data_root=root,
            default_context_id="novel-writing",
            apply_migrations=False,
        )
        if not result["ready"]:
            raise RuntimeError("previous-image preflight failed: " + "; ".join(result["errors"]))
        for project in library.snapshot().projects.values():
            context = contexts_root(root) / project.context_id
            journal_path = context / "marginalia" / "canon-promotions.json"
            if journal_path.exists():
                journal = json.loads(journal_path.read_text(encoding="utf-8"))
                if journal.get("intents"):
                    raise RuntimeError("previous-image promotion intent remains unresolved")
            if list((context / "sessions" / ".deleted").glob("*.json")):
                raise RuntimeError("previous-image session tombstone remains unresolved")
        if pending_native_intents(root):
            raise RuntimeError("previous-image native custody remains unresolved")
        pending_library = shared_root(root) / "library.migration-1-2.pending.json"
        if pending_library.exists():
            raise RuntimeError("previous-image library migration remains unresolved")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "mode",
        choices=("read-v2", "write-artifact", "write-canon", "write-project", "quiescent"),
    )
    parser.add_argument("fixture", type=Path)
    args = parser.parse_args()
    if args.mode == "quiescent":
        assert_quiescent_for_previous_image(args.fixture)
        result = {"ready": True}
    else:
        result = {
            "read-v2": read_v2,
            "write-artifact": write_artifact,
            "write-canon": write_canon,
            "write-project": write_project,
        }[args.mode](args.fixture)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
