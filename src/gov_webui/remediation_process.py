# SPDX-License-Identifier: Apache-2.0
"""Local executor/group closure, separate from provider and sandbox custody.

The caller records this before effects in trusted append-only action custody. The
record digest detects mutation; it does not authenticate a caller. A negative
observation never authorizes an effect or replay.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from gov_webui.generation_boundaries import canonical
from gov_webui.remediation_boundaries import PLAN_SCHEMA, RemediationRefusal, require_digest

EXECUTION_SCHEMA = "marginalia.remediation-execution-owner/v1"
RUNTIME_SCHEMA = "marginalia.remediation-runtime-owner/v1"
_DISPATCH_FIELDS = {"attempt", "marker", "work_schema", "work", "subject", "scope"}
_IDENTITY_FIELDS = {"pid", "start_ticks", "pgid", "session_id"}
_RECORD_FIELDS = {
    "schema",
    "plan_identity",
    "dispatch",
    "boot_id",
    "pid_namespace_inode",
    "owner",
    "leader",
    "runtime_container",
    "record_digest",
}


def _positive(value: Any) -> bool:
    return type(value) is int and value > 0


def _boot_id() -> str:
    return str(uuid.UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip()))


def _namespace() -> int:
    return os.stat("/proc/self/ns/pid").st_ino


def _identity(pid: int) -> dict[str, int] | None:
    # comm may contain spaces and ')' characters; numeric fields follow its last ')'.
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return None
    suffix = raw[raw.rindex(")") + 2 :].split()
    if int(raw.split("(", 1)[0].strip()) != pid:
        raise RemediationRefusal("process identity is inconsistent")
    result = {
        "pid": pid,
        "start_ticks": int(suffix[19]),
        "pgid": int(suffix[2]),
        "session_id": int(suffix[3]),
    }
    if not all(_positive(value) for value in result.values()):
        raise RemediationRefusal("invalid process identity")
    return result


def _dispatch(value: Any, plan_identity: str) -> dict[str, str]:
    if hasattr(value, "canonical_value"):
        value = value.canonical_value()
    if not isinstance(value, dict) or set(value) != _DISPATCH_FIELDS:
        raise RemediationRefusal("execution dispatch shape differs")
    for key in _DISPATCH_FIELDS - {"work_schema"}:
        require_digest(value[key], key)
    if value["work_schema"] != PLAN_SCHEMA or value["work"] != plan_identity:
        raise RemediationRefusal("execution dispatch work binding differs")
    return dict(value)


def _runtime(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {
        "schema",
        "container_id",
        "image",
        "boot_id",
        "pid_namespace_inode",
    }:
        raise RemediationRefusal("runtime owner descriptor shape differs")
    if (
        value["schema"] != RUNTIME_SCHEMA
        or not isinstance(value["container_id"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", value["container_id"])
    ):
        raise RemediationRefusal("runtime owner identity differs")
    require_digest(value["image"], "runtime image")
    if (
        not isinstance(value["boot_id"], str)
        or str(uuid.UUID(value["boot_id"])) != value["boot_id"]
        or not _positive(value["pid_namespace_inode"])
    ):
        raise RemediationRefusal("runtime namespace identity differs")
    return dict(value)


def _docker_observation(container_id: str) -> dict[str, Any]:
    # No ambient context/socket selectors, credentials, mounts or health output.
    template = (
        '{"id":{{json .Id}},"image":{{json .Image}},'
        '"status":{{json .State.Status}},"running":{{json .State.Running}},'
        '"pid":{{json .State.Pid}},"pid_mode":{{json .HostConfig.PidMode}},'
        '"privileged":{{json .HostConfig.Privileged}},'
        '"restart_policy":{{json .HostConfig.RestartPolicy.Name}},'
        '"restart_count":{{json .RestartCount}},'
        '"started_at":{{json .State.StartedAt}},"finished_at":{{json .State.FinishedAt}}}'
    )
    result = subprocess.run(
        ["/usr/bin/docker", "inspect", "--format", template, container_id],
        capture_output=True,
        timeout=5,
        check=True,
        env={"PATH": "/usr/bin:/bin", "DOCKER_CONFIG": "/nonexistent"},
    )
    if len(result.stdout) > 4096:
        raise RemediationRefusal("runtime observation exceeds bound")
    observation = json.loads(result.stdout)
    if not isinstance(observation, dict) or set(observation) != {
        "id",
        "image",
        "status",
        "running",
        "pid",
        "pid_mode",
        "privileged",
        "restart_policy",
        "restart_count",
        "started_at",
        "finished_at",
    }:
        raise RemediationRefusal("runtime observation shape differs")
    return observation


def _runtime_time(value: Any) -> tuple[datetime, int] | None:
    # Docker's UTC RFC3339Nano values: preserve nanoseconds when ordering them.
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?Z", value)
    if match is None:
        return None
    timestamp = datetime.fromisoformat(match[1])
    if timestamp.year == 1:
        return None
    return timestamp, int((match[2] or "").ljust(9, "0"))


def _observed_runtime(runtime: dict[str, Any], *, closed: bool) -> bool:
    value = _docker_observation(runtime["container_id"])
    if value["id"] != runtime["container_id"] or value["image"] != runtime["image"]:
        return False
    if type(value["running"]) is not bool or type(value["pid"]) is not int:
        return False
    # Namespace-init retirement only proves all owned processes exited for the
    # enrolled private, nonprivileged, never-restarted runtime. Shared PID modes
    # and automatic restart do not establish that correspondence.
    if (
        value["pid_mode"] != ""
        or value["privileged"] is not False
        or value["restart_policy"] not in {"", "no"}
        or type(value["restart_count"]) is not int
        or value["restart_count"] != 0
    ):
        return False
    started = _runtime_time(value["started_at"])
    if started is None:
        return False
    if closed:
        finished = _runtime_time(value["finished_at"])
        return (
            value["status"] in {"exited", "dead"}
            and value["running"] is False
            and value["pid"] == 0
            and finished is not None
            and finished > started
        )
    return value["status"] == "running" and value["running"] is True and value["pid"] > 0


def _digest(value: dict[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(canonical(value)).hexdigest()


def capture_execution(
    plan_identity: str, dispatch: Any, runtime_container: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Capture the CURRENT executor before effects, never an arbitrary caller PID.

    The operator descriptor is independently enrolled and bound by the caller.
    Inconsistent or missing evidence raises RemediationRefusal.
    """
    try:
        require_digest(plan_identity, "execution plan")
        dispatch_value = _dispatch(dispatch, plan_identity)
        boot, namespace = _boot_id(), _namespace()
        runtime = _runtime(runtime_container)
        if runtime is not None and (
            runtime["boot_id"] != boot
            or runtime["pid_namespace_inode"] != namespace
            or not _observed_runtime(runtime, closed=False)
        ):
            raise RemediationRefusal("runtime is not the current enrolled running owner")
        owner = _identity(os.getpid())
        if owner is None:
            raise RemediationRefusal("current execution process is missing")
        leader = _identity(owner["pgid"])
        if (
            leader is None
            or leader["pid"] != leader["pgid"]
            or leader["session_id"] != owner["session_id"]
        ):
            raise RemediationRefusal("current execution group leader is unproven")
        if (
            _identity(owner["pid"]) != owner
            or _identity(leader["pid"]) != leader
            or _boot_id() != boot
            or _namespace() != namespace
        ):
            raise RemediationRefusal("execution identity changed during capture")
        record = {
            "schema": EXECUTION_SCHEMA,
            "plan_identity": plan_identity,
            "dispatch": dispatch_value,
            "boot_id": boot,
            "pid_namespace_inode": namespace,
            "owner": owner,
            "leader": leader,
            "runtime_container": runtime,
        }
        return {**record, "record_digest": _digest(record)}
    except (
        OSError,
        ValueError,
        TypeError,
        IndexError,
        KeyError,
        RecursionError,
        subprocess.SubprocessError,
    ) as exc:
        raise RemediationRefusal("local execution identity capture refused") from exc


