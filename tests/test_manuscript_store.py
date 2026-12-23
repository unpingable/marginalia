from writer_fixtures import generation_writer_lock
from gov_webui.writer_lock import WriterLock
# SPDX-License-Identifier: Apache-2.0

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from gov_webui.manuscript_store import ManuscriptStore, ManuscriptStoreError


def test_manuscript_hierarchy_order_and_artifact_reference_survive_restart(
    tmp_path: Path,
) -> None:
    path = tmp_path / "manuscript.json"
    store = ManuscriptStore(path, writer_lock=generation_writer_lock(path, create=True))
    part = store.create(kind="part", title="Part One")
    chapter = store.create(kind="chapter", title="The Arrival", parent_id=part.id)
    first = store.create(
        kind="scene",
        title="At the station",
        parent_id=chapter.id,
        artifact_id="artifact-1",
        status="drafting",
    )
    second = store.create(
        kind="scene",
        title="The locked room",
        parent_id=chapter.id,
        artifact_id="artifact-2",
    )

    restored = ManuscriptStore(path, writer_lock=generation_writer_lock(path, create=True))
    nodes, version = restored.list_nodes()
    assert version == 5
    assert {node.id for node in nodes} == {part.id, chapter.id, first.id, second.id}
    assert restored.get(first.id).artifact_id == "artifact-1"
    assert restored.get(first.id).status == "drafting"


def test_move_reorders_siblings_and_rejects_cycles(tmp_path: Path) -> None:
    store = ManuscriptStore(
        tmp_path / "manuscript.json",
        writer_lock=generation_writer_lock(tmp_path / "manuscript.json", create=True),
    )
    part = store.create(kind="part", title="Part")
    chapter = store.create(kind="chapter", title="Chapter", parent_id=part.id)
    first = store.create(kind="scene", title="First", parent_id=chapter.id)
    second = store.create(kind="scene", title="Second", parent_id=chapter.id)

    store.move(second.id, parent_id=chapter.id, position=0)
    assert store.get(second.id).position == 0
    assert store.get(first.id).position == 1

    with pytest.raises(ValueError, match="descendant"):
        store.move(part.id, parent_id=chapter.id, position=0)


def test_update_unlinks_artifact_explicitly(tmp_path: Path) -> None:
    store = ManuscriptStore(
        tmp_path / "manuscript.json",
        writer_lock=generation_writer_lock(tmp_path / "manuscript.json", create=True),
    )
    scene = store.create(kind="scene", title="Scene", artifact_id="artifact-1")
    updated = store.update(
        scene.id,
        title="Revised scene",
        artifact_id=None,
        set_artifact=True,
        status="revised",
    )
    assert updated.title == "Revised scene"
    assert updated.artifact_id is None
    assert updated.status == "revised"


def test_delete_requires_children_to_be_handled_first(tmp_path: Path) -> None:
    store = ManuscriptStore(
        tmp_path / "manuscript.json",
        writer_lock=generation_writer_lock(tmp_path / "manuscript.json", create=True),
    )
    chapter = store.create(kind="chapter", title="Chapter")
    scene = store.create(kind="scene", title="Scene", parent_id=chapter.id)
    with pytest.raises(ValueError, match="child nodes"):
        store.delete(chapter.id)
    assert store.delete(scene.id) is True
    assert store.delete(chapter.id) is True


@pytest.fixture
def manuscript_case(tmp_path: Path):
    path = tmp_path / "manuscript.json"
    writer_lock = WriterLock(tmp_path, create=True)

    def fresh_store():
        return ManuscriptStore(path, writer_lock=writer_lock)

    store = fresh_store()
    part = store.create(kind="part", title="Part")
    chapter = store.create(kind="chapter", title="Chapter", parent_id=part.id)
    scene = store.create(kind="scene", title="Original scene", parent_id=chapter.id)
    return SimpleNamespace(
        path=path,
        store=store,
        fresh_store=fresh_store,
        part=part,
        chapter=chapter,
        scene=scene,
    )


def _manuscript_nodes(store):
    nodes, version = store.list_nodes()
    return [node.model_dump(mode="json") for node in nodes], version


@pytest.mark.parametrize("operation", ["create", "update", "move", "delete"])
@pytest.mark.parametrize("failure", ["before_replace", "after_replace"])
def test_failed_manuscript_save_reconciles_cached_and_fresh_state(
    manuscript_case, monkeypatch, operation, failure
):
    store = manuscript_case.store
    baseline, baseline_version = _manuscript_nodes(store)
    real_replace = os.replace

    def fail_replace(source, destination):
        if Path(destination) == manuscript_case.path:
            if failure == "after_replace":
                real_replace(source, destination)
            raise OSError(f"injected {failure}")
        real_replace(source, destination)

    def mutate():
        if operation == "create":
            return store.create(
                kind="scene",
                title="New scene",
                parent_id=manuscript_case.chapter.id,
            )
        if operation == "update":
            return store.update(manuscript_case.scene.id, title="Changed scene")
        if operation == "move":
            return store.move(manuscript_case.scene.id, parent_id=None, position=0)
        return store.delete(manuscript_case.scene.id)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_replace)
        if failure == "before_replace":
            with pytest.raises(ManuscriptStoreError):
                mutate()
        else:
            mutate()

    original, original_version = _manuscript_nodes(store)
    fresh, fresh_version = _manuscript_nodes(manuscript_case.fresh_store())
    assert original == fresh
    assert original_version == fresh_version

    if failure == "after_replace":
        assert original_version == baseline_version + 1
        if operation == "create":
            assert len(original) == len(baseline) + 1
        elif operation == "update":
            assert (
                next(node for node in original if node["id"] == manuscript_case.scene.id)["title"]
                == "Changed scene"
            )
        elif operation == "move":
            assert (
                next(node for node in original if node["id"] == manuscript_case.scene.id)[
                    "parent_id"
                ]
                is None
            )
        else:
            assert manuscript_case.scene.id not in {node["id"] for node in original}
        return

    assert original == baseline
    assert original_version == baseline_version
    follow_up = store.create(kind="scene", title="Follow-up")
    persisted, _ = _manuscript_nodes(manuscript_case.fresh_store())
    assert follow_up.id in {node["id"] for node in persisted}
    if operation == "create":
        assert "New scene" not in {node["title"] for node in persisted}
    elif operation == "update":
        assert (
            next(node for node in persisted if node["id"] == manuscript_case.scene.id)["title"]
            == "Original scene"
        )
    elif operation == "move":
        assert (
            next(node for node in persisted if node["id"] == manuscript_case.scene.id)["parent_id"]
            == manuscript_case.chapter.id
        )
    else:
        assert manuscript_case.scene.id in {node["id"] for node in persisted}
