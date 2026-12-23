"""Public creative writer boundaries, including constructor publication."""

from writer_fixtures import generation_writer_lock

import multiprocessing as mp
from pathlib import Path

import pytest

from gov_webui.artifact_store import ArtifactStore
from gov_webui.session_store import SessionStore
from gov_webui.canon_review_store import CanonReviewStore
from gov_webui.manuscript_store import ManuscriptStore
from gov_webui.creative_project import CreativeProjectStore
from gov_webui.prompt_draft_store import PromptDraftStore
from gov_webui.library_store import LibraryStore
from gov_webui.snapshot_store import ProjectSnapshotStore
from gov_webui.writer_lock import WriterLock, WriterLockRequired


FAMILIES = (
    "artifact",
    "session",
    "canon",
    "manuscript",
    "creative",
    "prompt",
    "library",
    "snapshot",
)


def store_for(kind, root, **kwargs):
    if kind == "artifact":
        return ArtifactStore(root / "context", **kwargs)
    if kind == "session":
        return SessionStore(root / "sessions", **kwargs)
    if kind == "canon":
        return CanonReviewStore(root / "canon.json", project_id="p", **kwargs)
    if kind == "manuscript":
        return ManuscriptStore(root / "manuscript.json", **kwargs)
    if kind == "creative":
        return CreativeProjectStore(root / "context", "p", **kwargs)
    if kind == "prompt":
        return PromptDraftStore(root / "context", "p", **kwargs)
    if kind == "library":
        return LibraryStore(root / "library.json", default_context_id="p", **kwargs)
    return ProjectSnapshotStore(root / "snapshots", project_id="p", **kwargs)


def mutate(kind, store):
    if kind == "artifact":
        return store.create(title="Test", content="text", kind="text")
    if kind == "session":
        return store.create(context_id="p")
    if kind == "canon":
        return store.add(kind="character", statement="A fact")
    if kind == "manuscript":
        return store.create(kind="chapter", title="Test")
    if kind == "creative":
        return store.update(project_brief="Test", collaborator_stance="", voice_style_guidance="")
    if kind == "prompt":
        return store.create("p")
    if kind == "library":
        return store.create_project("Test")
    return store.create(name="Test", payload={})


