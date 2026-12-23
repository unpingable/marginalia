import json
import os
import stat

import pytest

from gov_webui import durable_io as io


def fail(*args, **kwargs):
    raise OSError("injected")


@pytest.mark.parametrize("stage", ["file", "replace", "directory", "replace_after"])
def test_publication_failures(tmp_path, monkeypatch, stage):
    path = tmp_path / "state"
    path.write_text("old")
    real_replace = os.replace

    def replace_after(*args):
        real_replace(*args)
        fail()

    target, name = {
        "file": (io.os, "fsync"),
        "replace": (io.os, "replace"),
        "directory": (io, "fsync_directory"),
        "replace_after": (io.os, "replace"),
    }[stage]
    monkeypatch.setattr(target, name, replace_after if stage == "replace_after" else fail)
    error = io.PublicationUncertainError if stage != "file" else OSError
    with pytest.raises(error):
        io.write_text_atomic(path, "new")
    assert path.read_text() == ("new" if stage in ("directory", "replace_after") else "old")
    assert list(tmp_path.iterdir()) == [path]


def test_atomic_json_and_permissions(tmp_path):
    path = tmp_path / "state"
    io.write_json_atomic(path, {"text": "é"})
    assert json.loads(path.read_text()) == {"text": "é"}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    io.write_text_atomic(path, "next", mode=0o400)
    assert stat.S_IMODE(path.stat().st_mode) == 0o400


def test_immutable_retry_and_conflict(tmp_path):
    path = tmp_path / "revision"
    io.create_immutable_text(path, "é")
    inode = path.stat().st_ino
    io.create_immutable_text(path, "é")
    with pytest.raises(FileExistsError):
        io.create_immutable_text(path, "different")
    assert path.read_text() == "é"
    assert path.stat().st_ino == inode
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("after", [False, True])
def test_immutable_link_failure(tmp_path, monkeypatch, after):
    path = tmp_path / "revision"
    real_link = os.link

    def link(*args):
        if after:
            real_link(*args)
        fail()

    monkeypatch.setattr(io.os, "link", link)
    with pytest.raises(io.PublicationUncertainError):
        io.create_immutable_text(path, "new")
    assert path.exists() == after
    assert list(tmp_path.iterdir()) == ([path] if after else [])


def test_immutable_directory_failure_and_retry(tmp_path, monkeypatch):
    path = tmp_path / "revision"
    with monkeypatch.context() as patch:
        patch.setattr(io, "fsync_directory", fail)
        with pytest.raises(io.PublicationUncertainError):
            io.create_immutable_text(path, "new")
    assert path.read_text() == "new"
    io.create_immutable_text(path, "new")


def test_cleanup_failure_preserves_destination_and_uncertainty(tmp_path, monkeypatch):
    path = tmp_path / "state"
    monkeypatch.setattr(io.os, "unlink", fail)
    with pytest.raises(io.PublicationUncertainError):
        io.write_text_atomic(path, "new")
    assert path.read_text() == "new"


def test_write_order_and_unique_staging(tmp_path, monkeypatch):
    path = tmp_path / "state"
    orphan = tmp_path / ".state.recovery.tmp"
    orphan.write_text("recovery")
    events = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        events.append("directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
        real_fsync(fd)

    def replace(source, destination):
        assert os.path.dirname(source) == str(tmp_path)
        assert source != str(orphan)
        events.append("replace")
        real_replace(source, destination)

    monkeypatch.setattr(io.os, "fsync", fsync)
    monkeypatch.setattr(io.os, "replace", replace)
    io.write_text_atomic(path, "new")
    assert events == ["file", "replace", "directory"]
    assert orphan.read_text() == "recovery"


def test_refuse_non_owner_permissions(tmp_path):
    with pytest.raises(ValueError):
        io.write_text_atomic(tmp_path / "state", "new", mode=0o644)
    assert not list(tmp_path.iterdir())


def test_cleanup_does_not_hide_prepublication_error(tmp_path, monkeypatch):
    path = tmp_path / "state"
    path.write_text("old")
    monkeypatch.setattr(io.os, "fsync", fail)
    monkeypatch.setattr(io.os, "unlink", fail)
    with pytest.raises(OSError) as caught:
        io.write_text_atomic(path, "new")
    assert not isinstance(caught.value, io.PublicationUncertainError)
    assert "Staging cleanup also failed" in caught.value.__notes__[0]
    assert path.read_text() == "old"


def test_uncertainty_keeps_path_and_cause(tmp_path, monkeypatch):
    path = tmp_path / "state"
    monkeypatch.setattr(io, "fsync_directory", fail)
    with pytest.raises(io.PublicationUncertainError) as caught:
        io.write_text_atomic(path, "new")
    assert caught.value.path == path
    assert isinstance(caught.value.cause, OSError)
    assert caught.value.__cause__ is caught.value.cause
