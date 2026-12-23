# SPDX-License-Identifier: Apache-2.0
"""Exact previous-source reads and writes against newly persisted project state."""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from gov_webui.artifact_store import ArtifactStore
from gov_webui.canon_promotion import (
    CanonPromotionIntent,
    CanonPromotionJournal,
    CanonPromotionStore,
)
from gov_webui.canon_review_store import CanonReviewStore
from gov_webui.creative_project import CreativeProjectStore
from gov_webui.generation_executor import AttemptState, ExecutorAttemptStore
from gov_webui.generation_store import GenerationStore
from gov_webui.library_store import LibraryStore
from gov_webui.manuscript_store import ManuscriptStore
from gov_webui.prompt_draft_store import PromptDraftStore
from gov_webui.session_store import SessionStore
from gov_webui.snapshot_store import ProjectSnapshotStore
from gov_webui.state_layout import contexts_root, migrate_state_layout, shared_root
from gov_webui.writer_continuity import Anchor, AnchorType, Severity, create_registry
from gov_webui.writer_lock import WriterLock


ROOT = Path(__file__).parents[1]
PROBE = ROOT / "tools" / "previous_image_probe.py"
PREVIOUS_COMMIT = "b46e9d3cf295af82fd6453c885cf6b03be52d3c3"
CURRENT_COMMIT = subprocess.check_output(
    ["git", "-c", f"safe.directory={ROOT}", "rev-parse", "HEAD"], cwd=ROOT, text=True
).strip()


def _previous_image() -> Path:
    configured = os.environ.get("MARGINALIA_PREVIOUS_IMAGE_DIR")
    if not configured:
        pytest.skip("exact previous-image source is not configured", allow_module_level=True)
    source = Path(configured)
    marker = source / "PREVIOUS_IMAGE_COMMIT"
    if marker.is_file():
        identity = marker.read_text(encoding="utf-8").strip()
    elif (source / ".git").exists():
        identity = subprocess.check_output(
            ["git", "-C", str(source), "rev-parse", "HEAD"], text=True
        ).strip()
    else:
        raise ValueError("previous image has no checkout identity or archive marker")
    if identity != PREVIOUS_COMMIT or not (source / "src" / "gov_webui").is_dir():
        raise ValueError(f"previous image identity is {identity}, expected {PREVIOUS_COMMIT}")
    return source


PREVIOUS_IMAGE = _previous_image()


