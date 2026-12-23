# SPDX-License-Identifier: Apache-2.0
"""A new installation starts neutral, an existing one keeps its identity, and neither depends on where this
repository happens to be developed."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from gov_webui.backup_store import WorkspaceBackupManager
from gov_webui.library_store import LibraryStore, LibraryStoreError, resolve_context_id
from gov_webui.session_store import SessionMessage, SessionStore
from gov_webui.state_layout import contexts_root, shared_root
from gov_webui.writer_lock import WriterLock

ROOT = Path(__file__).resolve().parents[1]


def open_library(root: Path, configured: str | None = None) -> LibraryStore:
    return LibraryStore(
        shared_root(root) / "library.json",
        default_context_id=resolve_context_id(root, configured),
        writer_lock=WriterLock(root, create=True),
    )


def established(root: Path) -> Path:
    """An installation whose identities differ from every built-in default."""
    now = "2026-01-02T03:04:05+00:00"
    path = shared_root(root) / "library.json"
    path.parent.mkdir(parents=True)
    project = {"archived": False, "created_at": now, "updated_at": now, "workspace_id": "rowan"}
    state = {
        "schema_version": 2,
        "default_workspace_id": "rowan",
        "default_project_id": "first",
        "workspaces": {
            "rowan": {
                "id": "rowan",
                "name": "Rowan's room",
                "default_project_id": "first",
                "backup_enabled": True,
                "backup_subdirectory": "rowan-archive",
                "backup_schedule": "daily",
                "backup_hour_utc": 9,
                "backup_retention_count": 21,
                "created_at": now,
                "updated_at": now,
            }
        },
        "projects": {
            "first": {**project, "id": "first", "name": "Tides", "context_id": "rowan-writing"},
            "second": {
                **project,
                "id": "second",
                "name": "Salt",
                "context_id": "rowan-writing-project-second",
            },
        },
        "conversations": {},
        "updated_at": now,
    }
    path.write_text(json.dumps(state, indent=2) + "\n")
    return path


def test_new_installation_is_neutral(tmp_path):
    assert resolve_context_id(tmp_path) == "default"
    state = open_library(tmp_path).snapshot()
    workspace = state.workspaces[state.default_workspace_id]
    assert (workspace.id, workspace.name) == ("default", "My writing")
    assert workspace.backup_subdirectory == "default"
    assert state.projects["default"].context_id == "default"


@pytest.mark.parametrize("configured", [None, ""])
def test_existing_identity_survives_without_configuration(tmp_path, configured):
    path = established(tmp_path)
    before = path.read_bytes()
    assert resolve_context_id(tmp_path, configured) == "rowan-writing"
    library = open_library(tmp_path, configured)
    assert path.read_bytes() == before
    workspace = library.default_workspace()
    assert (workspace.id, workspace.name) == ("rowan", "Rowan's room")
    assert (workspace.backup_subdirectory, workspace.backup_retention_count) == (
        "rowan-archive",
        21,
    )
    added = library.create_project("Third")
    assert added.workspace_id == "rowan"
    assert added.context_id.startswith("rowan-writing-project-")


def test_writing_without_a_library_is_not_replaced_by_an_empty_project(tmp_path):
    (contexts_root(tmp_path) / "rowan-writing" / "sessions").mkdir(parents=True)
    with pytest.raises(LibraryStoreError, match="set GOVERNOR_CONTEXT_ID"):
        resolve_context_id(tmp_path)
    assert not (shared_root(tmp_path) / "library.json").exists()
    assert resolve_context_id(tmp_path, "rowan-writing") == "rowan-writing"


def test_explicit_context_setting_still_wins(tmp_path):
    established(tmp_path)
    assert resolve_context_id(tmp_path, "chosen") == "chosen"


@pytest.mark.parametrize("damage", ["{", "[]", '{"projects": {}}', '{"projects": null}'])
def test_unreadable_library_is_reported_by_the_store_and_left_alone(tmp_path, damage):
    path = established(tmp_path)
    path.write_text(damage)
    assert resolve_context_id(tmp_path) == "default"
    with pytest.raises(Exception):
        open_library(tmp_path)
    assert path.read_text() == damage


def test_omitted_workspace_links_come_from_the_library_itself(tmp_path):
    path = established(tmp_path)
    raw = json.loads(path.read_text())
    del raw["default_workspace_id"]
    for project in raw["projects"].values():
        del project["workspace_id"]
    path.write_text(json.dumps(raw))
    state = open_library(tmp_path).snapshot()
    assert state.default_workspace_id == "rowan"
    assert {project.workspace_id for project in state.projects.values()} == {"rowan"}


def test_existing_writing_backs_up_and_restores_under_its_own_identity(tmp_path):
    root = tmp_path / "data"
    established(root)
    library = open_library(root)
    sessions = SessionStore(
        contexts_root(root) / "rowan-writing" / "sessions", writer_lock=library.writer_lock
    )
    session = sessions.create("rowan-writing", title="Chapter one")
    sessions.append_message(session.id, SessionMessage.create("user", "The tide went out twice."))
    library.sync_legacy_sessions([session.id])
    manager = WorkspaceBackupManager(
        data_root=root,
        backup_root=tmp_path / "backups",
        default_context_id=resolve_context_id(root),
        deployment={},
    )
    archive = Path(manager.create("rowan")["path"])
    assert archive.parent.name == "rowan-archive"
    restored = tmp_path / "restored"
    manager.restore(archive, target_data_root=restored)
    assert resolve_context_id(restored) == "rowan-writing"
    assert open_library(restored).default_workspace().name == "Rowan's room"
    copies = list((contexts_root(restored) / "rowan-writing" / "sessions").rglob("*.json"))
    assert any("The tide went out twice." in copy.read_text() for copy in copies)


def test_operator_commands_use_the_existing_context(tmp_path):
    established(tmp_path)
    result = subprocess.run(
        [sys.executable, "-m", "gov_webui.ops", "--data-root", str(tmp_path), "preflight"],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT / "src")},
    )
    assert json.loads(result.stdout)["projects"] == 2, result.stderr


def test_source_has_no_private_addresses_or_developer_home_directories():
    """Generic patterns only; names private to a deployment are checked where the export is made."""
    private = re.compile(
        r"\b(?:192\.168|10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b"
        r"|/(?:home|Users)/(?!(?:you|user|kimi)\b)[a-z]\w*/"
    )
    roots = ["src", "tools", "demos", "*.sh", "*.yml", ".env.example", "README.md"]
    files = [p for r in roots for p in ([*ROOT.glob(r)] if "*" in r else [ROOT / r])]
    found = []
    for path in (p for f in files for p in ([f] if f.is_file() else f.rglob("*")) if p.is_file()):
        if "node_modules" in path.parts or "__pycache__" in path.parts:
            continue
        for number, line in enumerate(path.read_bytes().decode("utf-8", "replace").splitlines(), 1):
            if private.search(line):
                found.append(f"{path.relative_to(ROOT)}:{number}")
    assert found == []
