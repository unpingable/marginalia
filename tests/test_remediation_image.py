# SPDX-License-Identifier: Apache-2.0
"""Image byte/provenance controls; Docker daemon observations are substituted."""

import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from gov_webui import remediation_image as image
from gov_webui.remediation_controllers import ControllerRefusal

ACTION = "a" * 64
CANDIDATE = "sha256:" + "b" * 64
PARENT = "sha256:" + "c" * 64


def archive(entries):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as handle:
        for name, content, mode, kind in entries:
            member = tarfile.TarInfo(name)
            member.mode, member.type = mode, kind
            member.size = len(content) if kind == tarfile.REGTYPE else 0
            if kind in {tarfile.SYMTYPE, tarfile.LNKTYPE}:
                member.linkname = "substitution"
            handle.addfile(member, io.BytesIO(content) if kind == tarfile.REGTYPE else None)
    return buffer.getvalue()


def package(content=b"original"):
    return archive(
        [
            ("gov_webui", b"", 0o755, tarfile.DIRTYPE),
            ("gov_webui/__init__.py", content, 0o644, tarfile.REGTYPE),
        ]
    )


class LocalDocker:
    def __init__(self):
        self.rows, self.commands, self.copies = {}, [], []
        self.archives = {}
        self.missing_ack = False

    def command(self, *args):
        self.commands.append(args)
        assert (
            args[0] == "create"
            and "--read-only" in args
            and args[args.index("--network") + 1] == "none"
        )
        name, artifact = args[args.index("--name") + 1], args[-1]
        assert name not in self.rows
        labels = dict(
            value.split("=", 1)
            for index, value in enumerate(args)
            if index and args[index - 1] == "--label"
        )
        identity = ("1" if artifact == CANDIDATE else "2") * 64
        self.rows[name] = {
            "id": identity,
            "image": artifact,
            "labels": labels,
            "state": {
                "Status": "created",
                "Running": False,
                "Pid": 0,
                "StartedAt": "0001-01-01T00:00:00Z",
            },
        }
        if self.missing_ack:
            self.missing_ack = False
            return subprocess.CompletedProcess(args, 0, b"", b"")
        return subprocess.CompletedProcess(args, 0, identity.encode() + b"\n", b"")

    def inspect(self, name):
        return self.rows.get(name)

    def copy_archive(self, identity, path, bound):
        self.copies.append((identity, path, bound))
        if (identity, path) in self.archives:
            return self.archives[identity, path]
        if path == image.PACKAGE_PATH:
            return package()
        name = Path(path).name
        return archive([(name, name.encode(), 0o755, tarfile.REGTYPE)])


def fixture(tmp_path):
    root = tmp_path / "candidate" / "src" / "gov_webui"
    root.mkdir(parents=True)
    (root / "__init__.py").write_bytes(b"original")
    docker = LocalDocker()
    proof = image.QualifiedImageProof(tmp_path / "proofs", docker=docker)
    args = (ACTION, CANDIDATE, PARENT, root, 65536)
    return proof, docker, root, args


def test_exact_package_native_match_and_read_only_replay(tmp_path):
    proof, docker, _, args = fixture(tmp_path)
    result = proof.prove(*args)
    assert result["package_matches_source"] and result["native_companions_match_parent"]
    assert result["containers_never_started"] and len(docker.commands) == 2
    assert set(result["native_inventory"]["candidate"]) == set(image.NATIVE_NAMES)
    assert proof.inspect(*args) == result and proof.prove(*args) == result
    assert len(docker.commands) == 2 and all(command[0] == "create" for command in docker.commands)
    assert all(
        Path(path).name in {"gov_webui", *image.NATIVE_NAMES} for _, path, _ in docker.copies
    )


def test_no_intent_inspection_does_not_create(tmp_path):
    proof, docker, _, args = fixture(tmp_path)
    assert proof.inspect(*args) is None
    assert docker.commands == docker.copies == []


def test_missing_ack_observes_original_and_never_repeats_create(tmp_path):
    proof, docker, _, args = fixture(tmp_path)
    docker.missing_ack = True
    with pytest.raises(ControllerRefusal, match="acknowledgment"):
        proof.prove(*args)
    assert len(docker.commands) == 1
    assert proof.inspect(*args) is None  # Parent has not had an intent/effect yet.
    result = proof.prove(*args)
    assert result["containers"]["candidate"]["container_id"] == "1" * 64
    assert len(docker.commands) == 2


