# SPDX-License-Identifier: Apache-2.0
"""Creative-project persistence, isolation, and prompt rendering."""

from __future__ import annotations

from writer_fixtures import generation_writer_lock

from gov_webui.writer_lock import WriterLock

import json
import shutil
from pathlib import Path

import pytest

from gov_webui.creative_project import (
    CreativeProjectContextMismatch,
    CreativeProjectStore,
    CreativeProjectVersionConflict,
    render_project_context,
)


def test_project_configuration_survives_store_restart(tmp_path: Path) -> None:
    context_root = tmp_path / "contexts" / "sample-novel"
    first = CreativeProjectStore(
        context_root, "sample-novel", writer_lock=generation_writer_lock(context_root, create=True)
    )
    saved = first.update(
        project_brief="A winter-set epistolary ghost story.",
        collaborator_stance="Act as a continuity-conscious developmental collaborator.",
        voice_style_guidance="Restrained, tactile prose with dry humor.",
        expected_version=1,
    )

    restarted = CreativeProjectStore(
        context_root, "sample-novel", writer_lock=generation_writer_lock(context_root, create=True)
    ).get()

    assert restarted == saved
    assert restarted.version == 2
    assert (context_root / "marginalia" / "project.json").is_file()


def test_projects_are_isolated_by_context_root_and_identity(tmp_path: Path) -> None:
    project_a = CreativeProjectStore(
        tmp_path / "a", "project-a", writer_lock=generation_writer_lock(tmp_path / "a", create=True)
    )
    project_b = CreativeProjectStore(
        tmp_path / "b", "project-b", writer_lock=generation_writer_lock(tmp_path / "b", create=True)
    )
    project_a.update(
        project_brief="Project A: a lunar mystery.",
        collaborator_stance="Co-writer",
        voice_style_guidance="Spare",
    )
    project_b.update(
        project_brief="Project B: a comic village novel.",
        collaborator_stance="Critical editor",
        voice_style_guidance="Expansive",
    )

    assert "lunar" in project_a.get().project_brief
    assert "village" in project_b.get().project_brief
    assert project_a.path != project_b.path


def test_copied_project_file_fails_closed_in_another_context(tmp_path: Path) -> None:
    project_a = CreativeProjectStore(
        tmp_path / "a", "project-a", writer_lock=generation_writer_lock(tmp_path / "a", create=True)
    )
    project_a.update(
        project_brief="A-only direction",
        collaborator_stance="",
        voice_style_guidance="",
    )
    destination = tmp_path / "b" / "marginalia"
    destination.mkdir(parents=True)
    shutil.copyfile(project_a.path, destination / "project.json")

    with pytest.raises(CreativeProjectContextMismatch, match="project-a"):
        CreativeProjectStore(
            tmp_path / "b",
            "project-b",
            writer_lock=generation_writer_lock(tmp_path / "b", create=True),
        )


def test_project_update_rejects_stale_version(tmp_path: Path) -> None:
    store = CreativeProjectStore(
        tmp_path / "context",
        "novel",
        writer_lock=generation_writer_lock(tmp_path / "context", create=True),
    )
    store.update(
        project_brief="First",
        collaborator_stance="",
        voice_style_guidance="",
        expected_version=1,
    )

    with pytest.raises(CreativeProjectVersionConflict, match="current version is 2"):
        store.update(
            project_brief="Stale",
            collaborator_stance="",
            voice_style_guidance="",
            expected_version=1,
        )


def test_second_process_view_reloads_before_version_check(tmp_path: Path) -> None:
    root = tmp_path / "context"
    first = CreativeProjectStore(
        root, "novel", writer_lock=generation_writer_lock(root, create=True)
    )
    second = CreativeProjectStore(
        root, "novel", writer_lock=generation_writer_lock(root, create=True)
    )
    first.update(
        project_brief="First process",
        collaborator_stance="",
        voice_style_guidance="",
        expected_version=1,
    )

    with pytest.raises(CreativeProjectVersionConflict, match="current version is 2"):
        second.update(
            project_brief="Stale second process",
            collaborator_stance="",
            voice_style_guidance="",
            expected_version=1,
        )
    assert second.get().project_brief == "First process"


def test_prompt_block_contains_only_the_selected_projects_guidance(tmp_path: Path) -> None:
    store = CreativeProjectStore(
        tmp_path / "project",
        "project-a",
        writer_lock=generation_writer_lock(tmp_path / "project", create=True),
    )
    config = store.update(
        project_brief="The Glass Orchard",
        collaborator_stance="Challenge convenient plot turns.",
        voice_style_guidance="Lyrical but unsentimental.",
    )

    message = render_project_context(config)

    assert message is not None
    assert message["role"] == "system"
    assert "[MARGINALIA_PROJECT_CONTEXT_V1]" in message["content"]
    encoded = message["content"].split("\n", 2)[2].rsplit("\n", 1)[0]
    payload = json.loads(encoded)
    assert payload == {
        "project_brief": "The Glass Orchard",
        "collaborator_stance": "Challenge convenient plot turns.",
        "voice_style_guidance": "Lyrical but unsentimental.",
    }
    assert "project-a" not in message["content"]


def test_empty_project_adds_no_system_message(tmp_path: Path) -> None:
    config = CreativeProjectStore(
        tmp_path / "project",
        "empty",
        writer_lock=generation_writer_lock(tmp_path / "project", create=True),
    ).get()
    assert render_project_context(config) is None


def test_project_update_reconciles_post_replacement_failure(tmp_path: Path, monkeypatch) -> None:
    import os

    store = CreativeProjectStore(
        tmp_path / "project",
        "project-a",
        writer_lock=generation_writer_lock(tmp_path / "project", create=True),
    )
    real_replace = os.replace

    def fail_after_replace(source, destination):
        real_replace(source, destination)
        if Path(destination).name == "project.json":
            raise OSError("injected post-replacement failure")

    monkeypatch.setattr(os, "replace", fail_after_replace)
    updated = store.update(
        project_brief="Committed direction",
        collaborator_stance="Original stance",
        voice_style_guidance="Original voice",
        expected_version=1,
    )

    assert updated.version == 2
    assert store.get().project_brief == "Committed direction"
