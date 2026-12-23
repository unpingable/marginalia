"""Original private-PID-namespace retirement observations, read-only.

The operator binds the runtime correspondence and full selected service profile.
This proves retirement of processes in that original namespace, including setsid
children. It does not observe physical cgroup emptiness, upstream cancellation,
independent Docker work or a newly admitted caller. No mutation command exists.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import hashlib
import re
import subprocess

from gov_webui.remediation_fence import FenceRefusal, _canonical, _digest, _hash

_HEX = re.compile(r"[0-9a-f]{64}\Z")
_ROLES = {"web", "synthetic", "generation", "provider", "backup"}
_PROFILE_FIELDS = {
    "pid_mode",
    "privileged",
    "cap_add",
    "devices",
    "mounts",
    "runtime",
    "ipc_mode",
    "security_opt",
    "userns_mode",
    "cgroupns_mode",
    "entrypoint",
    "command",
    "user",
    "readonly_rootfs",
}
_CAPTURE_FIELDS = {
    "schema",
    "role",
    "container_id",
    "image",
    "source_revision",
    "original_started_at",
    "runtime_profile_sha256",
    "runtime_correspondence_sha256",
    "caller_and_owner_fence_sha256",
    "observation_sha256",
}
_RECEIPT_FIELDS = _CAPTURE_FIELDS | {
    "finished_at",
    "original_stop_intent_sha256",
    "native_die_event_sha256",
    "restart_count_before",
    "restart_count_after",
    "owned_processes_retired",
    "proof_kind",
    "physical_cgroup_empty_observed",
    "native_die_event",
}


def _utc(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?Z", value
    ):
        raise FenceRefusal("native task timestamp invalid")
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise FenceRefusal("native task timestamp invalid") from exc
    if t.year < 2000:
        raise FenceRefusal("native task has no original start/finish")
    return t


def _profile(value):
    if not isinstance(value, dict) or set(value) != _PROFILE_FIELDS:
        raise FenceRefusal("native profile projection is not closed")
    if (
        value["pid_mode"] != ""
        or value["privileged"] is not False
        or value["cap_add"]
        or value["devices"]
    ):
        raise FenceRefusal("native service is outside private namespace correspondence")
    if value["ipc_mode"] in {"host"} or str(value["userns_mode"]).startswith("host"):
        raise FenceRefusal("native service shares a host namespace")
    if not isinstance(value["mounts"], list):
        raise FenceRefusal("native mounts invalid")
    for mount in value["mounts"]:
        if (
            not isinstance(mount, dict)
            or not isinstance(mount.get("Destination"), str)
            or not isinstance(mount.get("Source"), str)
        ):
            raise FenceRefusal("native mount projection invalid")
        paths = (mount["Destination"], mount["Source"])
        if any(
            p in {"/", "/proc", "/sys", "/run", "/var/run"}
            or "docker.sock" in p
            or "containerd.sock" in p
            or p.startswith(("/proc/", "/sys/"))
            for p in paths
        ):
            raise FenceRefusal("native profile admits independent host/runtime control")
    return value


@dataclass(frozen=True)
class NamespaceStoppedContainer:
    role: str
    container_id: str
    image: str
    receipt: dict

    def validate(self):
        r = self.receipt
        if (
            not isinstance(r, dict)
            or set(r) != _RECEIPT_FIELDS
            or r["schema"] != "marginalia.private-pid-namespace-retirement/v1"
        ):
            raise FenceRefusal("native retirement receipt has unknown/missing fields")
        if (
            self.role not in _ROLES
            or not isinstance(self.container_id, str)
            or not _HEX.fullmatch(self.container_id)
        ):
            raise FenceRefusal("native original role/container invalid")
        _digest(self.image)
        if (r["role"], r["container_id"], r["image"]) != (
            self.role,
            self.container_id,
            self.image,
        ):
            raise FenceRefusal("native retirement receipt is for another original generation")
        if not isinstance(r["source_revision"], str) or not re.fullmatch(
            r"[0-9a-f]{40}", r["source_revision"]
        ):
            raise FenceRefusal("native original source invalid")
        for k in (
            "runtime_profile_sha256",
            "runtime_correspondence_sha256",
            "caller_and_owner_fence_sha256",
            "observation_sha256",
            "original_stop_intent_sha256",
            "native_die_event_sha256",
        ):
            _digest(r[k])
        if (
            _utc(r["finished_at"]) <= _utc(r["original_started_at"])
            or type(r["restart_count_before"]) is not int
            or r["restart_count_before"] != 0
            or type(r["restart_count_after"]) is not int
            or r["restart_count_after"] != 0
            or r["owned_processes_retired"] is not True
            or r["physical_cgroup_empty_observed"] is not False
            or r["proof_kind"] != "qualified_private_pid_namespace_init_reaped"
        ):
            raise FenceRefusal("original namespace retirement is unproved")
        event = r["native_die_event"]
        if (
            not isinstance(event, dict)
            or set(event) != {"type", "action", "id", "timeNano", "exitCode"}
            or event["type"] != "container"
            or event["action"] != "die"
            or event["id"] != self.container_id
            or type(event["timeNano"]) is not int
            or not int(_utc(r["original_started_at"]).timestamp() * 1e9)
            < event["timeNano"]
            <= int(_utc(r["finished_at"]).timestamp() * 1e9) + 1_000_000_000
            or not isinstance(event["exitCode"], str)
            or not re.fullmatch(r"[0-9]{1,3}", event["exitCode"])
            or _hash(event) != r["native_die_event_sha256"]
        ):
            raise FenceRefusal("native original die custody is invalid")
        return self


class NativeRetirementInspector:
    """Fixed Docker read-only boundary; operator supplied hashes are pinned inputs."""

    def __init__(self, *, runtime_correspondence_sha256, observe=None):
        self.runtime_correspondence_sha256 = _digest(runtime_correspondence_sha256)
        self.observe = observe or self._observe

    @staticmethod
    def _observe(*args):
        if not args or args[0] not in {"inspect", "events", "version"}:
            raise FenceRefusal("retirement inspector is read-only")
        try:
            result = subprocess.run(
                ["/usr/bin/docker", *args],
                capture_output=True,
                check=False,
                timeout=15,
                env={
                    "PATH": "/usr/bin:/bin",
                    "DOCKER_HOST": "unix:///var/run/docker.sock",
                },
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise FenceRefusal("native retirement observation did not settle") from exc
        if result.returncode or len(result.stdout) > 65536:
            raise FenceRefusal("native retirement observation refused or exceeded bound")
        return result.stdout

    def _runtime(self):
        try:
            runtime = json.loads(self.observe("version", "--format", "{{json .Server}}"))
        except (TypeError, ValueError) as exc:
            raise FenceRefusal("native runtime correspondence unavailable") from exc
        if not isinstance(runtime, dict) or _hash(runtime) != self.runtime_correspondence_sha256:
            raise FenceRefusal("native runtime differs from qualified correspondence")

    def _observation(self, cid):
        if not isinstance(cid, str) or not _HEX.fullmatch(cid):
            raise FenceRefusal("original container must be exact ID")
        # Deliberately exclude Config.Env, labels and credentials from observation.
        fmt = '{"id":{{json .Id}},"image":{{json .Image}},"state":{{json .State}},"restart_count":{{json .RestartCount}},"restart_policy":{{json .HostConfig.RestartPolicy}},"profile":{"pid_mode":{{json .HostConfig.PidMode}},"privileged":{{json .HostConfig.Privileged}},"cap_add":{{json .HostConfig.CapAdd}},"devices":{{json .HostConfig.Devices}},"mounts":{{json .Mounts}},"runtime":{{json .HostConfig.Runtime}},"ipc_mode":{{json .HostConfig.IpcMode}},"security_opt":{{json .HostConfig.SecurityOpt}},"userns_mode":{{json .HostConfig.UsernsMode}},"cgroupns_mode":{{json .HostConfig.CgroupnsMode}},"entrypoint":{{json .Config.Entrypoint}},"command":{{json .Config.Cmd}},"user":{{json .Config.User}},"readonly_rootfs":{{json .HostConfig.ReadonlyRootfs}}}}'
        try:
            row = json.loads(self.observe("inspect", "--format", fmt, cid))
        except (ValueError, TypeError) as exc:
            raise FenceRefusal("native inspection encoding invalid") from exc
        if (
            not isinstance(row, dict)
            or set(row) != {"id", "image", "state", "restart_count", "restart_policy", "profile"}
            or row["id"] != cid
        ):
            raise FenceRefusal("native inspection original identity differs")
        _digest(row["image"])
        _profile(row["profile"])
        return row

    def inspect_live(self, cid, *, restart):
        """Observe a new running generation, never assert its retirement."""
        if restart not in {"no", "unless-stopped", "always", "on-failure"}:
            raise FenceRefusal("installed restart policy invalid")
        self._runtime()
        row = self._observation(cid)
        policy = row["restart_policy"]
        state = row["state"]
        if (
            not isinstance(policy, dict)
            or policy.get("Name") not in ({"", "no"} if restart == "no" else {restart})
            or policy.get("MaximumRetryCount") != 0
            or type(row["restart_count"]) is not int
            or row["restart_count"] != 0
            or not isinstance(state, dict)
            or state.get("Running") is not True
            or state.get("Status") != "running"
            or type(state.get("Pid")) is not int
            or state["Pid"] <= 0
            or state.get("Paused") is not False
            or state.get("Restarting") is not False
            or state.get("Dead") is True
            or state.get("OOMKilled") is True
        ):
            raise FenceRefusal("resulting service is not the original healthy running generation")
        row["profile"]["mounts"] = sorted(row["profile"]["mounts"], key=_canonical)
        return row

    def _inspect(self, cid):
        row = self._observation(cid)
        policy = row["restart_policy"]
        if (
            not isinstance(policy, dict)
            or policy.get("Name") not in {"", "no"}
            or policy.get("MaximumRetryCount") != 0
            or type(row["restart_count"]) is not int
            or row["restart_count"] != 0
        ):
            raise FenceRefusal("original restart admission is not fenced")
        state = row["state"]
        if (
            not isinstance(state, dict)
            or state.get("Paused") is not False
            or state.get("Restarting") is not False
            or state.get("Dead") is True
            or state.get("OOMKilled") is True
        ):
            raise FenceRefusal("original native task state ambiguous")
        return row

    def capture_original(
        self,
        *,
        role,
        container_id,
        image,
        source_revision,
        runtime_profile_sha256,
        caller_and_owner_fence_sha256,
    ):
        if role not in _ROLES or not re.fullmatch(r"[0-9a-f]{40}", source_revision):
            raise FenceRefusal("original role/source invalid")
        self._runtime()
        row = self._inspect(container_id)
        if (
            row["image"] != image
            or row["state"].get("Running") is not True
            or type(row["state"].get("Pid")) is not int
            or row["state"]["Pid"] <= 0
        ):
            raise FenceRefusal("original generation is not running")
        _utc(row["state"].get("StartedAt"))
        _digest(image)
        if _hash(row["profile"]) != _digest(runtime_profile_sha256):
            raise FenceRefusal("original selected runtime profile differs")
        _digest(caller_and_owner_fence_sha256)
        return {
            "schema": "marginalia.private-pid-namespace-retirement/v1",
            "role": role,
            "container_id": container_id,
            "image": image,
            "source_revision": source_revision,
            "original_started_at": row["state"]["StartedAt"],
            "runtime_profile_sha256": runtime_profile_sha256,
            "runtime_correspondence_sha256": self.runtime_correspondence_sha256,
            "caller_and_owner_fence_sha256": caller_and_owner_fence_sha256,
            "observation_sha256": _hash(row),
        }

    def inspect_original_stop(
        self, capture, *, original_stop_intent_sha256, caller_and_owner_fence_sha256
    ):
        if not isinstance(capture, dict) or set(capture) != _CAPTURE_FIELDS:
            raise FenceRefusal("original native capture incomplete")
        if capture[
            "runtime_correspondence_sha256"
        ] != self.runtime_correspondence_sha256 or capture[
            "caller_and_owner_fence_sha256"
        ] != _digest(caller_and_owner_fence_sha256):
            raise FenceRefusal("original runtime/caller authority changed")
        _digest(original_stop_intent_sha256)
        self._runtime()
        row = self._inspect(capture["container_id"])
        st = row["state"]
        if (
            row["image"] != capture["image"]
            or st.get("StartedAt") != capture["original_started_at"]
            or _hash(row["profile"]) != capture["runtime_profile_sha256"]
            or st.get("Running") is not False
            or st.get("Status") != "exited"
            or type(st.get("Pid")) is not int
            or st["Pid"] != 0
            or _utc(st.get("FinishedAt")) <= _utc(st["StartedAt"])
        ):
            raise FenceRefusal("original native generation is not retired")
        finish = _utc(st["FinishedAt"])
        raw = self.observe(
            "events",
            "--since",
            capture["original_started_at"],
            "--until",
            datetime.now(timezone.utc).isoformat(),
            "--filter",
            "container=" + capture["container_id"],
            "--filter",
            "event=die",
            "--format",
            "{{json .}}",
        )
        try:
            events = [json.loads(x) for x in raw.splitlines() if x]
        except (ValueError, TypeError) as exc:
            raise FenceRefusal("native original die event invalid") from exc
        if len(events) != 1:
            raise FenceRefusal("native original die event missing or ambiguous")
        event = events[0]
        actor = event.get("Actor", {})
        if (
            event.get("Type") != "container"
            or event.get("Action") != "die"
            or actor.get("ID") != capture["container_id"]
            or type(event.get("timeNano")) is not int
            or not int(_utc(st["StartedAt"]).timestamp() * 1e9)
            < event["timeNano"]
            <= int(finish.timestamp() * 1e9) + 1_000_000_000
        ):
            raise FenceRefusal("native die event is for another generation")
        selected = {
            "type": event["Type"],
            "action": event["Action"],
            "id": actor["ID"],
            "timeNano": event["timeNano"],
            "exitCode": actor.get("Attributes", {}).get("exitCode"),
        }
        if selected["exitCode"] != str(st.get("ExitCode")):
            raise FenceRefusal("native original exit observations differ")
        receipt = {
            **capture,
            "finished_at": st["FinishedAt"],
            "original_stop_intent_sha256": original_stop_intent_sha256,
            "native_die_event_sha256": _hash(selected),
            "restart_count_before": 0,
            "restart_count_after": 0,
            "owned_processes_retired": True,
            "proof_kind": "qualified_private_pid_namespace_init_reaped",
            "physical_cgroup_empty_observed": False,
            "native_die_event": selected,
        }
        return NamespaceStoppedContainer(
            capture["role"], capture["container_id"], capture["image"], receipt
        ).validate()


def worker_configuration_boundary(config):
    """Static enrollment excludes the two digests that depend on the target.

    The complete configuration digest is checked separately against the current
    native job admission. Excluding these derived fields here makes enrollment
    constructible without relaxing the current action's full byte binding.
    """
    for field in ("policy_digest", "pipeline_profile_digest"):
        _digest(config.get(field))
    return _hash(
        {k: v for k, v in config.items() if k not in {"policy_digest", "pipeline_profile_digest"}}
    )


def inspect_installed_worker(descriptor, *, process=None, locks=None, exact=None):
    """Bind original ancestor and held cycle lock, never a lease/death guess.

    The immutable operator descriptor admits only this worker/config/state root.
    Other independently enrolled driver/credential custodians are outside this
    installation and invalidate its caller roster. setsid does not drop ancestry.
    """
    import os
    import stat
    from pathlib import Path

    fields = {
        "schema",
        "worker_argv",
        "worker_config",
        "worker_state_root",
        "registry_path",
        "provider_public_files",
    }
    if (
        not isinstance(descriptor, dict)
        or set(descriptor) != fields
        or descriptor["schema"] != "marginalia.household-worker-admission/v2"
    ):
        raise FenceRefusal("installed worker admission is incomplete")
    argv = descriptor["worker_argv"]
    if (
        not isinstance(argv, list)
        or not argv
        or any(not isinstance(x, str) or not x or "\x00" in x for x in argv)
        or len(argv) > 12
    ):
        raise FenceRefusal("installed worker command binding invalid")
    if exact is None:
        from gov_webui.remediation_target import _exact

        exact = _exact
    for field in ("worker_config",):
        d = descriptor[field]
        if not isinstance(d, dict) or set(d) != {"path", "boundary_sha256"}:
            raise FenceRefusal("installed worker config descriptor invalid")
        _digest(d["boundary_sha256"])
    raw = exact(descriptor["worker_config"]["path"])
    config = json.loads(raw)
    if (
        config.get("state_root") != descriptor["worker_state_root"]
        or config.get("registry") != descriptor["registry_path"]
        or worker_configuration_boundary(config) != descriptor["worker_config"]["boundary_sha256"]
    ):
        raise FenceRefusal("installed worker state/policy/config differs")
    if argv[-2:] != ["--config", descriptor["worker_config"]["path"]] or not (
        ("gov_webui.remediation_worker" in argv and "serve" in argv)
        or Path(argv[0]).name == "marginalia-remediation-worker"
        and "serve" in argv
    ):
        raise FenceRefusal("installed command is not the fixed worker")
    public = descriptor["provider_public_files"]
    if not isinstance(public, list) or not 2 <= len(public) <= 3:
        raise FenceRefusal("public provider policy correspondence missing")
    public_hashes = []
    public_bytes = {}
    for d in public:
        if (
            not isinstance(d, dict)
            or set(d) != {"path", "sha256", "kind"}
            or d["kind"] not in {"daemon-policy", "client-policy", "public-identities"}
            or Path(d["path"]).suffix not in {".toml", ".json"}
        ):
            raise FenceRefusal("provider descriptor must be public policy/identity metadata")
        public_hashes.append((d["kind"], _digest(d["sha256"])))
        public_bytes[d["kind"]] = exact(d["path"], d["sha256"])
    if not {"daemon-policy", "client-policy"}.issubset({k for k, d in public_hashes}) or len(
        {k for k, d in public_hashes}
    ) != len(public_hashes):
        raise FenceRefusal("provider public policy set is not complete")
    import tomllib

    try:
        daemon = tomllib.loads(public_bytes["daemon-policy"].decode())
        client = tomllib.loads(public_bytes["client-policy"].decode())
        peer = daemon["caller_peer"]["rpc_key"]
        signing = client["rpc_signing_identity"]
        native = daemon["rpc_signing_identity"]
        server = client["providerd_peer"]["rpc_key"]
        identity_fields = ("principal", "key_id", "public_key")
        if (
            daemon["schema"] != "ag.config.providerd.v2"
            or client["schema"] != "ag.config.providerctl.v1"
            or any(not isinstance(peer.get(k), str) or not peer[k] for k in identity_fields)
            or any(peer[k] != signing[k] or native[k] != server[k] for k in identity_fields)
            or daemon["caller_peer"]["stable_principal_root"] != peer["principal"]
            or client["providerd_socket"] != daemon["socket"]
        ):
            raise FenceRefusal("public provider caller correspondence differs")
        if "public-identities" in public_bytes:
            ids = json.loads(public_bytes["public-identities"])
            if ids["schema"] != "marginalia.ag-ng-provider-identities/v1" or any(
                ids["providerctl"][k] != peer[k] or ids["providerd"][k] != native[k]
                for k in identity_fields
            ):
                raise FenceRefusal("public identity metadata differs")
    except (KeyError, TypeError, ValueError) as exc:
        raise FenceRefusal("public provider policy correspondence malformed") from exc

    def native_process(pid):
        # Content-free fixed /proc metadata; no env or unrelated file content.
        p = Path("/proc") / str(pid)
        first = (p / "stat").read_text()
        suffix = first[first.rindex(")") + 2 :].split()
        cmd = (p / "cmdline").read_bytes()
        if len(cmd) > 32768:
            raise FenceRefusal("worker command exceeds bound")
        second = (p / "stat").read_text()
        if first != second:
            # CPU counters can change; compare original identity, not counters.
            t = second[second.rindex(")") + 2 :].split()
            if suffix[19] != t[19] or suffix[1] != t[1]:
                raise FenceRefusal("worker original ancestry changed")
        return {
            "pid": pid,
            "parent": int(suffix[1]),
            "start_ticks": int(suffix[19]),
            "pid_namespace_inode": (p / "ns/pid").stat().st_ino,
            "argv": [x.decode() for x in cmd.rstrip(b"\0").split(b"\0")],
        }

    process = process or native_process
    current = os.getpid()
    namespace = os.stat("/proc/self/ns/pid").st_ino
    visited = set()
    original = None
    for _ in range(32):
        if current <= 1 or current in visited:
            break
        visited.add(current)
        row = process(current)
        if (
            row["pid"] != current
            or row["pid_namespace_inode"] != namespace
            or type(row["start_ticks"]) is not int
            or row["start_ticks"] <= 0
        ):
            raise FenceRefusal("original worker ancestry correspondence missing")
        if row["argv"] == argv:
            original = row
            break
        current = row["parent"]
    if original is None:
        raise FenceRefusal("no installed original worker in executor ancestry")
    lockpath = Path(descriptor["worker_state_root"]) / ".worker.lock"
    info = lockpath.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        raise FenceRefusal("installed cycle lock identity invalid")
    held = (locks if locks is not None else Path("/proc/locks").read_text()).splitlines()
    identity = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
    matches = [line.split() for line in held if " FLOCK " in line and " WRITE " in line]
    if not any(
        len(x) >= 8 and x[4] == str(original["pid"]) and x[5] == identity and x[6:] == ["0", "EOF"]
        for x in matches
    ):
        raise FenceRefusal("original worker does not retain exclusive cycle authority")
    if process(original["pid"]) != original:
        raise FenceRefusal("original worker identity changed during admission")
    return {
        "schema": "marginalia.household-worker-admission-proof/v1",
        "worker": {k: original[k] for k in ("pid", "start_ticks", "pid_namespace_inode")},
        "config_sha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
        "policy_digest": config["policy_digest"],
        "registry_path": descriptor["registry_path"],
        "cycle_lock_inode": info.st_ino,
        "cycle_lock_device": info.st_dev,
        "provider_public_files": public_hashes,
        "provider_caller_identity_sha256": _hash({k: peer[k] for k in identity_fields}),
        "admission_sha256": _hash(descriptor),
    }
