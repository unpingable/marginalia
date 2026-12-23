# SPDX-License-Identifier: Apache-2.0
"""Acceptance coverage for Marginalia's long-running writing library."""

from __future__ import annotations

from writer_fixtures import generation_writer_lock

from gov_webui.writer_lock import WriterLock

import io
import json
import threading
import zipfile
from pathlib import Path

import httpx
import pytest

from gov_webui.context_store import GovernorContextManager
from gov_webui.session_store import SessionMessage, SessionStore


def _reset(adapter) -> None:
    adapter._context_manager = None
    adapter._session_store = None
    adapter._creative_project_store = None
    adapter._artifact_store = None
    adapter._library_store = None
    adapter._session_stores.clear()
    adapter._governed_chat_adapters.clear()
    adapter._creative_project_stores.clear()
    adapter._artifact_stores.clear()
    adapter._canon_review_stores.clear()
    adapter._manuscript_stores.clear()
    adapter._snapshot_stores.clear()
    adapter._context_summary_stores.clear()
    adapter._context_maintenance_adapters.clear()
    adapter._context_maintenance_tasks.clear()
    adapter._pending_captures.clear()


@pytest.fixture
async def library_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import gov_webui.adapter as adapter
    from gov_webui.worker_liveness import WorkerObservation

    monkeypatch.setattr(
        adapter,
        "_generation_worker_observation",
        lambda: WorkerObservation(True, "progress", "fixture-worker", 2),
    )
    _reset(adapter)
    contexts = tmp_path / "data/.marginalia/contexts"
    monkeypatch.setattr(adapter, "MARGINALIA_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(adapter, "MARGINALIA_CONTEXTS_DIR", str(contexts))
    monkeypatch.setattr(adapter, "GOVERNOR_CONTEXTS_DIR", str(contexts))
    monkeypatch.setattr(adapter, "GOVERNOR_CONTEXT_ID", "novel-writing")
    monkeypatch.setattr(adapter, "GOVERNOR_MODE", "fiction")
    monkeypatch.setattr(adapter, "GOVERNOR_AUTH_TOKEN", "")
    adapter._context_manager = GovernorContextManager(
        base_dir=contexts, writer_lock=generation_writer_lock(contexts)
    )

    transport = httpx.ASGITransport(app=adapter.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, adapter, contexts
    _reset(adapter)


@pytest.mark.asyncio
async def test_legacy_conversations_migrate_without_content_changes(
    library_client,
) -> None:
    client, adapter, contexts = library_client
    context = adapter._context_manager.get_or_create("novel-writing", mode="fiction")
    legacy_store = SessionStore(
        contexts / "novel-writing" / "sessions",
        writer_lock=generation_writer_lock(contexts / "novel-writing" / "sessions", create=True),
    )
    legacy = legacy_store.create("novel-writing", title="Existing ending discussion")
    message = SessionMessage.create("user", "The old work remains exactly here.")
    legacy_store.append_message(legacy.id, message)
    adapter._session_store = legacy_store

    projects = (await client.get("/v1/projects")).json()
    assert projects["default_project_id"] == "default"
    assert projects["projects"][0]["conversation_count"] == 1

    restored = (await client.get(f"/sessions/{legacy.id}")).json()
    assert restored["project_id"] == "default"
    assert restored["messages"] == [message.to_dict()]
    assert legacy_store.get(legacy.id).messages == [message]


@pytest.mark.asyncio
async def test_conversation_lifecycle_search_and_delete(library_client) -> None:
    client, _, _ = library_client
    created = (
        await client.post(
            "/sessions/",
            json={"title": "Elena ending discussion", "project_id": "default"},
        )
    ).json()
    await client.post(
        f"/sessions/{created['id']}/messages",
        json={"role": "user", "content": "A very specific lantern motif"},
    )

    renamed = (
        await client.patch(
            f"/sessions/{created['id']}",
            json={"title": "Elena ending", "pinned": True},
        )
    ).json()
    assert renamed["title"] == "Elena ending"
    assert renamed["pinned"] is True
    searched = (
        await client.get(
            "/sessions/",
            params={"project_id": "default", "q": "lantern", "view": "active"},
        )
    ).json()
    assert [item["id"] for item in searched["sessions"]] == [created["id"]]

    archived = (await client.patch(f"/sessions/{created['id']}", json={"archived": True})).json()
    assert archived["archived"] is True
    assert not (
        await client.get("/sessions/", params={"project_id": "default", "view": "active"})
    ).json()["sessions"]
    assert (
        await client.get("/sessions/", params={"project_id": "default", "view": "archived"})
    ).json()["sessions"][0]["id"] == created["id"]

    assert (await client.delete(f"/sessions/{created['id']}")).status_code == 200
    assert (await client.get(f"/sessions/{created['id']}")).status_code == 404


@pytest.mark.asyncio
async def test_delete_restores_content_when_lifecycle_commit_fails(
    library_client, monkeypatch
) -> None:
    client, adapter, _ = library_client
    created = (
        await client.post(
            "/sessions/",
            json={"title": "Deletion must be atomic", "project_id": "default"},
        )
    ).json()
    library = adapter._get_library_store()

    def fail_remove(session_id):
        raise OSError("injected lifecycle failure")

    monkeypatch.setattr(library, "remove_conversation", fail_remove)
    with pytest.raises(OSError, match="lifecycle failure"):
        await client.delete(f"/sessions/{created['id']}")

    assert (await client.get(f"/sessions/{created['id']}")).status_code == 200
    assert created["id"] in library.snapshot().conversations


@pytest.mark.asyncio
async def test_startup_reconciles_interrupted_session_delete(library_client) -> None:
    client, adapter, _ = library_client
    created = (
        await client.post(
            "/sessions/",
            json={"title": "Recover after restart", "project_id": "default"},
        )
    ).json()
    store = adapter._get_session_store("default")
    tombstone = store._tombstone_path(created["id"])
    tombstone.parent.mkdir(parents=True)
    store._session_path(created["id"]).replace(tombstone)

    adapter._reconcile_session_deletions()

    assert store.get(created["id"]) is not None, (
        tombstone.exists(),
        adapter._get_library_store().snapshot().conversations,
    )
    assert (await client.get(f"/sessions/{created['id']}")).status_code == 200
    assert not tombstone.exists()


@pytest.mark.asyncio
async def test_fork_project_move_artifact_provenance_and_canon_isolation(
    library_client,
) -> None:
    client, _, _ = library_client
    original = (
        await client.post(
            "/sessions/",
            json={"title": "Elena ending discussion", "project_id": "default"},
        )
    ).json()
    first = (
        await client.post(
            f"/sessions/{original['id']}/messages",
            json={"role": "user", "content": "Try the quiet ending."},
        )
    ).json()
    second = (
        await client.post(
            f"/sessions/{original['id']}/messages",
            json={
                "role": "assistant",
                "content": "Elena puts out the lantern.",
                "outcome": "authored",
            },
        )
    ).json()
    await client.post(
        f"/sessions/{original['id']}/messages",
        json={"role": "user", "content": "Now another thought."},
    )

    forked_response = await client.post(
        f"/sessions/{original['id']}/fork",
        json={
            "title": "Elena ending - darker version",
            "message_id": second["id"],
        },
    )
    assert forked_response.status_code == 201
    forked = forked_response.json()
    assert forked["parent_session_id"] == original["id"]
    assert forked["forked_at_message_id"] == second["id"]
    assert [item["id"] for item in forked["messages"]] == [first["id"], second["id"]]
    assert (await client.get(f"/sessions/{original['id']}")).json()["message_count"] == 3

    new_project = (await client.post("/v1/projects", json={"name": "Second novel"})).json()
    moved = (
        await client.patch(f"/sessions/{forked['id']}", json={"project_id": new_project["id"]})
    ).json()
    assert moved["project_id"] == new_project["id"]
    assert (
        await client.get("/sessions/", params={"project_id": new_project["id"], "view": "active"})
    ).json()["sessions"][0]["id"] == forked["id"]

    artifact_response = await client.post(
        "/v1/artifacts",
        json={
            "title": "Quiet ending",
            "content": "Elena puts out the lantern.",
            "kind": "markdown",
            "artifact_type": "draft",
            "project_id": "default",
            "source": "promote",
            "message_id": second["id"],
            "conversation_id": original["id"],
            "source_message_ids": [second["id"]],
        },
    )
    assert artifact_response.status_code == 201
    artifact = artifact_response.json()["artifact"]
    assert artifact["artifact_type"] == "draft"
    assert artifact["project_id"] == "default"
    assert artifact["provenance"]["conversation_id"] == original["id"]
    assert artifact["provenance"]["message_ids"] == [second["id"]]
    assert artifact["provenance"]["captured_at"]

    await client.post(
        "/v1/story/world-rules",
        json={"rule": "Lanterns cannot burn in rain.", "project_id": "default"},
    )
    default_rules = (
        await client.get("/v1/story/world-rules", params={"project_id": "default"})
    ).json()["rules"]
    second_rules = (
        await client.get(
            "/v1/story/world-rules",
            params={"project_id": new_project["id"]},
        )
    ).json()["rules"]
    assert [item["rule"] for item in default_rules] == ["Lanterns cannot burn in rain."]
    assert second_rules == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["project", "workspace"])
async def test_created_project_has_readable_canon_context(library_client, kind):
    client, adapter, _ = library_client
    if kind == "project":
        response = await client.post("/v1/projects", json={"name": "Second"})
        assert response.status_code == 201
        project_id = response.json()["id"]
    else:
        response = await client.post("/v1/workspaces", json={"name": "Second workspace"})
        assert response.status_code == 201
        project_id = response.json()["default_project"]["id"]
    project = adapter._get_library_store().get_project(project_id)
    context = adapter._get_context_manager().get(project.context_id)
    assert (context.root / "marginalia" / ".project-state.lock").is_file()
    view = await client.get("/v1/story/canon-context", params={"project_id": project_id})
    assert view.status_code == 200, view.text
    assert view.json()["document"]["version"] == 0


@pytest.mark.asyncio
async def test_startup_initializes_legacy_project_locks(library_client, monkeypatch):
    client, adapter, _ = library_client
    project = adapter._get_library_store().default_project()
    context = adapter._get_context_manager().get_or_create(project.context_id, mode="fiction")
    lock_path = context.root / "marginalia" / ".project-state.lock"
    lock_path.unlink(missing_ok=True)
    reconciliations = []

    def reconcile(name):
        assert lock_path.is_file()
        reconciliations.append(name)

    async def no_maintenance():
        return None

    monkeypatch.setattr(adapter, "_reconcile_canon_promotions", lambda: reconcile("canon"))
    monkeypatch.setattr(adapter, "_reconcile_session_deletions", lambda: reconcile("sessions"))
    monkeypatch.setattr(adapter, "_drain_interrupted_maintenance", no_maintenance)

    async with adapter._lifespan(adapter.app):
        pass

    assert reconciliations == ["canon", "sessions"]
    view = await client.get("/v1/story/canon-context", params={"project_id": project.id})
    assert view.status_code == 200, view.text


@pytest.mark.asyncio
async def test_lightweight_workspaces_and_artifact_canon_control_plane(
    library_client,
) -> None:
    client, _, _ = library_client
    original = (await client.get("/v1/workspaces")).json()
    assert original["default_workspace_id"] == "default"
    assert original["workspaces"][0]["name"] == "My writing"

    rowan = (await client.post("/v1/workspaces", json={"name": "Rowan"})).json()
    assert rowan["name"] == "Rowan"
    assert rowan["default_project"]["workspace_id"] == rowan["id"]
    assert (await client.get("/v1/projects", params={"workspace_id": "default"})).json()[
        "projects"
    ][0]["id"] == "default"
    rowan_projects = (
        await client.get("/v1/projects", params={"workspace_id": rowan["id"]})
    ).json()["projects"]
    assert {item["workspace_id"] for item in rowan_projects} == {rowan["id"]}

    artifact = (
        await client.post(
            "/v1/artifacts",
            json={
                "title": "Lantern consequence",
                "content": "Elena lets the forbidden lantern burn all night.",
                "kind": "markdown",
                "artifact_type": "scene",
                "project_id": "default",
            },
        )
    ).json()["artifact"]
    await client.post(
        "/v1/story/forbidden",
        json={
            "description": "The lantern must never burn overnight.",
            "patterns": ["burn all night"],
            "project_id": "default",
        },
    )

    comparison = (
        await client.get(
            f"/v1/artifacts/{artifact['id']}/canon-comparison",
            params={"project_id": "default"},
        )
    ).json()
    assert comparison["canonical_content_changed"] is False
    assert comparison["continuity"]["passed"] is False
    assert comparison["continuity"]["violations"][0]["anchor_type"] == "prohibition"

    rules_before = (
        await client.get("/v1/story/world-rules", params={"project_id": "default"})
    ).json()["rules"]
    proposal_response = await client.post(
        f"/v1/artifacts/{artifact['id']}/canon-proposal",
        json={
            "project_id": "default",
            "kind": "world_rule",
            "statement": "Lantern smoke reveals hidden doors.",
        },
    )
    assert proposal_response.status_code == 201
    proposal = proposal_response.json()
    assert proposal["canonical"] is False
    assert proposal["candidate"]["draft"]["artifact_id"] == artifact["id"]
    assert proposal["candidate"]["draft"]["artifact_version"] == 1
    assert (await client.get("/v1/story/world-rules", params={"project_id": "default"})).json()[
        "rules"
    ] == rules_before

    accepted = await client.post(
        f"/v1/story/capture/{proposal['candidate']['id']}/accept",
        json={
            "capture_type": "world_rule",
            "description": proposal["candidate"]["statement"],
            "project_id": "default",
        },
    )
    assert accepted.status_code == 200
    rules_after = (
        await client.get("/v1/story/world-rules", params={"project_id": "default"})
    ).json()["rules"]
    assert len(rules_after) == len(rules_before) + 1


@pytest.mark.asyncio
async def test_workspace_backup_api_and_operational_provenance(
    library_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, adapter, contexts = library_client
    data_root = contexts.parent
    backup_root = data_root / "backups"
    monkeypatch.setattr(adapter, "MARGINALIA_DATA_ROOT", str(data_root))
    monkeypatch.setattr(adapter, "MARGINALIA_BACKUP_ROOT", str(backup_root))

    policy = await client.patch(
        "/v1/workspaces/default",
        json={
            "backup_enabled": True,
            "backup_schedule": "daily",
            "backup_hour_utc": 6,
            "backup_retention_count": 7,
            "backup_subdirectory": "sample-novel",
        },
    )
    assert policy.status_code == 200
    assert policy.json()["backup_subdirectory"] == "sample-novel"

    created_response = await client.post("/v1/workspaces/default/backups")
    assert created_response.status_code == 201
    created = created_response.json()
    assert created["verified"] is True
    assert created["integrity_verified"] is True
    assert created["unsupported_writers"] == []
    listing = (await client.get("/v1/workspaces/default/backups")).json()
    assert listing["destination"]["writable"] is True
    assert listing["backups"][0]["filename"] == created["filename"]

    verify = await client.post(f"/v1/workspaces/default/backups/{created['filename']}/verify")
    rehearse = await client.post(
        f"/v1/workspaces/default/backups/{created['filename']}/restore-test"
    )
    assert verify.json()["outer_checksum_verified"] is True
    assert rehearse.json()["restore_tested"] is True
    for result in (verify.json(), rehearse.json()):
        assert result["verified"] is True
        assert result["integrity_verified"] is True
        assert result["unsupported_writers"] == []

    system = (await client.get("/v1/system")).json()
    assert system["service"] == "marginalia"
    assert system["maintenance"] == {"active": False, "message": None}
    assert system["schemas"]["library"] == 2
    assert system["migration"]["ready"] is True
    assert system["deployment"]["version"]


@pytest.mark.asyncio
async def test_manuscript_and_canon_review_foundations_survive_restart(
    library_client,
) -> None:
    client, adapter, _ = library_client
    artifact = (
        await client.post(
            "/v1/artifacts",
            json={
                "title": "Opening scene",
                "content": "Elena reaches the station.",
                "artifact_type": "scene",
                "project_id": "default",
                "status": "drafting",
                "tags": ["Elena", "Opening"],
            },
        )
    ).json()["artifact"]
    assert artifact["status"] == "drafting"
    assert artifact["tags"] == ["Elena", "Opening"]
    chapter = (
        await client.post(
            "/v1/manuscript",
            json={
                "kind": "chapter",
                "title": "Arrival",
                "project_id": "default",
            },
        )
    ).json()
    scene = (
        await client.post(
            "/v1/manuscript",
            json={
                "kind": "scene",
                "title": "At the station",
                "parent_id": chapter["id"],
                "artifact_id": artifact["id"],
                "status": "drafting",
                "project_id": "default",
            },
        )
    ).json()

    scan = await client.post(
        "/v1/story/capture/scan",
        json={
            "text": "Rule: Trains never run after midnight.",
            "conversation_id": "conversation-source",
            "message_id": "message-source",
            "project_id": "default",
        },
    )
    assert scan.status_code == 200
    captures = scan.json()["captures"]
    assert captures

    adapter._manuscript_stores.clear()
    adapter._canon_review_stores.clear()
    manuscript = (await client.get("/v1/manuscript", params={"project_id": "default"})).json()
    pending = (
        await client.get(
            "/v1/story/captures",
            params={"project_id": "default", "status": "pending"},
        )
    ).json()
    assert {item["id"] for item in manuscript["nodes"]} == {
        chapter["id"],
        scene["id"],
    }
    assert {item["id"] for item in pending["captures"]} == {item["id"] for item in captures}
    assert all(item["conversation_id"] == "conversation-source" for item in pending["captures"])

    lifecycle = (
        await client.patch(
            f"/v1/artifacts/{artifact['id']}",
            params={"project_id": "default"},
            json={"status": "revised", "tags": ["Opening"], "trashed": True},
        )
    ).json()["artifact"]
    assert lifecycle["current_version"] == 1
    assert lifecycle["status"] == "revised"
    assert lifecycle["tags"] == ["Opening"]
    assert lifecycle["trashed_at"]

    compiled = (
        await client.get(
            "/v1/manuscript/compile",
            params={"project_id": "default", "format": "markdown"},
        )
    ).json()
    assert compiled["markdown"] == (
        "## Arrival\n\n### At the station\n\nElena reaches the station.\n"
    )
    assert compiled["word_count"] == 4
    assert compiled["missing_artifact_ids"] == []

    docx_response = await client.get(
        "/v1/manuscript/compile",
        params={"project_id": "default", "format": "docx"},
    )
    assert docx_response.status_code == 200
    assert docx_response.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument"
    )
    with zipfile.ZipFile(io.BytesIO(docx_response.content)) as archive:
        document = archive.read("word/document.xml").decode()
    assert "At the station" in document
    assert "Elena reaches the station." in document


@pytest.mark.asyncio
async def test_project_bundle_and_named_snapshot_are_complete(library_client) -> None:
    client, adapter, _ = library_client
    conversation = (
        await client.post(
            "/sessions/",
            json={"title": "Bundle conversation", "project_id": "default"},
        )
    ).json()
    await client.post(
        f"/sessions/{conversation['id']}/messages",
        json={"role": "user", "content": "Keep the lighthouse visible."},
    )
    artifact = (
        await client.post(
            "/v1/artifacts",
            json={
                "title": "Lighthouse scene",
                "content": "The lighthouse remained visible.",
                "artifact_type": "scene",
                "project_id": "default",
                "tags": ["lighthouse"],
            },
        )
    ).json()["artifact"]
    await client.post(
        "/v1/manuscript",
        json={
            "kind": "scene",
            "title": "The light",
            "artifact_id": artifact["id"],
            "project_id": "default",
        },
    )

    exported = (await client.get("/v1/project/export")).json()
    assert exported["schema"] == "marginalia.creative-project-export/v2"
    assert exported["conversations"][0]["lifecycle"]["project_id"] == "default"
    assert exported["artifacts"][0]["tags"] == ["lighthouse"]
    assert len(exported["manuscript"]["nodes"]) == 1

    bundle = await client.get("/v1/project/export.zip")
    assert bundle.status_code == 200
    with zipfile.ZipFile(io.BytesIO(bundle.content)) as archive:
        names = set(archive.namelist())
        assert {"manuscript.md", "canon.md", "marginalia-project.json"} <= names
        assert "The lighthouse remained visible." in archive.read("manuscript.md").decode()

    created = await client.post(
        "/v1/project/snapshots",
        json={"name": "Before the ending", "project_id": "default"},
    )
    assert created.status_code == 201
    snapshot = created.json()
    assert snapshot["counts"] == {
        "conversations": 1,
        "artifacts": 1,
        "manuscript_nodes": 1,
    }
    adapter._snapshot_stores.clear()
    adapter._context_summary_stores.clear()
    adapter._context_maintenance_adapters.clear()
    adapter._context_maintenance_tasks.clear()
    listed = (await client.get("/v1/project/snapshots")).json()["snapshots"]
    assert [item["id"] for item in listed] == [snapshot["id"]]
    restored = (await client.get(f"/v1/project/snapshots/{snapshot['id']}")).json()
    assert restored["payload"]["conversations"][0]["title"] == "Bundle conversation"


async def _seed_complete_export(client, adapter):
    from gov_webui.prompt_draft_store import PromptDraftStore

    conversation = (
        await client.post(
            "/sessions/",
            json={"title": "Complete export", "project_id": "default"},
        )
    ).json()
    artifact = (
        await client.post(
            "/v1/artifacts",
            json={
                "title": "Complete scene",
                "content": "Committed scene",
                "artifact_type": "scene",
                "project_id": "default",
            },
        )
    ).json()["artifact"]
    await client.post(
        "/v1/manuscript",
        json={
            "kind": "scene",
            "title": "Complete scene",
            "artifact_id": artifact["id"],
            "project_id": "default",
        },
    )
    await client.put(
        f"/v1/artifacts/{artifact['id']}/working-copy",
        params={"project_id": "default"},
        json={
            "content": "uncommitted scene",
            "base_version": 1,
            "expected_working_copy_revision": 0,
        },
    )
    pre = (await client.post("/v1/prompt-drafts", json={"project_id": "default"})).json()
    await client.put(
        f"/v1/prompt-drafts/{pre['id']}",
        headers={"X-Marginalia-Draft-Capability": pre["capability"]},
        json={"content": "pre-conversation prompt", "expected_revision": 0},
    )
    submitted = (await client.post("/v1/prompt-drafts", json={"project_id": "default"})).json()
    await client.put(
        f"/v1/prompt-drafts/{submitted['id']}",
        headers={"X-Marginalia-Draft-Capability": submitted["capability"]},
        json={"content": "submitted prompt", "expected_revision": 0},
    )
    await client.post(
        f"/v1/prompt-drafts/{submitted['id']}/submit",
        headers={"X-Marginalia-Draft-Capability": submitted["capability"]},
        json={
            "expected_revision": 1,
            "session_id": conversation["id"],
            "client_request_id": "complete-export-draft",
            "content_hash": PromptDraftStore.content_hash("submitted prompt"),
        },
    )
    return artifact


@pytest.mark.asyncio
async def test_export_v2_round_trip_and_v1_compatibility(library_client) -> None:
    client, adapter, _ = library_client
    artifact = await _seed_complete_export(client, adapter)

    exported = (await client.get("/v1/project/export")).json()

    assert exported["schema"] == "marginalia.creative-project-export/v2"
    working_updated_at = (
        adapter._get_artifact_store("default").get(artifact["id"])[0].working_copy_updated_at
    )
    assert exported["artifacts"][0]["working_copy"] == {
        "content": "uncommitted scene",
        "base_version": 1,
        "revision": 1,
        "updated_at": working_updated_at,
    }
    assert exported["artifacts"][0]["revisions"][0]["content"] == "Committed scene"
    assert {item["content"]: item["state"] for item in exported["prompt_drafts"]} == {
        "pre-conversation prompt": "editing",
        "submitted prompt": "submitted",
    }

    def assert_no_capabilities(value):
        if isinstance(value, dict):
            assert "capability" not in value
            assert "capability_hash" not in value
            for child in value.values():
                assert_no_capabilities(child)
        elif isinstance(value, list):
            for child in value:
                assert_no_capabilities(child)

    assert_no_capabilities(exported)
    v1 = (await client.get("/v1/project/export", params={"schema": 1})).json()
    assert v1["schema"] == "marginalia.creative-project-export/v1"
    assert "working_copy" not in v1["artifacts"][0]
    assert "prompt_drafts" not in v1

    with zipfile.ZipFile(
        io.BytesIO((await client.get("/v1/project/export.zip")).content)
    ) as archive:
        manuscript = archive.read("manuscript.md").decode()
        assert "uncommitted scene" in manuscript
        assert "Working copy differs from committed revision" in manuscript
        bundled = json.loads(archive.read("marginalia-project.json"))
        assert bundled["artifacts"][0]["revisions"][0]["content"] == "Committed scene"

    created = await client.post(
        "/v1/project/snapshots",
        json={"name": "Complete v2", "project_id": "default"},
    )
    assert created.status_code == 201
    restored = (await client.get(f"/v1/project/snapshots/{created.json()['id']}")).json()["payload"]
    assert restored["schema"] == "marginalia.creative-project-export/v2"
    assert restored["artifacts"] == exported["artifacts"]
    assert restored["prompt_drafts"] == exported["prompt_drafts"]


def test_export_capture_excludes_writer_until_detached(library_client, monkeypatch):
    client, adapter, _ = library_client
    store = adapter._get_artifact_store("default")
    artifact, _, _ = store.create(title="Capture scene", content="committed")
    store.save_working_copy(
        artifact.id,
        content="before capture",
        base_version=1,
        expected_working_copy_revision=0,
    )
    original = adapter._build_project_export_unlocked
    captured = threading.Event()
    release = threading.Event()
    writer_done = threading.Event()
    result = {}
    errors = []

    def paused_builder(project_id, schema_version):
        payload = original(project_id, schema_version)
        captured.set()
        assert release.wait(2)
        return payload

    def capture():
        try:
            result["payload"] = adapter._build_project_export.__wrapped__("default", 2)
        except Exception as error:
            errors.append(error)

    def write():
        try:
            store.save_working_copy(
                artifact.id,
                content="after capture",
                base_version=1,
                expected_working_copy_revision=1,
            )
        except Exception as error:
            errors.append(error)
        finally:
            writer_done.set()

    monkeypatch.setattr(adapter, "_build_project_export_unlocked", paused_builder)
    capture_thread = threading.Thread(target=capture)
    writer_thread = threading.Thread(target=write)
    capture_thread.start()
    assert captured.wait(2)
    writer_thread.start()
    assert not writer_done.wait(0.1)
    release.set()
    capture_thread.join(timeout=3)
    writer_thread.join(timeout=3)
    assert not errors, errors
    assert not capture_thread.is_alive()
    assert not writer_thread.is_alive()

    payload = result["payload"]
    assert payload["artifacts"][0]["working_copy"]["content"] == "before capture"
    rendered = adapter._project_export_zip(payload)
    with zipfile.ZipFile(io.BytesIO(rendered)) as archive:
        artifact_text = "\n".join(
            archive.read(name).decode()
            for name in archive.namelist()
            if name.startswith("artifacts/")
        )
        assert "before capture" in artifact_text
        assert "after capture" not in artifact_text


@pytest.mark.asyncio
async def test_snapshot_publishes_after_capture_unlocks(library_client, monkeypatch):
    client, adapter, _ = library_client
    store = adapter._get_artifact_store("default")
    artifact, _, _ = store.create(title="Checkpoint scene", content="committed")
    snapshot_store = adapter._get_snapshot_store("default")
    original_create = snapshot_store.create

    def publish(**kwargs):
        writer_done = threading.Event()

        def write():
            store.save_working_copy(
                artifact.id,
                content="after capture",
                base_version=1,
                expected_working_copy_revision=0,
            )
            writer_done.set()

        thread = threading.Thread(target=write)
        thread.start()
        thread.join(timeout=2)
        assert not thread.is_alive()
        assert writer_done.is_set()
        return original_create(**kwargs)

    monkeypatch.setattr(snapshot_store, "create", publish)
    response = await client.post(
        "/v1/project/snapshots",
        json={"name": "Released checkpoint", "project_id": "default"},
    )

    assert response.status_code == 201, response.text
    restored = (await client.get(f"/v1/project/snapshots/{response.json()['id']}")).json()[
        "payload"
    ]
    assert restored["schema"] == "marginalia.creative-project-export/v2"
    assert restored["artifacts"][0]["working_copy"] is None


@pytest.mark.asyncio
async def test_artifact_autosave_search_compare_restore_and_trash(library_client) -> None:
    client, _, _ = library_client
    artifact = (
        await client.post(
            "/v1/artifacts",
            json={
                "title": "Storm scene",
                "content": "The rain began.",
                "artifact_type": "scene",
                "project_id": "default",
                "tags": ["weather"],
            },
        )
    ).json()["artifact"]
    autosaved = await client.put(
        f"/v1/artifacts/{artifact['id']}/working-copy",
        params={"project_id": "default"},
        json={
            "content": "The impossible rain began.",
            "base_version": 1,
            "expected_working_copy_revision": 0,
        },
    )
    assert autosaved.status_code == 200
    detail = (
        await client.get(f"/v1/artifacts/{artifact['id']}", params={"project_id": "default"})
    ).json()
    assert detail["content"] == "The rain began."
    assert detail["working_copy"] == "The impossible rain began."
    assert detail["artifact"]["current_version"] == 1

    updated = (
        await client.put(
            f"/v1/artifacts/{artifact['id']}",
            params={"project_id": "default"},
            json={
                "content": "The impossible rain began.",
                "expected_current_version": 1,
                "expected_working_copy_revision": 1,
                "source": "edit",
            },
        )
    ).json()
    assert updated["artifact"]["current_version"] == 2
    assert (
        await client.get(f"/v1/artifacts/{artifact['id']}", params={"project_id": "default"})
    ).json()["working_copy"] is None

    compared = (
        await client.get(
            f"/v1/artifacts/{artifact['id']}/compare",
            params={"project_id": "default", "from_version": 1, "to_version": 2},
        )
    ).json()
    assert "-The rain began." in compared["diff"]
    assert "+The impossible rain began." in compared["diff"]

    restored = (
        await client.post(
            f"/v1/artifacts/{artifact['id']}/version/1/restore",
            params={"project_id": "default"},
            json={"expected_current_version": 2, "expected_working_copy_revision": 2},
        )
    ).json()
    assert restored["artifact"]["current_version"] == 3
    assert restored["content"] == "The rain began."
    assert restored["artifact"]["versions"][-1]["source"] == "restore"

    searched = (
        await client.get(
            "/v1/artifacts",
            params={"project_id": "default", "view": "active", "q": "rain"},
        )
    ).json()
    assert [item["id"] for item in searched["artifacts"]] == [artifact["id"]]
    await client.patch(
        f"/v1/artifacts/{artifact['id']}",
        params={"project_id": "default"},
        json={"trashed": True},
    )
    assert not (
        await client.get("/v1/artifacts", params={"project_id": "default", "view": "active"})
    ).json()["artifacts"]
    assert (
        await client.get("/v1/artifacts", params={"project_id": "default", "view": "trash"})
    ).json()["artifacts"][0]["id"] == artifact["id"]


@pytest.mark.asyncio
async def test_unified_search_backlinks_and_editable_canon_review(library_client) -> None:
    client, _, _ = library_client
    conversation = (
        await client.post(
            "/sessions/",
            json={"title": "Elena at the harbor", "project_id": "default"},
        )
    ).json()
    source_message = (
        await client.post(
            f"/sessions/{conversation['id']}/messages",
            json={
                "role": "assistant",
                "content": "Elena watches the lighthouse beam.",
                "outcome": "authored",
            },
        )
    ).json()
    artifact = (
        await client.post(
            "/v1/artifacts",
            json={
                "title": "Harbor note",
                "content": "Elena cannot see the hidden reef.",
                "artifact_type": "note",
                "project_id": "default",
            },
        )
    ).json()["artifact"]
    await client.post(
        "/v1/story/characters",
        json={"name": "Elena", "description": "A keeper", "project_id": "default"},
    )
    await client.post(
        "/v1/story/world-rules",
        json={"rule": "The hidden reef moves at dawn.", "project_id": "default"},
    )

    search = (
        await client.get("/v1/search", params={"project_id": "default", "q": "lighthouse"})
    ).json()
    assert search["total"] >= 1
    message_result = next(item for item in search["results"] if item["kind"] == "message")
    assert message_result["conversation_id"] == conversation["id"]
    assert message_result["message_id"] == source_message["id"]

    entities = (await client.get("/v1/entities", params={"project_id": "default"})).json()[
        "entities"
    ]
    elena = next(item for item in entities if item["name"] == "Elena")
    assert elena["reference_count"] >= 2
    assert {item["kind"] for item in elena["references"]} >= {"message", "artifact"}
    assert any(item["artifact_id"] == artifact["id"] for item in elena["references"])

    scan = (
        await client.post(
            "/v1/story/capture/scan",
            json={
                "text": "Rule: The lighthouse goes dark at noon.",
                "conversation_id": conversation["id"],
                "message_id": source_message["id"],
                "project_id": "default",
            },
        )
    ).json()
    candidate = scan["captures"][0]
    edited = (
        await client.patch(
            f"/v1/story/capture/{candidate['id']}",
            json={
                "statement": "The lighthouse goes dark only at noon.",
                "project_id": "default",
            },
        )
    ).json()
    assert edited["status"] == "pending"
    assert edited["statement"] == "The lighthouse goes dark only at noon."


@pytest.mark.asyncio
async def test_conversation_branch_tree_preserves_explicit_lineage(library_client) -> None:
    client, _, _ = library_client
    original = (
        await client.post(
            "/sessions/",
            json={"title": "Ending discussion", "project_id": "default"},
        )
    ).json()
    message = (
        await client.post(
            f"/sessions/{original['id']}/messages",
            json={"role": "user", "content": "Try the bright ending now."},
        )
    ).json()
    fork = (
        await client.post(
            f"/sessions/{original['id']}/fork",
            json={"title": "Darker ending", "message_id": message["id"]},
        )
    ).json()
    tree = (await client.get("/v1/conversations/tree", params={"project_id": "default"})).json()
    nodes = {item["id"]: item for item in tree["nodes"]}
    assert tree["roots"] == [original["id"]]
    assert nodes[original["id"]]["child_session_ids"] == [fork["id"]]
    assert nodes[fork["id"]]["parent_session_id"] == original["id"]
    assert nodes[fork["id"]]["forked_at_message_id"] == message["id"]
    assert nodes[fork["id"]]["word_count"] == 5


@pytest.mark.asyncio
async def test_lifecycle_publication_uncertainty_preserves_created_and_forked_sessions(
    library_client, monkeypatch
) -> None:
    client, adapter, _ = library_client
    source = (
        await client.post(
            "/sessions/", json={"title": "Source conversation", "project_id": "default"}
        )
    ).json()

    _inject_library_directory_failure(adapter, monkeypatch)
    created = (
        await client.post(
            "/sessions/", json={"title": "Committed lifecycle", "project_id": "default"}
        )
    ).json()
    fork = (
        await client.post(
            f"/sessions/{source['id']}/fork",
            json={"title": "Committed fork lifecycle"},
        )
    ).json()

    for session in (created, fork):
        assert (await client.get(f"/sessions/{session['id']}")).status_code == 200
        assert adapter._get_library_store().has_conversation(session["id"])


@pytest.mark.asyncio
async def test_move_publication_uncertainty_preserves_target_and_lifecycle(
    library_client, monkeypatch
) -> None:
    client, adapter, _ = library_client
    source = (
        await client.post("/sessions/", json={"title": "Move source", "project_id": "default"})
    ).json()
    target = (await client.post("/v1/projects", json={"name": "Move target"})).json()

    _inject_library_directory_failure(adapter, monkeypatch)
    moved = (
        await client.patch(f"/sessions/{source['id']}", json={"project_id": target["id"]})
    ).json()

    assert moved["project_id"] == target["id"]
    assert (await client.get(f"/sessions/{source['id']}")).status_code == 200
    lifecycle = adapter._get_library_store().get_conversation(source["id"])
    assert lifecycle.project_id == target["id"]


def _inject_library_directory_failure(adapter, monkeypatch) -> None:
    import os
    import stat

    library = adapter._get_library_store()
    original = os.fsync

    def fail(path) -> None:
        raise OSError("injected post-publication directory sync failure")

    def injected(descriptor) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode) and os.path.realpath(
            f"/proc/self/fd/{descriptor}"
        ) == str(library.path.parent):
            fail(library.path.parent)
        original(descriptor)

    monkeypatch.setattr(os, "fsync", injected)
