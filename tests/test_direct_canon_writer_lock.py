"""Direct canon publication must obey the same root authority as web writers."""

import os
from pathlib import Path
import subprocess
import sys

import pytest

from gov_webui.canon_context import ContextInput, read_context, replace_context
from gov_webui.writer_continuity import Anchor, AnchorRegistry, AnchorType, create_registry
from gov_webui.writer_lock import WriterLock, WriterLockRequired


def tree(root):
    return {
        str(p.relative_to(root)): (
            p.lstat().st_mode,
            p.read_bytes() if p.is_file() else None,
        )
        for p in (root, *root.rglob("*"))
    }


def publish(kind, context, lock=None):
    if kind == "registry":
        registry = create_registry(context / ".governor", writer_lock=lock)
        registry.register(Anchor(id="a", anchor_type=AnchorType.CANON, description="A fact"))
        registry.save(context / ".governor/continuity/anchors.json")
    else:
        replace_context(context, ContextInput(), read_context(context).version, writer_lock=lock)


@pytest.mark.parametrize("kind", ["registry", "context"])
def test_public_canon_writer_cannot_bypass_exclusive_root_owner(tmp_path, kind):
    """Promoted 5E probe: an uninjected child cannot publish during capture."""
    root = tmp_path / "data"
    context = root / ".marginalia/contexts/project"
    context.mkdir(parents=True)
    program = """
from pathlib import Path
import sys
from gov_webui.canon_context import ContextInput, replace_context
from gov_webui.writer_continuity import AnchorRegistry
context = Path(sys.argv[2])
if sys.argv[1] == 'registry':
    AnchorRegistry().save(context / '.governor/continuity/anchors.json')
else:
    replace_context(context, ContextInput(), 0)
"""
    lock = WriterLock(root, create=True)
    with lock.exclusive():
        before = tree(root)
        child = subprocess.run(
            [sys.executable, "-c", program, kind, str(context)],
            env={**os.environ, "MARGINALIA_DATA_ROOT": str(root)},
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert child.returncode != 0 and "WriterLockRequired" in child.stderr, child
        assert tree(root) == before
    publish(kind, context, lock)


@pytest.mark.parametrize("kind", ["registry", "context"])
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("authority", ["missing", "wrong"])
def test_refused_authority_preserves_entire_tree(tmp_path, kind, existing, authority):
    root = tmp_path / "data"
    root.mkdir()
    context = root / ".marginalia/contexts/project"
    if existing:
        publish(kind, context, WriterLock(root, create=True))
    lock = None if authority == "missing" else WriterLock(tmp_path / "wrong", create=True)
    before = tree(tmp_path)
    with pytest.raises(WriterLockRequired):
        publish(kind, context, lock)
    assert tree(tmp_path) == before


def test_registry_validates_actual_save_destination(tmp_path):
    root = tmp_path / "data"
    context = root / ".marginalia/contexts/project"
    lock = WriterLock(root, create=True)
    publish("registry", context, lock)
    registry = create_registry(context / ".governor", writer_lock=lock)
    before = tree(tmp_path)
    for destination in (
        tmp_path / "other/.marginalia/contexts/p/anchors.json",
        tmp_path / "outside/anchors.json",
    ):
        with pytest.raises(WriterLockRequired):
            registry.save(destination)
        assert tree(tmp_path) == before


@pytest.mark.parametrize("kind", ["registry", "context"])
def test_destination_alias_cannot_escape_authorized_root(tmp_path, kind):
    root = tmp_path / "data"
    context = root / ".marginalia/contexts/project"
    context.mkdir(parents=True)
    outside = tmp_path / "other/.marginalia/shared"
    outside.mkdir(parents=True)
    (context / (".governor" if kind == "registry" else "marginalia")).symlink_to(
        outside, target_is_directory=True
    )
    before = tree(tmp_path)
    with pytest.raises(WriterLockRequired):
        publish(kind, context, WriterLock(root, create=True))
    assert tree(tmp_path) == before


@pytest.mark.parametrize("kind", ["registry", "context", "view"])
def test_publication_parent_alias_cannot_hide_behind_in_root_document_target(tmp_path, kind):
    root = tmp_path / "data"
    context = root / ".marginalia/contexts/project"
    context.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    if kind in {"context", "view"}:
        (context / "marginalia").symlink_to(outside, target_is_directory=True)
        destination = context / "marginalia/canon-context.json"
    else:
        (context / ".governor/continuity").mkdir(parents=True)
        (context / ".governor/continuity").rmdir()
        (context / ".governor/continuity").symlink_to(outside, target_is_directory=True)
        destination = context / ".governor/continuity/anchors.json"
    # Leaf resolution returns inside root, but mkdir/temp/replace act outside it.
    destination.symlink_to(root / "missing.json")
    before = tree(tmp_path)
    with pytest.raises(WriterLockRequired):
        if kind == "view":
            from gov_webui.canon_context import context_view

            context_view(context)
        else:
            publish(kind, context, WriterLock(root, create=True))
    assert tree(tmp_path) == before
    assert not (root / "missing.json").exists()


def test_normal_legacy_context_alias_preserves_replacement_and_cas(tmp_path):
    from gov_webui.canon_context import VersionConflict

    root = tmp_path / "data"
    contexts = root / ".marginalia/contexts"
    contexts.mkdir(parents=True)
    (root / ".governor").symlink_to(contexts, target_is_directory=True)
    context = root / ".governor/project"
    lock = WriterLock(root, create=True)
    assert replace_context(context, ContextInput(), 0, writer_lock=lock).version == 1
    assert replace_context(context, ContextInput(), 1, writer_lock=lock).version == 2
    before = tree(root)
    with pytest.raises(VersionConflict):
        replace_context(context, ContextInput(), 1, writer_lock=lock)
    assert tree(root) == before


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("operation", ["read", "write"])
def test_canon_project_lock_alias_refuses_without_mutation(tmp_path, existing, operation):
    from gov_webui.canon_context import context_view

    root = tmp_path / "data"
    context = root / ".marginalia/contexts/project"
    directory = context / "marginalia"
    directory.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "lock-target"
    if existing:
        target.write_bytes(b"external bytes")
        target.chmod(0o644)
    (directory / ".project-state.lock").symlink_to(target)
    before = tree(tmp_path)
    with pytest.raises(WriterLockRequired):
        if operation == "read":
            context_view(context)
        else:
            replace_context(context, ContextInput(), 0, writer_lock=WriterLock(root, create=True))
    assert tree(tmp_path) == before


def test_context_view_without_existing_lock_preserves_tree(tmp_path):
    from gov_webui.canon_context import context_view

    root = tmp_path / "data"
    context = root / ".marginalia/contexts/project"
    context.mkdir(parents=True)
    before = tree(root)

    with pytest.raises(WriterLockRequired):
        context_view(context)
    assert tree(root) == before


def test_context_view_preserves_existing_lock_on_read_only_tree(tmp_path, monkeypatch):
    import errno

    from gov_webui.canon_context import context_view
    from gov_webui.project_state import project_state_lock

    root = tmp_path / "data"
    context = root / ".marginalia/contexts/project"
    directory = context / "marginalia"
    with project_state_lock(context):
        pass
    lock_path = directory / ".project-state.lock"
    lock_path.chmod(0o444)
    for path in (directory, context, context.parent, root):
        path.chmod(0o555)
    before = tree(root)
    native_open, native_mkdir = os.open, os.mkdir

    def protected(path):
        return not isinstance(path, int) and Path(path).is_relative_to(root)

    def read_only_open(path, flags, *args, **kwargs):
        if protected(path) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
            raise OSError(errno.EROFS, "read-only fixture", str(path))
        return native_open(path, flags, *args, **kwargs)

    def read_only_mkdir(path, *args, **kwargs):
        if protected(path):
            raise OSError(errno.EROFS, "read-only fixture", str(path))
        return native_mkdir(path, *args, **kwargs)

    def read_only_fchmod(*args, **kwargs):
        raise OSError(errno.EROFS, "read-only fixture")

    monkeypatch.setattr(os, "open", read_only_open)
    monkeypatch.setattr(os, "mkdir", read_only_mkdir)
    monkeypatch.setattr(os, "fchmod", read_only_fchmod)
    try:
        view = context_view(context)
        assert view["document"]["version"] == 0
        assert tree(root) == before
    finally:
        for path in (root, context.parent, context, directory):
            path.chmod(0o700)
        lock_path.chmod(0o600)


def test_registry_roundtrip_preserves_uninjected_reads(tmp_path):
    root = tmp_path / "data"
    context = root / ".marginalia/contexts/project"
    lock = WriterLock(root, create=True)
    publish("registry", context, lock)
    publish("context", context, lock)
    destination = context / ".governor/continuity/anchors.json"
    lock.path.unlink()
    before = tree(root)
    registry = create_registry(context / ".governor")
    assert registry.get("a").description == "A fact"
    assert AnchorRegistry.load(destination).to_dict() == registry.to_dict()
    assert read_context(context).version == 1
    assert tree(root) == before
    registry = AnchorRegistry.load(destination, writer_lock=lock)
    registry.save(destination)
    assert registry.to_dict() == {"anchors": [registry.get("a").to_dict()]}


@pytest.mark.parametrize("kind", ["registry", "context"])
def test_authorized_child_waits_for_exclusive_and_succeeds_after_release(tmp_path, kind):
    root = tmp_path / "data"
    context = root / ".marginalia/contexts/project"
    context.mkdir(parents=True)
    program = """
from pathlib import Path
import sys
from gov_webui.writer_lock import WriterLock
from test_direct_canon_writer_lock import publish
print('ready', flush=True)
publish(sys.argv[1], Path(sys.argv[2]), WriterLock(Path(sys.argv[3]), create=False))
print('published', flush=True)
"""
    lock = WriterLock(root, create=True)
    child = None
    try:
        with lock.exclusive():
            before = tree(root)
            child = subprocess.Popen(
                [sys.executable, "-c", program, kind, str(context), str(root)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            import select

            assert select.select([child.stdout], [], [], 10)[0]
            assert child.stdout.readline().strip() == "ready"
            with pytest.raises(subprocess.TimeoutExpired):
                child.wait(timeout=0.2)
            assert tree(root) == before
        stdout, stderr = child.communicate(timeout=10)
        assert child.returncode == 0, stderr
        assert stdout.strip() == "published"
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.communicate()
