"""Existing web records remain inspectable without a writable writer-lock inode."""

import builtins
import errno
import io
import os
from pathlib import Path

import pytest

import test_information_architecture as library_tests

# Reuse the isolated HTTP fixture without redefining an imported fixture name.
library_client = library_tests.library_client
from gov_webui.writer_lock import WriterLock, WriterLockRequired


@pytest.mark.asyncio
@pytest.mark.parametrize("cache", ["cold", "warm", "warm_absent_directory"])
async def test_existing_web_reads_without_lock_inode_or_write_access(
    library_client, tmp_path, monkeypatch, cache
):
    client, adapter, contexts = library_client
    library = adapter._get_library_store()
    projects = [library.default_project()]
    other = await adapter.create_library_project(adapter.ProjectCreateRequest(name="Other"))
    projects.append(library.get_project(other["id"]))
    records = []
    for project in projects:
        sessions = adapter._get_session_store(project.id)
        session = sessions.create(project.context_id)
        library.add_conversation(session.id, project.id)
        draft, capability = adapter._get_prompt_draft_store(project.id).create(project.id)
        adapter._get_creative_project_store(project.id).update(
            project_brief="Existing", collaborator_stance="", voice_style_guidance=""
        )
        adapter._get_canon_review_store(project.id).add(kind="character", statement="A fact")
        adapter._get_manuscript_store(project.id).create(kind="chapter", title="Existing")
        artifact, _, _ = adapter._get_artifact_store(project.id).create(
            title="Existing", content="A fact", kind="text"
        )
        snapshot = adapter._get_snapshot_store(project.id).create(name="Existing", payload={})
        records.append((project, session, draft, capability, artifact, snapshot))
    lock_path = WriterLock(Path(adapter.MARGINALIA_DATA_ROOT), create=False).path
    lock_path.unlink()
    if cache == "cold":
        library_tests._reset(adapter)
    elif cache == "warm_absent_directory":
        # Cached records may live at an external configured context path; merely
        # inspecting them must not materialize a new root's coordination directory.
        root = tmp_path / "inspection-root"
        root.mkdir()
        monkeypatch.setattr(adapter, "MARGINALIA_DATA_ROOT", str(root))
        lock_path = WriterLock(root, create=False).path
        assert not lock_path.parent.exists()
    before = {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    directories = {str(p) for p in tmp_path.rglob("*") if p.is_dir()}
    attempts = []

    def protected(path):
        return not isinstance(path, int) and Path(path).is_relative_to(tmp_path)

    def refuse(path):
        attempts.append(str(path))
        raise OSError(errno.EROFS, "read-only fixture", str(path))

    def guarded_open(original):
        def opened(path, mode="r", *args, **kwargs):
            if protected(path) and any(flag in mode for flag in "wax+"):
                refuse(path)
            return original(path, mode, *args, **kwargs)

        return opened

    native_open, native_mkdir = os.open, os.mkdir

    def fd_open(path, flags, *args, **kwargs):
        if protected(path) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
            refuse(path)
        return native_open(path, flags, *args, **kwargs)

    def mkdir(path, *args, **kwargs):
        if protected(path):
            if Path(path).is_dir():
                raise FileExistsError(errno.EEXIST, "existing read-only directory", str(path))
            refuse(path)
        return native_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open(builtins.open))
    monkeypatch.setattr(io, "open", guarded_open(io.open))
    monkeypatch.setattr(os, "open", fd_open)
    monkeypatch.setattr(os, "mkdir", mkdir)
    for name in ("chmod", "unlink", "replace", "rename", "rmdir"):
        original = getattr(os, name)

        def guarded(path, *args, _original=original, **kwargs):
            if protected(path):
                refuse(path)
            return _original(path, *args, **kwargs)

        monkeypatch.setattr(os, name, guarded)

    assert (await client.get("/v1/workspaces")).status_code == 200
    for project, session, draft, capability, artifact, snapshot in records:
        params = {"project_id": project.id}
        urls = [
            "/v1/projects",
            "/v1/project",
            "/sessions/",
            f"/sessions/{session.id}",
            "/v1/manuscript",
            "/v1/story/captures",
            "/v1/project/snapshots",
            "/v1/conversations/tree",
            f"/v1/project/snapshots/{snapshot.id}",
            "/v1/artifacts",
            f"/v1/artifacts/{artifact.id}/canon-comparison",
            "/v1/story/canon-context",
        ]
        for url in urls:
            response = await client.get(url, params=params)
            assert response.status_code == 200, (url, response.text)
        response = await client.get(
            f"/v1/prompt-drafts/{draft.id}",
            params=params,
            headers={"X-Marginalia-Draft-Capability": capability},
        )
        assert response.status_code == 200, response.text
        assert response.json()["id"] == draft.id
    assert not attempts
    assert not lock_path.exists()
    assert {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    assert {str(p) for p in tmp_path.rglob("*") if p.is_dir()} == directories


@pytest.mark.asyncio
async def test_legacy_missing_project_lock_is_deliberate_and_non_mutating(library_client):
    client, adapter, _ = library_client
    project = adapter._get_library_store().default_project()
    context = adapter._get_context_manager().get_or_create(project.context_id, mode="fiction")
    lock_path = context.root / "marginalia" / ".project-state.lock"
    lock_path.unlink(missing_ok=True)
    before = {str(p): p.read_bytes() for p in context.root.rglob("*") if p.is_file()}
    directories = {str(p) for p in context.root.rglob("*") if p.is_dir()}

    response = await client.get("/v1/story/canon-context", params={"project_id": project.id})

    assert response.status_code == 503, response.text
    assert not lock_path.exists()
    assert {str(p): p.read_bytes() for p in context.root.rglob("*") if p.is_file()} == before
    assert {str(p) for p in context.root.rglob("*") if p.is_dir()} == directories


@pytest.mark.asyncio
async def test_export_missing_lock_fails_closed_without_creating_it(library_client):
    client, adapter, _ = library_client
    lock_path = WriterLock(Path(adapter.MARGINALIA_DATA_ROOT), create=False).path
    lock_path.unlink()

    with pytest.raises(WriterLockRequired):
        await client.get("/v1/project/export")

    assert not lock_path.exists()


def exclusive_owner(root, ready, release):
    with WriterLock(root, create=True).exclusive():
        ready.set()
        assert release.wait(15)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["manager", "context", "bootstrap", "enrollment"])