def test_missing_original_container_is_indeterminate_not_recreated(tmp_path):
    proof, docker, _, args = fixture(tmp_path)
    proof.prove(*args)
    docker.rows.pop(next(iter(docker.rows)))
    assert proof.inspect(*args) is None
    with pytest.raises(ControllerRefusal, match="unavailable"):
        proof.prove(*args)
    assert len(docker.commands) == 2


@pytest.mark.parametrize("change", ["id", "image", "label", "running", "started", "pid"])
def test_original_container_binding_and_never_started_requirement(tmp_path, change):
    proof, docker, _, args = fixture(tmp_path)
    proof.prove(*args)
    row = next(iter(docker.rows.values()))
    if change == "id":
        row["id"] = "3" * 64
    if change == "image":
        row["image"] = PARENT
    if change == "label":
        row["labels"]["marginalia.action"] = "d" * 64
    if change == "running":
        row["state"].update(Running=True, Status="running", Pid=123)
    if change == "started":
        row["state"]["StartedAt"] = "2026-10-04T00:00:00Z"
    if change == "pid":
        row["state"]["Pid"] = False
    with pytest.raises(ControllerRefusal):
        proof.inspect(*args)
    assert len(docker.commands) == 2


@pytest.mark.parametrize("kind", ["changed", "extra", "mode", "native", "source_changed"])
def test_installed_bytes_full_package_and_native_equality(tmp_path, kind):
    proof, docker, source, args = fixture(tmp_path)
    if kind == "changed":
        docker.archives["1" * 64, image.PACKAGE_PATH] = package(b"changed")
    if kind == "extra":
        docker.archives["1" * 64, image.PACKAGE_PATH] = archive(
            [
                ("gov_webui/__init__.py", b"original", 0o644, tarfile.REGTYPE),
                ("gov_webui/extra.py", b"extra", 0o644, tarfile.REGTYPE),
            ]
        )
    if kind == "mode":
        docker.archives["1" * 64, image.PACKAGE_PATH] = archive(
            [("gov_webui/__init__.py", b"original", 0o755, tarfile.REGTYPE)]
        )
    if kind == "native":
        docker.archives["1" * 64, "/usr/local/bin/ag-providerd"] = archive(
            [("ag-providerd", b"changed", 0o755, tarfile.REGTYPE)]
        )
    if kind == "source_changed":
        original = docker.copy_archive

        def mutate(*arguments):
            value = original(*arguments)
            (source / "__init__.py").write_bytes(b"concurrent change")
            return value

        docker.copy_archive = mutate
    with pytest.raises(ControllerRefusal):
        proof.prove(*args)
    assert not (proof.root / ACTION / "proof.json").exists()


def test_cache_excluded_but_links_in_cache_are_refused(tmp_path):
    proof, docker, source, args = fixture(tmp_path)
    cache = source / "__pycache__"
    cache.mkdir()
    (cache / "local.pyc").write_bytes(b"cache")
    docker.archives["1" * 64, image.PACKAGE_PATH] = archive(
        [
            ("gov_webui/__init__.py", b"original", 0o644, tarfile.REGTYPE),
            ("gov_webui/__pycache__/local.pyc", b"different cache", 0o644, tarfile.REGTYPE),
        ]
    )
    assert proof.prove(*args)["package_matches_source"]
    docker.archives["1" * 64, image.PACKAGE_PATH] = archive(
        [
            ("gov_webui/__init__.py", b"original", 0o644, tarfile.REGTYPE),
            ("gov_webui/__pycache__/local.pyc", b"", 0o644, tarfile.SYMTYPE),
        ]
    )
    with pytest.raises(ControllerRefusal):
        proof.inspect(*args)