def tree(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("kind", FAMILIES)
def test_unlocked_mutation_preserves_tree_and_existing_reads(kind, tmp_path):
    locked = store_for(kind, tmp_path, writer_lock=WriterLock(tmp_path, create=True))
    mutate(kind, locked)
    before = tree(tmp_path)
    unlocked = store_for(kind, tmp_path)
    # Construction and reads of existing state must not need the root lock.
    if kind == "artifact":
        assert unlocked.list_all()[0]
    elif kind == "session":
        assert unlocked.list_summaries()
    elif kind == "canon":
        assert unlocked.list()
    elif kind == "manuscript":
        assert unlocked.list_nodes()[0]
    elif kind == "creative":
        assert unlocked.get().project_brief == "Test"
    elif kind == "prompt":
        unlocked.validate()
    elif kind == "library":
        assert unlocked.list_projects()
    else:
        assert unlocked.list()
    assert tree(tmp_path) == before
    with pytest.raises(WriterLockRequired):
        mutate(kind, unlocked)
    assert tree(tmp_path) == before


@pytest.mark.parametrize("kind", ["artifact", "canon", "manuscript", "library", "snapshot"])
def test_unlocked_bootstrap_preserves_tree(kind, tmp_path):
    with pytest.raises(WriterLockRequired):
        store_for(kind, tmp_path)
    assert tree(tmp_path) == {}
    assert list(tmp_path.iterdir()) == []


def child_write(kind, root, ready, done):
    store = store_for(kind, root, writer_lock=WriterLock(root, create=True))
    ready.set()
    mutate(kind, store)
    done.set()


@pytest.mark.parametrize("kind", ["artifact", "session", "canon", "library"])
def test_spawned_public_writer_waits_for_exclusive(kind, tmp_path):
    lock = WriterLock(tmp_path, create=True)
    store_for(kind, tmp_path, writer_lock=lock)
    ctx = mp.get_context("spawn")
    ready, done = ctx.Event(), ctx.Event()
    process = ctx.Process(target=child_write, args=(kind, tmp_path, ready, done))
    with lock.exclusive():
        process.start()
        assert ready.wait(10)
        assert not done.wait(0.15)
    assert done.wait(10)
    process.join(10)
    assert process.exitcode == 0


def observe_between_writes(root, begin, result, finish):
    from gov_webui.writer_lock import WriterLockTimeout

    assert begin.wait(10)
    try:
        with WriterLock(root, create=False, timeout_seconds=0.1).exclusive():
            result.send("intermediate")
    except WriterLockTimeout:
        result.send("blocked")
    assert finish.wait(10)
    with WriterLock(root, create=False).exclusive():
        library = LibraryStore(root / "library.json", default_context_id="p")
        sessions = SessionStore(root / "sessions").list_summaries()
        assert len(sessions) == 1
        assert library.get_conversation(sessions[0]["id"])


@pytest.mark.asyncio
async def test_web_create_holds_root_between_content_and_lifecycle(tmp_path, monkeypatch):
    from gov_webui import adapter

    lock = WriterLock(tmp_path, create=True)
    library = store_for("library", tmp_path, writer_lock=lock)
    sessions = store_for("session", tmp_path, writer_lock=lock)
    monkeypatch.setattr(adapter, "MARGINALIA_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(adapter, "_get_library_store", lambda: library)
    monkeypatch.setattr(adapter, "_get_session_store", lambda project_id: sessions)
    monkeypatch.setattr(adapter, "_project_record", lambda project_id: library.default_project())
    monkeypatch.setattr(adapter, "_resolve_configured_model", lambda model: ("test", None))
    ctx = mp.get_context("spawn")
    begin, finish = ctx.Event(), ctx.Event()
    parent, child = ctx.Pipe()
    observer = ctx.Process(target=observe_between_writes, args=(tmp_path, begin, child, finish))
    observer.start()
    add = library.add_conversation

    def paused_add(*args, **kwargs):
        assert len(sessions.list_summaries()) == 1
        begin.set()
        assert parent.poll(10)
        assert parent.recv() == "blocked"
        return add(*args, **kwargs)

    monkeypatch.setattr(library, "add_conversation", paused_add)
    try:
        await adapter.create_session(adapter.CreateSessionRequest(title="Test"))
    finally:
        finish.set()
        observer.join(10)
    assert observer.exitcode == 0


def test_existing_artifact_read_does_not_recreate_empty_directories(tmp_path):
    store = store_for("artifact", tmp_path, writer_lock=WriterLock(tmp_path, create=True))
    store._content_dir.rmdir()
    store._working_dir.rmdir()
    before = tree(tmp_path)
    assert store_for("artifact", tmp_path).list_all()[0] == []
    assert tree(tmp_path) == before
    assert not store._content_dir.exists()
    assert not store._working_dir.exists()


def test_move_requires_target_lock_before_session_lock_files(tmp_path):
    lock = WriterLock(tmp_path, create=True)
    source = SessionStore(tmp_path / "source", writer_lock=lock)
    session = source.create("p")
    target = SessionStore(tmp_path / "target")
    before = tree(tmp_path)
    with pytest.raises(WriterLockRequired):
        source.move_to(session.id, target, "q", lambda: None)
    assert tree(tmp_path) == before
    assert not target.sessions_dir.exists()


@pytest.mark.asyncio
async def test_two_web_coroutines_complete_without_suspending_inside_root(tmp_path, monkeypatch):
    import asyncio
    import inspect
    from gov_webui import adapter

    lock = WriterLock(tmp_path, create=True)
    library = store_for("library", tmp_path, writer_lock=lock)
    sessions = store_for("session", tmp_path, writer_lock=lock)
    monkeypatch.setattr(adapter, "MARGINALIA_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(adapter, "_get_library_store", lambda: library)
    monkeypatch.setattr(adapter, "_get_session_store", lambda project_id: sessions)
    monkeypatch.setattr(adapter, "_project_record", lambda project_id: library.default_project())
    monkeypatch.setattr(adapter, "_resolve_configured_model", lambda model: ("test", None))
    assert not inspect.iscoroutinefunction(inspect.unwrap(adapter.create_session))
    results = await asyncio.gather(
        *(
            adapter.create_session(adapter.CreateSessionRequest(title=title))
            for title in ("First", "Second")
        )
    )
    assert len(results) == 2
    assert len(sessions.list_summaries()) == 2
    assert len(library.snapshot().conversations) == 2
    with lock.exclusive():
        assert len(sessions.list_summaries()) == 2


def test_candidate_identity_read_needs_no_creating_session_lock(tmp_path):
    from gov_webui.session_store import SessionMessage

    store = SessionStore(
        tmp_path / "sessions",
        writer_lock=generation_writer_lock(tmp_path / "sessions", create=True),
    )
    session = store.create("p")
    message = SessionMessage.create("assistant", "Text", generation_candidate_id="candidate")
    store.append_message(session.id, message)
    store._lock_path(session.id).unlink()
    before = tree(tmp_path)
    assert (
        SessionStore(store.sessions_dir).candidate_message_id(session.id, "candidate") == message.id
    )
    assert tree(tmp_path) == before


@pytest.mark.parametrize("kind", ["artifact", "session", "canon", "library"])
def test_spawned_public_writer_remains_compatible_with_shared_owner(kind, tmp_path):
    lock = WriterLock(tmp_path, create=True)
    store_for(kind, tmp_path, writer_lock=lock)
    ctx = mp.get_context("spawn")
    ready, done = ctx.Event(), ctx.Event()
    process = ctx.Process(target=child_write, args=(kind, tmp_path, ready, done))
    with lock.shared():
        process.start()
        assert ready.wait(10)
        assert done.wait(10)
    process.join(10)
    assert process.exitcode == 0