def _load_probe():
    spec = importlib.util.spec_from_file_location("marginalia_previous_image_probe", PROBE)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _run_old(mode: str, root: Path) -> dict:
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(PREVIOUS_IMAGE / "src")
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [sys.executable, str(PROBE), mode, str(root)],
        cwd=ROOT,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def _new_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    from gov_webui import adapter

    root = tmp_path / "data"
    lock = WriterLock(root, create=True)
    migrate_state_layout(root, writer_lock=lock)
    context = contexts_root(root) / "novel-writing"
    library = LibraryStore(
        shared_root(root) / "library.json",
        default_context_id="novel-writing",
        writer_lock=lock,
    )
    project = library.get_project("default")
    creative = CreativeProjectStore(context, project.context_id, writer_lock=lock)
    creative.update(
        project_brief="Original brief",
        collaborator_stance="Original stance",
        voice_style_guidance="Original voice",
        expected_version=1,
    )
    artifacts = ArtifactStore(context / ".governor", writer_lock=lock)
    artifact, _, _ = artifacts.create(
        title="Rollback scene",
        content="Committed version one",
        kind="markdown",
        project_id=project.id,
    )
    artifacts.update(
        artifact.id,
        content="Committed version two",
        expected_current_version=1,
        expected_working_copy_revision=0,
        source="generated_revision",
        revision_provenance={"receipt": "new-sidecar"},
        _allow_generated_revision_source=True,
    )
    artifacts.save_working_copy(
        artifact.id,
        content="Unsaved version two",
        base_version=2,
        expected_working_copy_revision=1,
    )

    reviews = CanonReviewStore(
        context / "marginalia" / "canon-review.json",
        project_id=project.id,
        writer_lock=lock,
    )
    capture = reviews.add(
        kind="world_rule",
        subject="Wren",
        statement="Wren cannot sail again.",
    )
    request = SimpleNamespace(
        capture_type="world_rule",
        name="Wren",
        description="Wren cannot sail again.",
        project_id=project.id,
        closes_category="military service",
    )
    registry = create_registry(context / ".governor", writer_lock=lock)
    promoted = CanonPromotionStore(context, reviews, lock).accept(capture.id, request, registry)
    assert promoted == "rule-1"
    assert not json.loads(
        (context / "marginalia" / "canon-promotions.json").read_text(encoding="utf-8")
    )["intents"]

    sessions = SessionStore(context / "sessions", writer_lock=lock)
    kept = sessions.create(project.context_id, title="Session before rollback")
    library.add_conversation(kept.id, project.id)
    deleted = sessions.create(project.context_id, title="Completed deletion")
    library.add_conversation(deleted.id, project.id)
    assert sessions.delete_with_lifecycle(
        deleted.id,
        lambda: library.remove_conversation(deleted.id),
        has_lifecycle=library.has_conversation,
    )
    assert not list((context / "sessions" / ".deleted").glob("*.json"))

    drafts = PromptDraftStore(context, project.context_id, writer_lock=lock)
    draft, capability = drafts.create(project.id)
    drafts.put(draft.id, project.id, capability, "Draft before rollback", 0)
    generations = GenerationStore(context / "marginalia" / "generation.sqlite", writer_lock=lock)
    generations.set_dispatch_enabled(project.id, True)
    ExecutorAttemptStore(context / "marginalia" / "executor-attempts.sqlite", writer_lock=lock)
    manuscript = ManuscriptStore(context / "marginalia" / "manuscript.json", writer_lock=lock)

    monkeypatch.setattr(adapter, "_get_library_store", lambda: library)
    monkeypatch.setattr(adapter, "_get_creative_project_store", lambda _id: creative)
    monkeypatch.setattr(adapter, "_get_artifact_store", lambda _id: artifacts)
    monkeypatch.setattr(adapter, "_get_session_store", lambda _id: sessions)
    monkeypatch.setattr(adapter, "_get_manuscript_store", lambda _id: manuscript)
    monkeypatch.setattr(adapter, "_get_canon_review_store", lambda _id: reviews)
    monkeypatch.setattr(adapter, "_get_prompt_draft_store", lambda _id: drafts)
    monkeypatch.setattr(
        adapter,
        "_resolve_context",
        lambda _id: (SimpleNamespace(governor_dir=context / ".governor"), None),
    )
    payload = adapter._build_project_export_unlocked(project.id, 2)
    assert payload["schema"] == "marginalia.creative-project-export/v2"
    assert payload["artifacts"][0]["working_copy"]["content"] == "Unsaved version two"
    assert payload["prompt_drafts"][0]["content"] == "Draft before rollback"
    assert "capability_hash" not in payload["prompt_drafts"][0]
    (root / "export-v2.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    snapshots = ProjectSnapshotStore(
        shared_root(root) / "snapshots", project_id=project.id, writer_lock=lock
    )
    snapshot = snapshots.create(name="Rollback checkpoint", payload=payload)
    fixture = {
        "project_id": project.id,
        "context_id": project.context_id,
        "artifact_id": artifact.id,
        "capture_id": capture.id,
        "session_id": kept.id,
        "deleted_session_id": deleted.id,
        "draft_id": draft.id,
        "capability": capability,
        "snapshot_id": snapshot.id,
    }
    (root / "fixture.json").write_text(json.dumps(fixture), encoding="utf-8")
    return {"root": root, "lock": lock, **fixture}


def _fixture(root: Path) -> dict:
    return json.loads((root / "fixture.json").read_text(encoding="utf-8"))


def _run_old_writer(mode: str, state: dict) -> dict:
    _load_probe().assert_quiescent_for_previous_image(state["root"])
    return _run_old(mode, state["root"])


def test_previous_source_reads_v2_export_and_checkpoint(tmp_path, monkeypatch) -> None:
    state = _new_state(tmp_path, monkeypatch)

    observed = _run_old("read-v2", state["root"])

    assert observed["schema"] == "marginalia.creative-project-export/v2"
    assert observed["working_copy"] == "Unsaved version two"
    assert observed["draft"] == "Draft before rollback"
    assert observed["checkpoint"] == "Rollback checkpoint"
    assert observed["deleted_session_absent"] is True
    assert observed["generation_schema"] == 6
    print(f"previous={PREVIOUS_COMMIT} current={CURRENT_COMMIT} read-v2 passed")


def test_previous_artifact_write_preserves_new_revision_state(tmp_path, monkeypatch) -> None:
    state = _new_state(tmp_path, monkeypatch)

    observed = _run_old_writer("write-artifact", state)

    assert observed["current_version"] == 3
    reopened = ArtifactStore(
        state["root"] / ".governor" / "novel-writing" / ".governor",
        writer_lock=WriterLock(state["root"], create=False),
    )
    meta, content, _ = reopened.get(state["artifact_id"])
    assert content == "Old image committed version three"
    assert meta.current_version == 3
    assert meta.working_copy_revision == 3
    assert reopened.get_working_copy(meta.id) == (None, None)
    assert meta.versions[1].revision_provenance == {"receipt": "new-sidecar"}
    assert reopened.get_version(meta.id, 2) == "Committed version two"


