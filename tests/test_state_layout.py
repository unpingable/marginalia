# SPDX-License-Identifier: Apache-2.0
"""Application state-root migration and previous-image compatibility."""

from __future__ import annotations

from writer_fixtures import generation_writer_lock
from gov_webui.writer_lock import WriterLock

from pathlib import Path

import pytest

from gov_webui.state_layout import (
    StateLayoutError,
    contexts_root,
    migrate_state_layout,
    shared_root,
)


def test_migration_is_write_through_for_new_and_previous_images(tmp_path: Path) -> None:
    legacy_contexts = tmp_path / ".governor"
    legacy_shared = tmp_path / "marginalia"
    (legacy_contexts / "novel" / "sessions").mkdir(parents=True)
    (legacy_contexts / "novel" / "sessions" / "before.json").write_text("old")
    legacy_shared.mkdir()
    (legacy_shared / "library.json").write_text("{}")

    result = migrate_state_layout(tmp_path, writer_lock=WriterLock(tmp_path, create=True))

    assert result["contexts"] == "moved"
    assert (contexts_root(tmp_path) / "novel" / "sessions" / "before.json").read_text() == "old"
    assert (shared_root(tmp_path) / "library.json").read_text() == "{}"
    assert legacy_contexts.is_symlink()
    assert legacy_shared.is_symlink()

    # New image write, previous image read.
    (contexts_root(tmp_path) / "novel" / "sessions" / "new.json").write_text("new")
    assert (legacy_contexts / "novel" / "sessions" / "new.json").read_text() == "new"
    # Previous image write, new image read.
    (legacy_shared / "previous-image.json").write_text("rollback")
    assert (shared_root(tmp_path) / "previous-image.json").read_text() == "rollback"

    assert (
        migrate_state_layout(tmp_path, writer_lock=WriterLock(tmp_path, create=True))["contexts"]
        == "already_migrated"
    )


def test_migration_refuses_two_independent_state_trees(tmp_path: Path) -> None:
    legacy = tmp_path / ".governor"
    current = contexts_root(tmp_path)
    legacy.mkdir()
    current.mkdir(parents=True)
    (legacy / "state.txt").write_text("legacy")
    (current / "state.txt").write_text("current")
    with pytest.raises(StateLayoutError, match="both legacy"):
        migrate_state_layout(tmp_path, writer_lock=WriterLock(tmp_path, create=True))
    assert (legacy / "state.txt").read_text() == "legacy"
    assert (current / "state.txt").read_text() == "current"


def test_migration_restores_missing_legacy_links_idempotently(tmp_path: Path) -> None:
    contexts_root(tmp_path).mkdir(parents=True)

    first = migrate_state_layout(tmp_path, writer_lock=WriterLock(tmp_path, create=True))

    legacy_contexts = tmp_path / ".governor"
    legacy_shared = tmp_path / "marginalia"
    assert legacy_contexts.is_symlink()
    assert legacy_contexts.readlink() == Path(".marginalia/contexts")
    assert legacy_contexts.resolve() == contexts_root(tmp_path).resolve()
    assert legacy_shared.is_symlink()
    assert legacy_shared.readlink() == Path(".marginalia/shared")
    assert legacy_shared.resolve() == shared_root(tmp_path).resolve()
    marker = tmp_path / ".marginalia" / "state-layout.json"
    marker_bytes = marker.read_bytes()

    second = migrate_state_layout(tmp_path, writer_lock=WriterLock(tmp_path, create=True))
    assert first["contexts"] == "already_migrated"
    assert second["contexts"] == second["shared"] == "already_migrated"
    assert marker.read_bytes() == marker_bytes
    assert legacy_contexts.readlink() == Path(".marginalia/contexts")