@pytest.mark.parametrize(
    "control",
    [
        "symlink",
        "hardlink",
        "traversal",
        "absolute",
        "duplicate",
        "wrong_root",
        "trailing",
        "truncated",
        "size",
    ],
)
def test_strict_tar_negative_controls(control):
    name, kind = "gov_webui/__init__.py", tarfile.REGTYPE
    if control == "symlink":
        kind = tarfile.SYMTYPE
    if control == "hardlink":
        kind = tarfile.LNKTYPE
    if control == "traversal":
        name = "gov_webui/../other"
    if control == "absolute":
        name = "/gov_webui/__init__.py"
    if control == "wrong_root":
        name = "other/__init__.py"
    entries = [(name, b"original", 0o644, kind)]
    if control == "duplicate":
        entries *= 2
    raw = archive(entries)
    if control == "trailing":
        raw += b"non-padding"
    if control == "truncated":
        raw = raw[:515]
    with pytest.raises(ControllerRefusal):
        image._archive_inventory(raw, "gov_webui", 2 if control == "size" else 65536)


@pytest.mark.parametrize("control", ["directory", "extra", "link", "wrong_name"])
def test_native_copy_is_exact_single_ordinary_file(control):
    name, kind = "docket", tarfile.REGTYPE
    if control == "directory":
        kind = tarfile.DIRTYPE
    if control == "link":
        kind = tarfile.LNKTYPE
    if control == "wrong_name":
        name = "ag-loopctl"
    entries = [(name, b"native", 0o755, kind)]
    if control == "extra":
        entries.append(("extra", b"extra", 0o755, tarfile.REGTYPE))
    with pytest.raises(ControllerRefusal):
        image._archive_inventory(archive(entries), "docket", image.NATIVE_TAR_LIMIT, single=True)


def test_source_change_invalidates_retained_intent(tmp_path):
    proof, docker, source, args = fixture(tmp_path)
    proof.prove(*args)
    (source / "__init__.py").write_bytes(b"new")
    with pytest.raises(ControllerRefusal):
        proof.inspect(*args)
    assert len(docker.commands) == 2


@pytest.mark.parametrize("ignore_term", [False, True])
def test_bounded_native_copy_uses_fixed_selector_and_cleans_own_child(
    tmp_path, monkeypatch, ignore_term
):
    real = subprocess.Popen
    children, calls = [], []

    def local_child(command, **options):
        calls.append((command, options))
        script = (
            "import os,time,signal,json;from pathlib import Path;"
            + ("signal.signal(signal.SIGTERM,signal.SIG_IGN);" if ignore_term else "")
            + "Path("
            + repr(str(tmp_path / "copy-child.json"))
            + ").write_text(json.dumps({'pid':os.getpid(),'pgid':os.getpgrp()}));"
            + "os.write(1,b'x'*4096);time.sleep(10)"
        )
        child = real(command[:5] + [sys.executable, "-c", script], **options)
        children.append(child)
        return child

    monkeypatch.setattr(image.subprocess, "Popen", local_child)
    with pytest.raises(ControllerRefusal, match="bound"):
        image._bounded_copy_archive("1" * 64, image.PACKAGE_PATH, 128)
    assert children[0].poll() is not None
    command, options = calls[0]
    assert command == [
        "/usr/bin/timeout",
        "--foreground",
        "--signal=TERM",
        "--kill-after=2s",
        "20s",
        "/usr/bin/docker",
        "cp",
        "1" * 64 + ":" + image.PACKAGE_PATH,
        "-",
    ]
    assert not options.get("start_new_session") and "DOCKER_HOST" not in options["env"]
    child_identity = json.loads((tmp_path / "copy-child.json").read_text())
    assert child_identity["pgid"] == os.getpgrp()
    with pytest.raises(ProcessLookupError):
        os.kill(child_identity["pid"], 0)


def test_default_metadata_mechanics_strips_ambient_context_selectors(tmp_path, monkeypatch):
    calls = []

    def command(argv, **options):
        calls.append((argv, options))
        return subprocess.CompletedProcess(argv, 0, b"[]", b"")

    monkeypatch.setattr(image.subprocess, "run", command)
    monkeypatch.setenv("DOCKER_HOST", "unused-substitution")
    monkeypatch.setenv("DOCKER_CONTEXT", "unused-substitution")
    proof = image.QualifiedImageProof(tmp_path / "proof")
    proof.docker.command("container", "inspect", "1" * 64)
    argv, options = calls[0]
    assert argv == ["/usr/bin/docker", "container", "inspect", "1" * 64]
    assert options["env"] == {"PATH": "/usr/bin:/bin", "DOCKER_CONFIG": "/nonexistent"}