def test_previous_canon_write_preserves_review_and_authority(tmp_path, monkeypatch) -> None:
    state = _new_state(tmp_path, monkeypatch)

    observed = _run_old_writer("write-canon", state)

    assert observed["anchor"] == "rule-old"
    context = state["root"] / ".governor" / "novel-writing"
    registry = create_registry(context / ".governor")
    assert registry.get("rule-1").description == "Wren: Wren cannot sail again."
    assert registry.get("rule-old").description == "Canon added by previous image"
    reviews = CanonReviewStore(
        context / "marginalia" / "canon-review.json", project_id=state["project_id"]
    )
    assert reviews.get(state["capture_id"]).status == "accepted"
    added = [item for item in reviews.list(status="all") if item.subject == "Previous suggestion"]
    assert len(added) == 1
    assert reviews.explicit_closure_for("rule-1") == "military service"
    assert reviews.explicit_closure_for("rule-old") == "previous category"


def test_previous_project_write_reopens_without_lost_state(tmp_path, monkeypatch) -> None:
    state = _new_state(tmp_path, monkeypatch)

    observed = _run_old_writer("write-project", state)

    assert observed["attempt_state"] == "reserved"
    context = state["root"] / ".governor" / "novel-writing"
    creative = CreativeProjectStore(context, state["context_id"]).get()
    assert creative.project_brief == "Brief written by previous image"
    assert creative.collaborator_stance == "Original stance"
    assert creative.voice_style_guidance == "Original voice"
    drafts = PromptDraftStore(context, state["context_id"])
    draft = drafts.get(state["draft_id"], state["project_id"], state["capability"])
    assert draft.content == "Draft written by previous image"
    assert draft.revision == 2
    sessions = SessionStore(context / "sessions")
    assert sessions.get(state["session_id"]).title == "Title written by previous image"
    assert sessions.get(state["deleted_session_id"]) is None
    library = LibraryStore(
        state["root"] / "marginalia" / "library.json", default_context_id="novel-writing"
    )
    assert library.get_project(state["project_id"]).name == "Name written by previous image"
    assert not library.has_conversation(state["deleted_session_id"])
    generations = GenerationStore(context / "marginalia" / "generation.sqlite")
    assert generations.settings(state["project_id"]).dispatch_enabled is False
    attempts = ExecutorAttemptStore(context / "marginalia" / "executor-attempts.sqlite")
    assert attempts.state(observed["attempt"]) is AttemptState.RESERVED
    with sqlite3.connect(attempts.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and path.suffix != ".lock"
    }


def test_unresolved_promotion_refuses_old_writer_without_mutation(tmp_path, monkeypatch) -> None:
    state = _new_state(tmp_path, monkeypatch)
    context = state["root"] / ".governor" / "novel-writing"
    reviews = CanonReviewStore(
        context / "marginalia" / "canon-review.json", project_id=state["project_id"]
    )
    capture = reviews.get(state["capture_id"])
    intent = CanonPromotionIntent(
        project_id=state["project_id"],
        capture_id=capture.id,
        capture_fingerprint=capture.fingerprint(),
        anchor=Anchor(
            id="rule-conflict",
            anchor_type=AnchorType.DEFINITION,
            description="Conflicting promotion",
            severity=Severity.WARN,
        ).to_dict(),
        created_at="2026-11-04T00:00:00+00:00",
    )
    (context / "marginalia" / "canon-promotions.json").write_text(
        CanonPromotionJournal(intents={capture.id: intent}).model_dump_json(by_alias=True),
        encoding="utf-8",
    )
    before = _tree_bytes(state["root"])

    with pytest.raises(RuntimeError):
        _run_old_writer("write-project", state)

    assert _tree_bytes(state["root"]) == before


def test_duplicate_session_tombstone_refuses_old_writer_without_mutation(
    tmp_path, monkeypatch
) -> None:
    state = _new_state(tmp_path, monkeypatch)
    sessions = state["root"] / ".governor" / "novel-writing" / "sessions"
    tombstone = sessions / ".deleted" / f"{state['session_id']}.json"
    tombstone.parent.mkdir(exist_ok=True)
    tombstone.write_bytes((sessions / f"{state['session_id']}.json").read_bytes())
    before = _tree_bytes(state["root"])

    with pytest.raises(RuntimeError):
        _run_old_writer("write-project", state)

    assert _tree_bytes(state["root"]) == before


def test_previous_image_identity_is_not_substituted(tmp_path, monkeypatch) -> None:
    (tmp_path / "PREVIOUS_IMAGE_COMMIT").write_text("0" * 40 + "\n", encoding="utf-8")
    monkeypatch.setenv("MARGINALIA_PREVIOUS_IMAGE_DIR", str(tmp_path))

    with pytest.raises(ValueError, match="previous image identity"):
        _previous_image()