def execution_closed(record: Any, plan_identity: str, dispatch: Any) -> bool:
    """Prove original local process AND group/namespace closure conservatively.

    An observation is not a durable grant. Inaccessible or ambiguous state returns
    False. Native/provider/sandbox effects require separate independent proofs.
    """
    try:
        require_digest(plan_identity, "execution plan")
        expected_dispatch = _dispatch(dispatch, plan_identity)
        if not isinstance(record, dict) or set(record) != _RECORD_FIELDS:
            return False
        if (
            record["schema"] != EXECUTION_SCHEMA
            or record["plan_identity"] != plan_identity
            or record["dispatch"] != expected_dispatch
        ):
            return False
        unsigned = {key: value for key, value in record.items() if key != "record_digest"}
        if require_digest(record["record_digest"], "execution record") != _digest(unsigned):
            return False
        for key in ("owner", "leader"):
            value = record[key]
            if (
                not isinstance(value, dict)
                or set(value) != _IDENTITY_FIELDS
                or not all(_positive(part) for part in value.values())
            ):
                return False
        owner, leader = record["owner"], record["leader"]
        if (
            owner["pgid"] != leader["pid"]
            or leader["pgid"] != leader["pid"]
            or owner["session_id"] != leader["session_id"]
        ):
            return False
        if (
            not isinstance(record["boot_id"], str)
            or str(uuid.UUID(record["boot_id"])) != record["boot_id"]
            or not _positive(record["pid_namespace_inode"])
        ):
            return False
        runtime = _runtime(record["runtime_container"])
        if runtime is not None and (
            runtime["boot_id"] != record["boot_id"]
            or runtime["pid_namespace_inode"] != record["pid_namespace_inode"]
        ):
            return False
        # A different boot never proves correspondence, even for an enrolled runtime.
        if _boot_id() != record["boot_id"]:
            return False
        if _namespace() != record["pid_namespace_inode"]:
            return runtime is not None and _observed_runtime(runtime, closed=True)
        current = _identity(owner["pid"])
        if current is not None and current["start_ticks"] == owner["start_ticks"]:
            return False
        try:
            os.killpg(owner["pgid"], 0)
        except ProcessLookupError:
            return _boot_id() == record["boot_id"] and _namespace() == record["pid_namespace_inode"]
        return False
    except (
        OSError,
        ValueError,
        TypeError,
        IndexError,
        KeyError,
        RecursionError,
        subprocess.SubprocessError,
        RemediationRefusal,
    ):
        return False
