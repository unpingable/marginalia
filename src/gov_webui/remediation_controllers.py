# SPDX-License-Identifier: Apache-2.0
"""Fixed local qualification and deployment mechanics, outside coding authority.

Descriptors are installed by the operator/controller, never decoded from model
instructions. Producer intent and exact container identity precede execution.
Recovery inspects existing effects and does not infer repeat safety from time.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import stat
from gov_webui.writer_placement import reject_captured_paths

from gov_webui.provisioning_custody import OutputCustody, OwnedEntry
from gov_webui.writer_lock import WriterLockRequired
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ControllerRefusal(RuntimeError):
    pass


def canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def tree_inventory(root: Path, *, limit: int = 64 * 1024**2) -> list[dict]:
    """Bound an ordinary source tree; Git custody is a separate observation."""
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        raise ControllerRefusal("source inventory root invalid")
    entries, total = [], 0
    for directory, names, files in os.walk(root, followlinks=False):
        names[:] = sorted(name for name in names if name != ".git")
        for name in names:
            if (Path(directory) / name).is_symlink():
                raise ControllerRefusal("source inventory directory is a link")
        for name in sorted(files):
            path = Path(directory) / name
            if path == root / ".git":
                continue
            before = path.lstat()
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise ControllerRefusal("source inventory requires ordinary unlinked files")
            total += before.st_size
            if total > limit:
                raise ControllerRefusal("source inventory exceeds admitted size")
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                with os.fdopen(fd, "rb") as handle:
                    actual = os.fstat(handle.fileno())
                    raw = handle.read(limit + 1)
                    after = os.fstat(handle.fileno())
                stable = lambda s: (
                    s.st_dev,
                    s.st_ino,
                    s.st_mode,
                    s.st_nlink,
                    s.st_uid,
                    s.st_gid,
                    s.st_size,
                    s.st_mtime_ns,
                    s.st_ctime_ns,
                )
                if (
                    stable(before) != stable(actual)
                    or stable(actual) != stable(after)
                    or stable(path.lstat()) != stable(before)
                    or len(raw) != before.st_size
                ):
                    raise ControllerRefusal("source changed while collecting inventory")
            except OSError as exc:
                raise ControllerRefusal("source inventory identity unavailable") from exc
            entries.append(
                {
                    "path": str(path.relative_to(root)),
                    "sha256": sha(raw),
                    "mode": stat.S_IMODE(before.st_mode),
                    "size": len(raw),
                }
            )
    return sorted(entries, key=lambda entry: entry["path"])


def _fact_metadata_matches(metadata, mode, links):
    return (
        stat.S_ISREG(metadata.st_mode)
        and metadata.st_nlink == links
        and metadata.st_uid == os.getuid()
        and stat.S_IMODE(metadata.st_mode) == mode
    )


def _fact_signature(metadata):
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_mode,
        metadata.st_nlink,
        metadata.st_uid,
        metadata.st_size,
        metadata.st_atime_ns,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _existing_fact(custody, path, parent, content, mode):
    custody.check()
    try:
        observed = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not _fact_metadata_matches(observed, mode, 1):
        raise ControllerRefusal("conflicting immutable controller fact")
    descriptor = os.open(
        path.name,
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOATIME,
        dir_fd=parent,
    )
    try:
        opened = os.fstat(descriptor)
        if _fact_signature(observed) != _fact_signature(opened):
            raise WriterLockRequired("controller fact identity changed during open")
        if opened.st_size != len(content) or os.pread(descriptor, len(content) + 1, 0) != content:
            raise ControllerRefusal("conflicting immutable controller fact")
        entry = OwnedEntry(custody._identity(opened), descriptor)
        custody._verify_entry(parent, path.name, entry)
        custody.check()
        os.fsync(descriptor)
        os.fsync(parent)
        custody.check()
        custody._verify_entry(parent, path.name, entry)
        current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if (
            _fact_signature(opened) != _fact_signature(os.fstat(descriptor))
            or _fact_signature(opened) != _fact_signature(current)
            or os.pread(descriptor, len(content) + 1, 0) != content
        ):
            raise WriterLockRequired("controller fact changed during inspection")
        return True
    finally:
        os.close(descriptor)


def _check_fact_stage(custody, owned, content, mode, links):
    metadata = os.fstat(owned.descriptor)
    if (
        custody._identity(metadata) != owned.identity
        or not _fact_metadata_matches(metadata, mode, links)
        or metadata.st_size != len(content)
        or os.pread(owned.descriptor, len(content) + 1, 0) != content
    ):
        raise WriterLockRequired("controller fact staging identity or content changed")


def _publish_fact(custody, path, parent, owned, content, mode):
    custody.check()
    _check_fact_stage(custody, owned, content, mode, 0)
    # Anonymous staging has no replaceable pathname or second crash-surviving alias.
    os.link(
        Path("/proc/self/fd") / str(owned.descriptor),
        path.name,
        dst_dir_fd=parent,
        follow_symlinks=True,
    )
    custody._created_files[path] = owned
    custody._verify_entry(parent, path.name, owned)
    _check_fact_stage(custody, owned, content, mode, 1)
    custody.check()


def install_bytes(path: Path, content: bytes, *, mode: int = 0o600) -> str:
    """Create an immutable external fact, or durably inspect an identical one.

    New facts require filesystem support for anonymous O_TMPFILE publication;
    there is no replaceable staging-name fallback on unsupported filesystems.
    """
    reject_captured_paths(path.parent, path)
    if mode not in {0o600, 0o700, 0o644} or not isinstance(content, bytes):
        raise ControllerRefusal("controller publication mode/content invalid")
    with OutputCustody(path.parent, (path,)) as custody:
        path, parent = custody._parent(path)
        if _existing_fact(custody, path, parent, content, mode):
            return sha(content)
        custody.check()
        descriptor = os.open(".", os.O_RDWR | os.O_TMPFILE | os.O_CLOEXEC, 0o600, dir_fd=parent)
        try:
            owned = custody._retain(descriptor)
            with os.fdopen(descriptor, "wb", closefd=False) as handle:
                custody.check()
                os.fchmod(descriptor, mode)
                handle.write(content)
                handle.flush()
                os.fsync(descriptor)
            custody.check()
            try:
                _publish_fact(custody, path, parent, owned, content, mode)
            except FileExistsError:
                if _existing_fact(custody, path, parent, content, mode):
                    return sha(content)
                raise
            os.fsync(parent)
            custody.check()
            custody._verify_entry(parent, path.name, owned)
            _check_fact_stage(custody, owned, content, mode, 1)
        finally:
            os.close(descriptor)
    return sha(content)


def install(path: Path, value: Any) -> str:
    """Exclusive durable fact installation; identical delivery is harmless."""
    return install_bytes(path, canonical(value) + b"\n")


def storage_admission(expected_bytes: int, *, destinations=(Path("/"), Path("/data"))) -> dict:
    if (
        isinstance(expected_bytes, bool)
        or not isinstance(expected_bytes, int)
        or expected_bytes < 0
    ):
        raise ControllerRefusal("invalid storage estimate")
    capacity = {}
    for root in destinations:
        stat = os.statvfs(root)
        available = stat.f_bavail * stat.f_frsize
        if available - expected_bytes < 60 * 1024**3 or stat.f_favail < 4096:
            raise ControllerRefusal("host storage reserve or inode gate would fail")
        capacity[str(root)] = {"available_bytes": available, "free_inodes": stat.f_favail}
    return capacity


@dataclass(frozen=True)
class SandboxProfile:
    """Constructed only from an exact operator-installed suite descriptor."""

    profile_id: str
    image: str
    argv: tuple[str, ...]
    timeout_seconds: int = 120
    memory_bytes: int = 536870912
    tmpfs_bytes: int = 134217728
    pids: int = 256

    def validate(self):
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", self.profile_id):
            raise ControllerRefusal("sandbox profile identity invalid")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", self.image):
            raise ControllerRefusal("sandbox image must be an exact artifact")
        if not self.argv or any(not isinstance(x, str) or "\x00" in x for x in self.argv):
            raise ControllerRefusal("sandbox command not a fixed argv")
        if any(
            type(x) is not int
            for x in (self.timeout_seconds, self.memory_bytes, self.tmpfs_bytes, self.pids)
        ):
            raise ControllerRefusal("sandbox limits must be integer values")
        if not 1 <= self.timeout_seconds <= 600 or not 32 * 1024**2 <= self.memory_bytes <= 1024**3:
            raise ControllerRefusal("sandbox runtime outside envelope")
        if not 1 <= self.tmpfs_bytes <= 256 * 1024**2 or not 16 <= self.pids <= 512:
            raise ControllerRefusal("sandbox resource bound invalid")


class DockerMechanics:
    def __init__(self, *, command_runner=subprocess.run, configuration_root: Path | None = None):
        # Test substitution is a trusted constructor dependency, never a model
        # or incident option. Production uses this one installed executable.
        self.command_runner = command_runner
        self.configuration_root = configuration_root

    def command(self, *argv: str, timeout: int = 30, check: bool = True):
        environment = {"PATH": "/usr/bin:/bin", "DOCKER_CONFIG": "/nonexistent"}
        if argv and argv[0] == "build":
            # Buildx needs CLI state even for an offline build. This path is
            # fixed controller custody, never inherited HOME/context/config.
            root = self.configuration_root
            if root is None or not root.is_absolute() or root.is_symlink():
                raise ControllerRefusal("build lacks private installed Docker CLI custody")
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            observed = root.lstat()
            if (
                not stat.S_ISDIR(observed.st_mode)
                or observed.st_uid != os.getuid()
                or stat.S_IMODE(observed.st_mode) != 0o700
                or (root / "config.json").exists()
            ):
                raise ControllerRefusal("build Docker CLI custody differs")
            environment["DOCKER_CONFIG"] = str(root)
            # The local classic builder resolves the enrolled image ID. The
            # installed Buildx treats FROM sha256:<image-id> as a registry tag.
            # Keep the exact offline parent rather than a mutable registry name.
            environment["DOCKER_BUILDKIT"] = "0"
        result = self.command_runner(
            ["/usr/bin/docker", *argv],
            capture_output=True,
            timeout=timeout,
            check=False,
            env=environment,
        )
        if check and result.returncode != 0:
            raise ControllerRefusal(
                "fixed Docker action failed; local transcript retained by producer"
            )
        return result

    def inspect(self, identity: str) -> dict | None:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", identity):
            raise ControllerRefusal("invalid fixed container identity")
        result = self.command("container", "inspect", identity, check=False)
        if result.returncode:
            return None
        rows = json.loads(result.stdout)
        if not isinstance(rows, list) or len(rows) != 1:
            raise ControllerRefusal("container identity ambiguous")
        row = rows[0]
        # Never expose environment/mount configuration with credentials.
        return {
            "id": row["Id"],
            "image": row["Image"],
            "state": row["State"],
            "labels": row.get("Config", {}).get("Labels") or {},
        }


class TrustedSandbox:
    def __init__(self, state_root: Path, profile: SandboxProfile, *, docker=None):
        reject_captured_paths(state_root)
        profile.validate()
        if not state_root.is_absolute():
            raise ControllerRefusal("sandbox state root must be absolute")
        self.root, self.profile = state_root, profile
        self.docker = docker or DockerMechanics()

    def inspect(self, action_id: str) -> dict:
        if not re.fullmatch(r"[0-9a-f]{64}", action_id):
            raise ControllerRefusal("sandbox action identity must be a digest")
        path = self.root / action_id / "intent.json"
        if not path.exists():
            return {"status": "not_started", "effect_started": False}
        intent = json.loads(path.read_bytes())
        if (
            intent.get("schema") != "marginalia.remediation-sandbox-intent/v1"
            or intent.get("action_id") != action_id
            or intent.get("image") != self.profile.image
            or canonical(intent.get("profile")) != canonical(self.profile.__dict__)
        ):
            raise ControllerRefusal("retained sandbox profile/action differs")
        for key in ("candidate_root", "runner_root", "input_root"):
            if key in intent and sha(canonical(tree_inventory(Path(intent[key])))) != intent.get(
                key + "_digest"
            ):
                raise ControllerRefusal("sandbox input/source binding changed")
        row = self.docker.inspect(intent["container_name"])
        if row is None:
            return {
                "status": "indeterminate",
                "effect_started": True,
                "diagnostic_code": "producer_identity_unavailable",
            }
        if row["image"] != intent["image"] or row["labels"].get("marginalia.action") != action_id:
            raise ControllerRefusal("sandbox producer binding differs")
        created = self.root / action_id / "created.json"
        if created.exists() and json.loads(created.read_bytes()).get("container_id") != row["id"]:
            raise ControllerRefusal("retained sandbox container identity differs")
        result = self.root / action_id / "result.json"
        if result.exists():
            value = json.loads(result.read_bytes())
            if row["id"] != value["container_id"] or row["state"]["Running"]:
                raise ControllerRefusal("terminal sandbox receipt differs from live producer")
            if value["exit_code"] != row["state"].get("ExitCode"):
                raise ControllerRefusal("terminal sandbox exit differs")
            return {**value, "receipt_sha256": sha(result.read_bytes())}
        state = row["state"]
        started, finished = state.get("StartedAt"), state.get("FinishedAt")
        start_intent = self.root / action_id / "start-intent.json"
        if (
            not state["Running"]
            and state.get("Status") == "exited"
            and isinstance(started, str)
            and not started.startswith("0001-")
            and isinstance(finished, str)
            and not finished.startswith("0001-")
            and type(state.get("ExitCode")) is int
            and state.get("OOMKilled") is False
            and start_intent.exists()
            and json.loads(start_intent.read_bytes()).get("container_id") == row["id"]
        ):
            # Read-only effect reconciliation; no replacement execution.
            logs = self.docker.command("logs", row["id"], check=False)
            timeout = (self.root / action_id / "deadline-intent.json").exists() or state[
                "ExitCode"
            ] in {124, 137}
            install(
                self.root / action_id / "output.json",
                {
                    "stdout_hex": logs.stdout[:1048576].hex(),
                    "stderr_hex": logs.stderr[:1048576].hex(),
                    "stdout_sha256": sha(logs.stdout),
                    "stderr_sha256": sha(logs.stderr),
                    "truncated": len(logs.stdout) > 1048576 or len(logs.stderr) > 1048576,
                },
            )
            value = {
                "schema": "marginalia.remediation-sandbox-result/v1",
                "action_id": action_id,
                "container_id": row["id"],
                "image": self.profile.image,
                "status": "passed" if state["ExitCode"] == 0 and not timeout else "failed",
                "passed": state["ExitCode"] == 0 and not timeout,
                "exit_code": state["ExitCode"],
                "timeout": timeout,
                "effect_started": True,
                "recovered_after_completion": True,
                "stdout_sha256": sha(logs.stdout),
                "stderr_sha256": sha(logs.stderr),
            }
            digest = install(result, value)
            return {**value, "receipt_sha256": digest}
        return {
            "status": "running" if state["Running"] else "indeterminate",
            "container_id": row["id"],
            "effect_started": True,
        }

    def run(
        self, action_id: str, *, candidate_root: Path, runner_root: Path, input_root: Path
    ) -> dict:
        if not re.fullmatch(r"[0-9a-f]{64}", action_id):
            raise ControllerRefusal("sandbox action identity must be a digest")
        for path in (candidate_root, runner_root, input_root):
            if not path.is_absolute() or not path.is_dir() or path.is_symlink():
                raise ControllerRefusal("sandbox mount must be an admitted ordinary directory")
            if "," in str(path) or "\n" in str(path):
                raise ControllerRefusal("sandbox pathname cannot alter mount syntax")
        directory = self.root / action_id
        if (directory / "intent.json").exists():
            # Recovery never creates/starts a replacement producer. A terminal
            # exact receipt may be accepted; other states remain reconcilable.
            return self.inspect(action_id)
        storage_admission(self.profile.tmpfs_bytes)
        name = "marginalia-remediation-test-" + action_id[:24]
        intent = {
            "schema": "marginalia.remediation-sandbox-intent/v1",
            "action_id": action_id,
            "container_name": name,
            "image": self.profile.image,
            "profile": self.profile.__dict__,
            "candidate_root": str(candidate_root),
            "runner_root": str(runner_root),
            "input_root": str(input_root),
        }
        for key in ("candidate_root", "runner_root", "input_root"):
            intent[key + "_digest"] = sha(canonical(tree_inventory(Path(intent[key]))))
        install(directory / "intent.json", intent)
        created = self.docker.command(
            "create",
            "--name",
            name,
            "--label",
            "marginalia.action=" + action_id,
            "--network",
            "none",
            "--read-only",
            "--user",
            "1000:1000",
            "--cap-drop",
            "ALL",
            "--log-driver",
            "local",
            "--log-opt",
            "max-size=1m",
            "--log-opt",
            "max-file=1",
            "--log-opt",
            "compress=false",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            str(self.profile.pids),
            "--memory",
            str(self.profile.memory_bytes),
            "--memory-swap",
            str(self.profile.memory_bytes),
            "--cpus",
            "2",
            "--tmpfs",
            f"/tmp:rw,exec,nosuid,nodev,size={self.profile.tmpfs_bytes},mode=1777",
            "--mount",
            f"type=bind,src={candidate_root},dst=/candidate,readonly",
            "--mount",
            f"type=bind,src={runner_root},dst=/runner,readonly",
            "--mount",
            f"type=bind,src={input_root},dst=/input,readonly",
            "--env",
            "HOME=/tmp",
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
            "--env",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
            "--entrypoint",
            "/usr/bin/timeout",
            self.profile.image,
            "--signal=TERM",
            "--kill-after=2s",
            str(self.profile.timeout_seconds) + "s",
            *self.profile.argv,
        )
        identity = created.stdout.decode().strip()
        if not re.fullmatch(r"[0-9a-f]{64}", identity):
            raise ControllerRefusal("Docker omitted exact producer identity")
        install(directory / "created.json", {"container_id": identity})
        install(directory / "start-intent.json", {"container_id": identity})
        self.docker.command("start", identity)
        timeout = False
        try:
            waited = self.docker.command("wait", identity, timeout=self.profile.timeout_seconds)
            exit_code = int(waited.stdout)
            timeout = exit_code in {124, 137}
        except subprocess.TimeoutExpired:
            timeout = True
            install(directory / "deadline-intent.json", {"container_id": identity})
            self.docker.command("kill", identity, check=False)
            waited = self.docker.command("wait", identity, timeout=30)
            exit_code = int(waited.stdout)
        logs = self.docker.command("logs", identity, check=False)
        # Logs remain in private local custody. Only digests/case codes are
        # returned to a remote coding agent, regardless of test content.
        install(
            directory / "output.json",
            {
                "stdout_hex": logs.stdout[:1048576].hex(),
                "stderr_hex": logs.stderr[:1048576].hex(),
                "stdout_sha256": sha(logs.stdout),
                "stderr_sha256": sha(logs.stderr),
                "truncated": len(logs.stdout) > 1048576 or len(logs.stderr) > 1048576,
            },
        )
        observed = self.docker.inspect(identity)
        if not observed or observed["state"]["Running"] or observed["image"] != self.profile.image:
            raise ControllerRefusal("sandbox terminality/identity not established")
        for key in ("candidate_root", "runner_root", "input_root"):
            if sha(canonical(tree_inventory(Path(intent[key])))) != intent[key + "_digest"]:
                raise ControllerRefusal("sandbox input/source changed during qualification")
        value = {
            "schema": "marginalia.remediation-sandbox-result/v1",
            "action_id": action_id,
            "container_id": identity,
            "image": self.profile.image,
            "status": "passed" if exit_code == 0 and not timeout else "failed",
            "passed": exit_code == 0 and not timeout,
            "exit_code": exit_code,
            "timeout": timeout,
            "effect_started": True,
            "stdout_sha256": sha(logs.stdout),
            "stderr_sha256": sha(logs.stderr),
        }
        receipt_sha = install(directory / "result.json", value)
        return {**value, "receipt_sha256": receipt_sha}


def inspect_clean_commit(root: Path, expected_revision: str | None = None) -> dict:
    """Agent cannot choose Git arguments or deployment from a dirty tree."""
    if not root.is_absolute() or root.is_symlink():
        raise ControllerRefusal("source checkout is not admitted")

    def git(*args):
        result = subprocess.run(
            ["/usr/bin/git", "-C", str(root), *args],
            capture_output=True,
            timeout=30,
            check=True,
            env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1"},
        )
        return result.stdout.decode().strip()

    revision = git("rev-parse", "HEAD")
    if not re.fullmatch(r"[0-9a-f]{40}", revision) or git("status", "--porcelain"):
        raise ControllerRefusal("deployment source is dirty or uncommitted")
    if expected_revision is not None and revision != expected_revision:
        raise ControllerRefusal("deployment source revision differs")
    return {"source_revision": revision, "tree": git("rev-parse", "HEAD^{tree}")}


class DeploymentController:
    """Trusted fixed-target adapter interface; test substitution is operator-only.

    The adapter owns deployment commands, readiness and safe history probes. A
    model receives no callback/target/argv selector. The exact target/profile and
    receipts are bound by the separate C1 executor before this controller runs.
    """

    def __init__(
        self,
        state_root: Path,
        *,
        inspect_target,
        deploy_artifact,
        verify_artifact,
        rollback_artifact,
    ):
        reject_captured_paths(state_root)
        self.root = state_root
        self.inspect_target = inspect_target
        self.deploy_artifact = deploy_artifact
        self.verify_artifact = verify_artifact
        self.rollback_artifact = rollback_artifact

    def deploy(
        self,
        action_id: str,
        *,
        candidate_image: str,
        predecessor_image: str,
        source_revision: str,
        qualification: dict,
        rollback: dict,
    ) -> dict:
        if not re.fullmatch(r"[0-9a-f]{64}", action_id):
            raise ControllerRefusal("deployment action identity invalid")
        if not all(
            re.fullmatch(r"sha256:[0-9a-f]{64}", x) for x in (candidate_image, predecessor_image)
        ):
            raise ControllerRefusal("deployment images must be exact identities")
        if not re.fullmatch(r"[0-9a-f]{40}", source_revision):
            raise ControllerRefusal("deployment source identity unknown")
        if qualification.get("passed") is not True or rollback.get("verified") is not True:
            raise ControllerRefusal("qualification or verified rollback missing")
        directory = self.root / action_id
        existing = directory / "result.json"
        if existing.exists():
            return json.loads(existing.read_bytes())
        if (directory / "intent.json").exists():
            return {
                "status": "indeterminate",
                "diagnostic_code": "deployment_requires_reconciliation",
            }
        before = self.inspect_target()
        if before.get("image") != predecessor_image or before.get("ready") is not True:
            raise ControllerRefusal("intended target/predecessor differs or unavailable")
        intent = {
            "schema": "marginalia.remediation-deployment-intent/v1",
            "action_id": action_id,
            "candidate_image": candidate_image,
            "predecessor_image": predecessor_image,
            "source_revision": source_revision,
            "qualification_sha256": sha(canonical(qualification)),
            "rollback_sha256": sha(canonical(rollback)),
        }
        install(directory / "intent.json", intent)
        self.deploy_artifact(candidate_image, source_revision)
        deployed = self.inspect_target()
        install(directory / "deployed-observation.json", deployed)
        value = {
            "status": "DEPLOYED" if deployed.get("image") == candidate_image else "INDETERMINATE",
            "image": candidate_image,
            "source_revision": source_revision,
            "predecessor_image": predecessor_image,
        }
        install(existing, value)
        return value

    def verify(self, action_id: str, *, candidate_image: str, source_revision: str) -> dict:
        # The separate verify action admits the fixed safe live reproduction and
        # unrelated-session smoke. Deployment alone never marks a repair fixed.
        directory = self.root / action_id
        existing = directory / "result.json"
        if existing.exists():
            return json.loads(existing.read_bytes())
        if (directory / "intent.json").exists():
            return {
                "status": "INDETERMINATE",
                "diagnostic_code": "verification_requires_reconciliation",
            }
        install(
            directory / "intent.json",
            {"image": candidate_image, "source_revision": source_revision},
        )
        verified = self.verify_artifact(candidate_image, source_revision)
        required = {
            "identity_matches",
            "ready",
            "reproducer_passed",
            "unrelated_project_passed",
            "history_preserved",
            "input_preserved",
        }
        passed = all(verified.get(key) is True for key in required)
        pending = (
            verified.get("execution_terminal") is False
            or verified.get("verification_complete") is False
            and verified.get("execution_terminal") is not True
        )
        value = {
            "status": "INDETERMINATE"
            if pending
            else "REPAIRED_AND_VERIFIED"
            if passed
            else "REPAIR_FAILED",
            "image": candidate_image,
            "source_revision": source_revision,
            "verification": verified,
        }
        install(existing, value)
        return value

    def rollback(
        self,
        action_id: str,
        *,
        candidate_image: str,
        predecessor_image: str,
        failed_verification: dict,
    ) -> dict:
        # A distinct C1-authorized rollback occurrence supplies these exact
        # bindings. A verify failure is evidence, not an ambient deployment grant.
        directory = self.root / action_id
        existing = directory / "result.json"
        if existing.exists():
            return json.loads(existing.read_bytes())
        if (
            failed_verification.get("status") != "REPAIR_FAILED"
            or failed_verification.get("image") != candidate_image
        ):
            raise ControllerRefusal("rollback lacks exact failed verification")
        current = self.inspect_target()
        if current.get("image") != candidate_image:
            raise ControllerRefusal("rollback target no longer the failed candidate")
        if (directory / "intent.json").exists():
            return {
                "status": "INDETERMINATE",
                "diagnostic_code": "rollback_requires_reconciliation",
            }
        install(
            directory / "intent.json", {"image": predecessor_image, "failed_image": candidate_image}
        )
        self.rollback_artifact(predecessor_image)
        restored = self.inspect_target()
        rollback_verified = (
            restored.get("image") == predecessor_image and restored.get("ready") is True
        )
        value = {
            "status": "DEPLOYMENT_FAILED_ROLLED_BACK" if rollback_verified else "INDETERMINATE",
            "image": candidate_image,
            "rollback_image": predecessor_image,
            "rollback_verified": rollback_verified,
        }
        install(existing, value)
        return value
