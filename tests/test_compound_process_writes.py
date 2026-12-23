# SPDX-License-Identifier: Apache-2.0
"""Real-process compound-writer serialization regressions."""

from __future__ import annotations

import multiprocessing as mp
from pathlib import Path

from gov_webui.artifact_store import ArtifactStore
from gov_webui.canon_review_store import CanonReviewStore
from gov_webui.manuscript_store import ManuscriptStore
from gov_webui.snapshot_store import ProjectSnapshotStore
from gov_webui.state_layout import contexts_root
from gov_webui.writer_lock import WriterLock


def _artifact(root: Path, store: ArtifactStore, title: str):
    return store.create(title=title, content=f"{title} v1")[0]


def _child(kind: str, root: Path, label: str, ready, start, loaded, outcomes) -> None:
    try:
        lock = WriterLock(root, create=False)
        context = contexts_root(root) / "novel-writing"
        if kind == "artifact":
            store = ArtifactStore(context / ".governor", writer_lock=lock)
            original = store._load_index

            def synchronized_read():
                index = original()
                loaded.set()
                start.wait(10)
                return index

            store._load_index = synchronized_read
            result = store.update(
                label,
                content=f"{label} v2",
                expected_current_version=1,
                expected_working_copy_revision=0,
                source="edit",
            )
            value = result[0].current_version
        else:
            if kind == "canon":
                store = CanonReviewStore(
                    context / "marginalia" / "canon-review.json",
                    project_id="default",
                    writer_lock=lock,
                )
            elif kind == "manuscript":
                store = ManuscriptStore(
                    context / "marginalia" / "manuscript.json", writer_lock=lock
                )
            else:
                store = ProjectSnapshotStore(
                    root / ".marginalia" / "shared" / "snapshots",
                    project_id="default",
                    writer_lock=lock,
                )
            ready.set()
            start.wait(10)
            if kind == "canon":
                value = store.add(kind="world_rule", statement=f"{label} statement").id
            elif kind == "manuscript":
                value = store.create(kind="scene", title=label).id
            else:
                value = store.create(
                    name=label,
                    payload={"conversations": [], "artifacts": [], "manuscript": {"nodes": []}},
                ).id
        outcomes.put((label, value, None))
    except Exception as error:
        outcomes.put((label, None, f"{type(error).__name__}: {error}"))


def _run_two(kind: str, root: Path, first: str, second: str, *, synchronized: bool = False) -> None:
    context = mp.get_context("fork")
    outcomes = context.Queue()
    children = []
    for label in (first, second):
        ready, start, loaded = context.Event(), context.Event(), context.Event()
        process = context.Process(
            target=_child,
            args=(kind, root, label, ready, start, loaded, outcomes),
        )
        children.append((process, ready, start, loaded))
        process.start()
    if synchronized:
        assert children[0][3].wait(10)
        for _, _, _, loaded in children[1:]:
            loaded.wait(0.2)
    else:
        for _, ready, _, _ in children:
            assert ready.wait(10)
    if synchronized:
        for _, _, start, _ in children:
            start.set()
        for _ in children:
            observed = outcomes.get(timeout=10)
            assert observed[2] is None, observed
    else:
        for _, _, start, _ in children:
            start.set()
            observed = outcomes.get(timeout=10)
            assert observed[2] is None, observed
    for process, _, _, _ in children:
        process.join(10)
        assert process.exitcode == 0


def test_artifact_updates_in_two_processes_retain_both_indexes(tmp_path: Path) -> None:
    lock = WriterLock(tmp_path, create=True)
    context = contexts_root(tmp_path) / "novel-writing"
    store = ArtifactStore(context / ".governor", writer_lock=lock)
    first = _artifact(tmp_path, store, "first")
    second = _artifact(tmp_path, store, "second")

    _run_two("artifact", tmp_path, first.id, second.id, synchronized=True)

    reopened = ArtifactStore(context / ".governor", writer_lock=lock)
    assert reopened.get(first.id)[0].current_version == 2
    assert reopened.get(second.id)[0].current_version == 2


def test_canon_adds_in_two_processes_allocate_distinct_ids_and_retain_both(tmp_path: Path) -> None:
    lock = WriterLock(tmp_path, create=True)
    context = contexts_root(tmp_path) / "novel-writing"
    CanonReviewStore(
        context / "marginalia" / "canon-review.json",
        project_id="default",
        writer_lock=lock,
    )

    _run_two("canon", tmp_path, "first", "second")

    reopened = CanonReviewStore(
        context / "marginalia" / "canon-review.json",
        project_id="default",
        writer_lock=lock,
    )
    items = reopened.list(status="all")
    assert {item.id for item in items} == {"cap-1", "cap-2"}
    assert {item.statement for item in items} == {"first statement", "second statement"}


def test_manuscript_creates_in_two_processes_retain_both_nodes(tmp_path: Path) -> None:
    lock = WriterLock(tmp_path, create=True)
    context = contexts_root(tmp_path) / "novel-writing"
    ManuscriptStore(context / "marginalia" / "manuscript.json", writer_lock=lock)

    _run_two("manuscript", tmp_path, "first", "second")

    reopened = ManuscriptStore(context / "marginalia" / "manuscript.json", writer_lock=lock)
    nodes, _ = reopened.list_nodes()
    assert {node.title for node in nodes} == {"first", "second"}


def test_snapshot_creates_in_two_processes_retain_both_index_entries(tmp_path: Path) -> None:
    lock = WriterLock(tmp_path, create=True)
    root = tmp_path / ".marginalia" / "shared" / "snapshots"
    ProjectSnapshotStore(root, project_id="default", writer_lock=lock)

    _run_two("snapshot", tmp_path, "first", "second")

    reopened = ProjectSnapshotStore(root, project_id="default", writer_lock=lock)
    snapshots = reopened.list()
    assert {snapshot.name for snapshot in snapshots} == {"first", "second"}
    for snapshot in snapshots:
        assert reopened.get(snapshot.id)[1]["manuscript"] == {"nodes": []}
