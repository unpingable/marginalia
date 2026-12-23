# SPDX-License-Identifier: Apache-2.0
"""Installed image/source correspondence through never-started metadata containers.

The trusted Docker daemon's exact image/content correspondence is assumed. Labels
bind custody; copied ordinary file bytes establish package/native correspondence.
No archive is extracted, and no image command is started or executed.
"""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import tarfile
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from gov_webui.writer_placement import reject_captured_paths

from gov_webui.remediation_controllers import ControllerRefusal, DockerMechanics, canonical, install

PACKAGE_PATH = "/usr/local/lib/python3.11/site-packages/gov_webui"
NATIVE_NAMES = ("ag-loopctl", "docket", "ag-providerctl", "ag-providerd")
NATIVE_TAR_LIMIT = 64 * 1024**2
MAX_MEMBERS = 8192
INTENT_SCHEMA = "marginalia.remediation-image-proof-intent/v1"
PROOF_SCHEMA = "marginalia.remediation-image-proof/v1"


def _digest(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


def _fixed_docker_command(command, **options):
    # Constructor dependency is trusted, but the production default has no ambient
    # Docker context/configuration selector distinct from the copy helper.
    options["env"] = {"PATH": "/usr/bin:/bin", "DOCKER_CONFIG": "/nonexistent"}
    return subprocess.run(command, **options)


def _ignored(parts: tuple[str, ...]) -> bool:
    return "__pycache__" in parts or parts[-1].endswith(".pyc")


def _source_inventory(root: Path, limit: int) -> list[dict]:
    if not root.is_absolute() or root.name != "gov_webui" or root.is_symlink() or not root.is_dir():
        raise ControllerRefusal("candidate package root differs")
    entries, total, count = [], 0, 0
    for directory, names, files in os.walk(root, followlinks=False):
        for name in names:
            path = Path(directory) / name
            if path.is_symlink():
                raise ControllerRefusal("candidate package directory is a link")
        for name in files:
            path = Path(directory) / name
            before = path.lstat()
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise ControllerRefusal("candidate package file is not ordinary")
            count += 1
            if count > MAX_MEMBERS:
                raise ControllerRefusal("candidate package member bound exceeded")
            parts = path.relative_to(root).parts
            if _ignored(parts):
                continue
            total += before.st_size
            if total > limit:
                raise ControllerRefusal("candidate package source bound exceeded")
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as handle:
                opened = os.fstat(handle.fileno())
                content = handle.read(before.st_size + 1)
                after = os.fstat(handle.fileno())
            stable = lambda value: (
                value.st_dev,
                value.st_ino,
                value.st_mode,
                value.st_nlink,
                value.st_size,
                value.st_mtime_ns,
                value.st_ctime_ns,
            )
            if (
                any(stable(value) != stable(before) for value in (opened, after, path.lstat()))
                or len(content) != before.st_size
            ):
                raise ControllerRefusal("candidate package changed during inventory")
            # Wheel installation normalizes the candidate source file mode.
            entries.append(
                {
                    "path": str(PurePosixPath(*parts)),
                    "sha256": _digest(content),
                    "size": len(content),
                    "mode": 0o644,
                }
            )
    return sorted(entries, key=lambda entry: entry["path"])


def _archive_inventory(
    raw: bytes, basename: str, limit: int, *, single: bool = False
) -> list[dict]:
    if not isinstance(raw, bytes) or len(raw) > (
        NATIVE_TAR_LIMIT if single else limit + MAX_MEMBERS * 1024
    ):
        raise ControllerRefusal("copied archive exceeds admitted bound")
    entries, seen, total, end = [], set(), 0, 0
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
            for index, member in enumerate(archive):
                if (
                    index >= MAX_MEMBERS
                    or set(member.pax_headers) - {"path", "mtime", "atime", "ctime"}
                    or member.issparse()
                ):
                    raise ControllerRefusal("copied archive member format differs")
                name = member.name.rstrip("/")
                parts = name.split("/")
                if (
                    not name
                    or name.startswith("/")
                    or any(part in {"", ".", ".."} for part in parts)
                    or "\\" in name
                    or any(ord(c) < 32 for c in name)
                ):
                    raise ControllerRefusal("copied archive pathname differs")
                if parts[0] != basename or name in seen:
                    raise ControllerRefusal("copied archive root or member identity differs")
                seen.add(name)
                end = member.offset_data + ((member.size + 511) // 512) * 512
                if not member.isdir() and not member.isreg():
                    raise ControllerRefusal(
                        "copied archive requires ordinary files and directories"
                    )
                if member.isdir():
                    if single:
                        raise ControllerRefusal("native archive is not a single ordinary file")
                    continue
                if single and (len(parts) != 1 or entries):
                    raise ControllerRefusal("native archive is not a single ordinary file")
                if not single and len(parts) < 2:
                    raise ControllerRefusal("package archive root is not a directory")
                total += member.size
                if member.size < 0 or total > limit:
                    raise ControllerRefusal("copied archive content exceeds source bound")
                handle = archive.extractfile(member)
                if handle is None:
                    raise ControllerRefusal("copied ordinary file is unavailable")
                digest, count = hashlib.sha256(), 0
                while block := handle.read(65536):
                    count += len(block)
                    if count > member.size:
                        raise ControllerRefusal("copied file exceeds declared size")
                    digest.update(block)
                if count != member.size:
                    raise ControllerRefusal("copied file is incomplete")
                relative = parts if single else parts[1:]
                if not single and _ignored(tuple(relative)):
                    continue
                if not single and member.mode != 0o644:
                    raise ControllerRefusal("installed package file mode differs")
                entries.append(
                    {
                        "path": "/".join(relative),
                        "sha256": "sha256:" + digest.hexdigest(),
                        "size": member.size,
                        "mode": member.mode,
                    }
                )
        if len(raw) % 512 or any(memoryview(raw)[end:]):
            raise ControllerRefusal("copied archive contains non-padding trailing bytes")
    except (tarfile.TarError, OSError, ValueError) as exc:
        raise ControllerRefusal("copied archive is invalid") from exc
    if not entries or (single and len(entries) != 1):
        raise ControllerRefusal("copied archive has no expected ordinary files")
    return sorted(entries, key=lambda entry: entry["path"])


def _bounded_copy_archive(container_id: str, path: str, max_bytes: int) -> bytes:
    """Fixed read-only Docker cp with an output cap enforced while reading."""
    if not re.fullmatch(r"[0-9a-f]{64}", container_id) or path not in {
        PACKAGE_PATH,
        *("/usr/local/bin/" + name for name in NATIVE_NAMES),
    }:
        raise ControllerRefusal("image copy selector differs")
    process = subprocess.Popen(
        [
            "/usr/bin/timeout",
            "--foreground",
            "--signal=TERM",
            "--kill-after=2s",
            "20s",
            "/usr/bin/docker",
            "cp",
            container_id + ":" + path,
            "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "DOCKER_CONFIG": "/nonexistent"},
    )
    deadline, output = time.monotonic() + 30, io.BytesIO()
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ControllerRefusal("image copy deadline exceeded")
                if not selector.select(remaining):
                    raise ControllerRefusal("image copy deadline exceeded")
                block = os.read(process.stdout.fileno(), min(65536, max_bytes + 1 - output.tell()))
                if not block:
                    break
                if output.tell() + len(block) > max_bytes:
                    raise ControllerRefusal("image copy output exceeds admitted bound")
                output.write(block)
        if process.wait(timeout=max(0.001, deadline - time.monotonic())) != 0:
            raise ControllerRefusal("image copy failed")
        return output.getvalue()
    except (OSError, subprocess.SubprocessError) as exc:
        raise ControllerRefusal("image copy observation unavailable") from exc
    finally:
        # Stay in the captured original executor group. GNU timeout --foreground
        # forwards TERM then KILL to its direct Docker child; parent loss leaves
        # the independent timer alive in that same group. Never signal a shared
        # inherited group from this helper.
        try:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
        finally:
            process.stdout.close()


class QualifiedImageProof:
    def __init__(self, state_root: Path, *, docker=None):
        reject_captured_paths(state_root)
        self.root = Path(state_root)
        if not self.root.is_absolute() or self.root.is_symlink():
            raise ControllerRefusal("image proof state root differs")
        self.docker = docker or DockerMechanics(command_runner=_fixed_docker_command)

    @contextmanager
    def _ownership(self, directory: Path):
        reject_captured_paths(directory)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(directory / ".owner.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                raise ControllerRefusal("image proof owner lock differs")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ControllerRefusal("image proof has an active owner") from exc
            yield
        finally:
            os.close(fd)

    def _intent(
        self, action_id, candidate_image, parent_image, candidate_package_root, max_source_bytes
    ):
        if not isinstance(action_id, str) or not re.fullmatch(r"[0-9a-f]{64}", action_id):
            raise ControllerRefusal("image proof action identity differs")
        for image in (candidate_image, parent_image):
            if not isinstance(image, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
                raise ControllerRefusal("image proof requires exact image artifacts")
        if type(max_source_bytes) is not int or not 1 <= max_source_bytes <= 64 * 1024**2:
            raise ControllerRefusal("image proof source bound differs")
        root = Path(candidate_package_root)
        source = _source_inventory(root, max_source_bytes)
        return {
            "schema": INTENT_SCHEMA,
            "action_id": action_id,
            "candidate_image": candidate_image,
            "parent_image": parent_image,
            "candidate_package_root": str(root),
            "max_source_bytes": max_source_bytes,
            "source_inventory": source,
            "source_inventory_digest": _digest(canonical(source)),
        }

    def _observe(self, directory, intent, role, *, create):
        image = intent[role + "_image"]
        name = "marginalia-image-proof-" + intent["action_id"] + "-" + role
        labels = {
            "marginalia.action": intent["action_id"],
            "marginalia.image": image,
            "marginalia.image-proof-role": role,
        }
        wanted = {
            "schema": "marginalia.remediation-image-container-intent/v1",
            "name": name,
            "image": image,
            "labels": labels,
        }
        path = directory / (role + "-intent.json")
        if not path.exists():
            if not create:
                return None
            install(path, wanted)  # Durable intent before the one create attempt.
            argv = [
                "create",
                "--name",
                name,
                "--read-only",
                "--network",
                "none",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--entrypoint",
                "/bin/false",
            ]
            for key, value in sorted(labels.items()):
                argv += ["--label", key + "=" + value]
            created = self.docker.command(*argv, image)
            identity = created.stdout.decode("ascii").strip()
            if not re.fullmatch(r"[0-9a-f]{64}", identity):
                raise ControllerRefusal("image metadata create acknowledgment differs")
            install(directory / (role + "-created.json"), {**wanted, "container_id": identity})
        elif json.loads(path.read_bytes()) != wanted:
            raise ControllerRefusal("image metadata retained intent differs")
        row = self.docker.inspect(name)
        if row is None:
            return None  # Missing original is indeterminate; never replace it.
        if (
            not isinstance(row.get("id"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", row["id"])
            or row["image"] != image
            or any(row["labels"].get(k) != v for k, v in labels.items())
        ):
            raise ControllerRefusal("image metadata producer binding differs")
        state = row["state"]
        if (
            state.get("Status") != "created"
            or state.get("Running") is not False
            or type(state.get("Pid")) is not int
            or state["Pid"] != 0
            or not str(state.get("StartedAt", "")).startswith("0001-")
        ):
            raise ControllerRefusal("image metadata container is not proven never-started")
        acknowledged = {**wanted, "container_id": row["id"]}
        # Missing create ACK can be recovered only from exact original name/image/labels.
        install(directory / (role + "-created.json"), acknowledged)
        return acknowledged

    def _copy(self, identity, path, bound):
        # Constructor-only local substitution; no candidate descriptor selects it.
        method = getattr(self.docker, "copy_archive", None)
        return (
            method(identity, path, bound)
            if method
            else _bounded_copy_archive(identity, path, bound)
        )

    def _collect(self, directory, intent, *, create):
        rows = {
            role: self._observe(directory, intent, role, create=create)
            for role in ("candidate", "parent")
        }
        if any(row is None for row in rows.values()):
            return None
        inventories, natives = {}, {}
        for role, row in rows.items():
            raw = self._copy(
                row["container_id"], PACKAGE_PATH, intent["max_source_bytes"] + MAX_MEMBERS * 1024
            )
            inventories[role] = _archive_inventory(raw, "gov_webui", intent["max_source_bytes"])
            del raw
            natives[role] = {}
            for name in NATIVE_NAMES:
                raw = self._copy(row["container_id"], "/usr/local/bin/" + name, NATIVE_TAR_LIMIT)
                natives[role][name] = _archive_inventory(raw, name, NATIVE_TAR_LIMIT, single=True)[
                    0
                ]
                del raw
        if inventories["candidate"] != intent["source_inventory"]:
            raise ControllerRefusal("installed image package differs from exact candidate source")
        if natives["candidate"] != natives["parent"]:
            raise ControllerRefusal("candidate native companions differ from qualified parent")
        if (
            _source_inventory(Path(intent["candidate_package_root"]), intent["max_source_bytes"])
            != intent["source_inventory"]
        ):
            raise ControllerRefusal("candidate package changed during image proof")
        for role, row in rows.items():
            if self._observe(directory, intent, role, create=False) != row:
                raise ControllerRefusal("image metadata custody changed during copying")
        proof = {
            "schema": PROOF_SCHEMA,
            "action_id": intent["action_id"],
            "candidate_image": intent["candidate_image"],
            "parent_image": intent["parent_image"],
            "intent_digest": _digest(canonical(intent)),
            "containers": rows,
            "source_inventory_digest": intent["source_inventory_digest"],
            "package_inventory": inventories,
            "native_inventory": natives,
            "package_matches_source": True,
            "native_companions_match_parent": True,
            "containers_never_started": True,
        }
        digest = install(directory / "proof.json", proof)
        return {**proof, "receipt_sha256": digest}

    def prove(
        self, action_id, candidate_image, parent_image, candidate_package_root, max_source_bytes
    ):
        """Admitted build-only creation; uncertain prior creation is never repeated."""
        intent = self._intent(
            action_id, candidate_image, parent_image, candidate_package_root, max_source_bytes
        )
        directory = self.root / action_id
        with self._ownership(directory):
            install(directory / "intent.json", intent)
            proof = self._collect(directory, intent, create=True)
            if proof is None:
                raise ControllerRefusal("original image metadata container is unavailable")
            return proof

    def inspect(
        self, action_id, candidate_image, parent_image, candidate_package_root, max_source_bytes
    ):
        """Read-only Docker recovery; may seal exact original observations only."""
        intent = self._intent(
            action_id, candidate_image, parent_image, candidate_package_root, max_source_bytes
        )
        directory = self.root / action_id
        if not (directory / "intent.json").exists():
            return None
        with self._ownership(directory):
            if json.loads((directory / "intent.json").read_bytes()) != intent:
                raise ControllerRefusal("retained image/source proof binding differs")
            return self._collect(directory, intent, create=False)