async def test_conditional_factory_writes_wait_for_root_owner(
    library_client, tmp_path, monkeypatch, operation
):
    import multiprocessing as mp
    from gov_webui.writer_lock import WriterLockTimeout

    _, adapter, _ = library_client
    library = adapter._get_library_store()
    project = library.default_project()
    adapter._get_store_context(project.context_id)
    session = adapter._get_session_store(project.id).create(project.context_id)
    root = Path(adapter.MARGINALIA_DATA_ROOT)
    monkeypatch.setattr(
        adapter, "_get_writer_lock", lambda: WriterLock(root, create=True, timeout_seconds=0.05)
    )
    if operation == "manager":
        adapter._context_manager = None
        monkeypatch.setattr(adapter, "GOVERNOR_CONTEXTS_DIR", str(tmp_path / "new-context-base"))
        invoke = lambda: adapter._initialize_context_manager(Path(adapter.GOVERNOR_CONTEXTS_DIR))
    elif operation == "context":
        invoke = lambda: adapter._get_store_context("new-context")
    elif operation == "bootstrap":
        invoke = lambda: adapter._get_manuscript_store(project.id)
    else:
        invoke = lambda: adapter._enroll_missing_legacy_sessions(library, [session.id])
    ctx = mp.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    process = ctx.Process(target=exclusive_owner, args=(root, ready, release))
    process.start()
    try:
        assert ready.wait(10)
        before = {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
        directories = {str(p) for p in tmp_path.rglob("*") if p.is_dir()}
        with pytest.raises(WriterLockTimeout):
            invoke()
        assert {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
        assert {str(p) for p in tmp_path.rglob("*") if p.is_dir()} == directories
    finally:
        release.set()
        process.join(10)
    assert process.exitcode == 0
    invoke()
    assert {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} != before or {
        str(p) for p in tmp_path.rglob("*") if p.is_dir()
    } != directories


@pytest.mark.asyncio
async def test_existing_library_read_does_not_bootstrap_absent_context_base(library_client):
    client, adapter, contexts = library_client
    library = adapter._get_library_store()
    assert library.list_projects()
    contexts.rmdir()
    lock_path = WriterLock(Path(adapter.MARGINALIA_DATA_ROOT), create=False).path
    lock_path.unlink()
    library_tests._reset(adapter)
    response = await client.get("/v1/workspaces")
    assert response.status_code == 200
    assert not lock_path.exists()
    assert not contexts.exists()
