# SPDX-License-Identifier: Apache-2.0
"""Actual owned process groups plus deterministic identity/runtime controls."""

import copy
import json
import os
import signal
import subprocess
import sys
import uuid

import pytest

from gov_webui import remediation_process as process
from gov_webui.remediation_boundaries import PLAN_SCHEMA, RemediationRefusal

PLAN = "sha256:" + "a" * 64
DISPATCH = {
    "attempt": "sha256:" + "b" * 64,
    "marker": "sha256:" + "c" * 64,
    "work_schema": PLAN_SCHEMA,
    "work": PLAN,
    "subject": "sha256:" + "d" * 64,
    "scope": "sha256:" + "e" * 64,
}


def record():
    value = {
        "schema": process.EXECUTION_SCHEMA,
        "plan_identity": PLAN,
        "dispatch": dict(DISPATCH),
        "boot_id": process._boot_id(),
        "pid_namespace_inode": process._namespace(),
        "owner": {"pid": 987654, "start_ticks": 42, "pgid": 987650, "session_id": 987650},
        "leader": {"pid": 987650, "start_ticks": 40, "pgid": 987650, "session_id": 987650},
        "runtime_container": None,
    }
    return seal(value)


def seal(value):
    value["record_digest"] = process._digest(
        {k: v for k, v in value.items() if k != "record_digest"}
    )
    return value


def absent(*args):
    raise ProcessLookupError()


def closed_environment(monkeypatch):
    monkeypatch.setattr(process, "_identity", lambda _: None)
    monkeypatch.setattr(process.os, "killpg", absent)


def test_actual_parent_loss_live_child_then_entire_group_closed(tmp_path):
    # The isolated supervisor is a subreaper, so its original group children can
    # be reaped without changing pytest or relying on host PID1 zombie handling.
    script = r"""
import ctypes, json, os, signal, sys, time
from pathlib import Path
from gov_webui.remediation_process import capture_execution, execution_closed
plan, dispatch, output = sys.argv[1], json.loads(sys.argv[2]), Path(sys.argv[3])
assert ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) == 0
reader, writer = os.pipe()
owner = os.fork()
if owner == 0:
    os.close(reader)
    os.setsid()
    child = os.fork()
    if child == 0:
        os.close(writer)
        while True: time.sleep(0.1)
    record = capture_execution(plan, dispatch)
    os.write(writer, json.dumps({'record':record, 'child':child}).encode()+b'\n')
    os.close(writer)
    while True: time.sleep(0.1)
os.close(writer)
child = None
try:
    with os.fdopen(reader) as stream:
        data = json.loads(stream.readline())
    child, record = data['child'], data['record']
    output.write_text(json.dumps(data))
    active = execution_closed(record, plan, dispatch)
    os.kill(owner, signal.SIGKILL)
    os.waitpid(owner, 0)
    parent_dead_child_live = execution_closed(record, plan, dispatch)
    os.kill(child, signal.SIGKILL)
    os.waitpid(child, 0)
    all_closed = execution_closed(record, plan, dispatch)
    assert active is False and parent_dead_child_live is False and all_closed is True
    print(json.dumps({'active':active, 'parent_dead_child_live':parent_dead_child_live,
                      'all_closed':all_closed, 'owner':owner, 'child':child,
                      'record':record}), flush=True)
finally:
    if child is not None:
        try: os.kill(child, signal.SIGKILL)
        except ProcessLookupError: pass
    try: os.kill(owner, signal.SIGKILL)
    except ProcessLookupError: pass
    while True:
        try: os.waitpid(-1, 0)
        except ChildProcessError: break
"""
    path = tmp_path / "exact-owned-processes.json"
    command = subprocess.Popen(
        [sys.executable, "-c", script, PLAN, json.dumps(DISPATCH), str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        text=True,
    )
    try:
        stdout, stderr = command.communicate(timeout=12)
        assert command.returncode == 0, stderr
        result = json.loads(stdout)
        assert result["active"] is False and result["parent_dead_child_live"] is False
        assert result["all_closed"] is True
        assert result["record"]["owner"]["pid"] == result["owner"]
        assert result["record"]["leader"]["pid"] == result["owner"]
        (tmp_path / "actual-process-result.json").write_text(json.dumps(result, sort_keys=True))
    finally:
        # Exact fixture IDs only; no inherited group. Cleanup also covers assertion
        # failure/timeout before the inner supervisor's finally can execute.
        if command.poll() is None:
            if path.exists():
                owned = json.loads(path.read_text())["record"]["owner"]
                assert owned["pid"] == owned["pgid"] != os.getpgrp()
                try:
                    os.killpg(owned["pgid"], signal.SIGKILL)
                except ProcessLookupError:
                    pass
            os.killpg(command.pid, signal.SIGKILL)
            command.communicate(timeout=3)


def test_current_executor_is_not_closed():
    value = process.capture_execution(PLAN, DISPATCH)
    assert value["owner"]["pid"] == os.getpid()
    assert process.execution_closed(value, PLAN, DISPATCH) is False


@pytest.mark.parametrize(
    "dimension", ["missing_owner", "missing_leader", "changed_capture", "invalid_boot"]
)
def test_capture_refuses_incomplete_or_changed_identity(monkeypatch, dimension):
    original = process._identity
    if dimension == "missing_owner":
        monkeypatch.setattr(process, "_identity", lambda _: None)
    elif dimension == "missing_leader":
        calls = []

        def identity(pid):
            calls.append(pid)
            return original(pid) if len(calls) == 1 else None

        monkeypatch.setattr(process, "_identity", identity)
    elif dimension == "changed_capture":
        calls = []

        def identity(pid):
            calls.append(pid)
            value = original(pid)
            if len(calls) > 2:
                value["start_ticks"] += 1
            return value

        monkeypatch.setattr(process, "_identity", identity)
    else:
        value = runtime()
        value["boot_id"] = True
        with pytest.raises(RemediationRefusal):
            process.capture_execution(PLAN, DISPATCH, value)
        return
    with pytest.raises(RemediationRefusal):
        process.capture_execution(PLAN, DISPATCH)


@pytest.mark.parametrize("field", ["attempt", "marker", "work", "subject", "scope", "work_schema"])
def test_dispatch_binding_refuses_substitution(monkeypatch, field):
    closed_environment(monkeypatch)
    value = record()
    altered = {**DISPATCH, field: "sha256:" + "f" * 64}
    assert process.execution_closed(value, PLAN, altered) is False


@pytest.mark.parametrize(
    "dimension", ["boot", "namespace", "digest", "shape", "numeric_bool", "leader"]
)
def test_exact_record_fail_closed(monkeypatch, dimension):
    closed_environment(monkeypatch)
    value = record()
    assert process.execution_closed(value, PLAN, DISPATCH) is True
    if dimension == "boot":
        value["boot_id"] = str(uuid.uuid4())
    if dimension == "namespace":
        value["pid_namespace_inode"] += 1
    if dimension == "digest":
        value["owner"]["start_ticks"] += 1
    if dimension == "shape":
        value["extra"] = True
    if dimension == "numeric_bool":
        value["owner"]["pid"] = True
    if dimension == "leader":
        value["leader"]["session_id"] += 1
    if dimension != "digest":
        seal(value)
    assert process.execution_closed(value, PLAN, DISPATCH) is False


def test_pid_reuse_is_not_original_but_group_must_still_be_absent(monkeypatch):
    value = record()
    monkeypatch.setattr(process, "_identity", lambda _: {**value["owner"], "start_ticks": 43})
    monkeypatch.setattr(process.os, "killpg", lambda *args: None)
    assert process.execution_closed(value, PLAN, DISPATCH) is False
    monkeypatch.setattr(process.os, "killpg", absent)
    assert process.execution_closed(value, PLAN, DISPATCH) is True
    monkeypatch.setattr(process, "_identity", lambda _: dict(value["owner"]))
    assert process.execution_closed(value, PLAN, DISPATCH) is False


def test_inaccessible_process_or_group_does_not_prove_closure(monkeypatch):
    value = record()

    def denied(*args):
        raise PermissionError()

    monkeypatch.setattr(process, "_identity", denied)
    assert process.execution_closed(value, PLAN, DISPATCH) is False
    monkeypatch.setattr(process, "_identity", lambda _: None)
    monkeypatch.setattr(process.os, "killpg", denied)
    assert process.execution_closed(value, PLAN, DISPATCH) is False


def runtime():
    return {
        "schema": process.RUNTIME_SCHEMA,
        "container_id": "f" * 64,
        "image": PLAN,
        "boot_id": process._boot_id(),
        "pid_namespace_inode": process._namespace(),
    }


def observation(value, status="running", running=True, pid=9):
    return {
        "id": value["container_id"],
        "image": value["image"],
        "status": status,
        "running": running,
        "pid": pid,
        "pid_mode": "",
        "privileged": False,
        "restart_policy": "no",
        "restart_count": 0,
        "started_at": "2026-10-04T00:00:00Z",
        "finished_at": "2026-10-04T00:00:01Z" if not running else "0001-01-01T00:00:00Z",
    }


def test_capture_requires_exact_enrolled_current_runtime(monkeypatch):
    value = runtime()
    monkeypatch.setattr(process, "_docker_observation", lambda _: observation(value))
    captured = process.capture_execution(PLAN, DISPATCH, value)
    assert captured["runtime_container"] == value
    for altered in [
        {**value, "container_id": "partial"},
        {**value, "boot_id": str(uuid.uuid4())},
        {**value, "pid_namespace_inode": value["pid_namespace_inode"] + 1},
    ]:
        with pytest.raises(RemediationRefusal):
            process.capture_execution(PLAN, DISPATCH, altered)
    monkeypatch.setattr(
        process, "_docker_observation", lambda _: observation(value, "exited", False, 0)
    )
    with pytest.raises(RemediationRefusal):
        process.capture_execution(PLAN, DISPATCH, value)


@pytest.mark.parametrize(
    "change",
    ["running", "created", "missing", "different_id", "different_image", "pid", "boolean_pid"],
)
def test_changed_namespace_requires_exact_stopped_runtime(monkeypatch, change):
    value = record()
    enrolled = runtime()
    value["runtime_container"] = enrolled
    seal(value)
    monkeypatch.setattr(process, "_namespace", lambda: value["pid_namespace_inode"] + 1)
    stopped = observation(enrolled, "exited", False, 0)
    monkeypatch.setattr(process, "_docker_observation", lambda _: stopped)
    assert process.execution_closed(value, PLAN, DISPATCH) is True
    if change == "running":
        stopped.update(status="running", running=True, pid=9)
    if change == "created":
        stopped.update(status="created")
    if change == "different_id":
        stopped.update(id="1" * 64)
    if change == "different_image":
        stopped.update(image="sha256:" + "1" * 64)
    if change == "pid":
        stopped.update(pid=9)
    if change == "boolean_pid":
        stopped.update(pid=False)
    if change == "missing":

        def missing(_):
            raise subprocess.CalledProcessError(1, ["/usr/bin/docker", "inspect"])

        monkeypatch.setattr(process, "_docker_observation", missing)
    assert process.execution_closed(value, PLAN, DISPATCH) is False


def test_runtime_never_overrides_boot_mismatch_or_live_original(monkeypatch):
    value = record()
    enrolled = runtime()
    value["runtime_container"] = enrolled
    seal(value)
    monkeypatch.setattr(
        process, "_docker_observation", lambda _: observation(enrolled, "dead", False, 0)
    )
    monkeypatch.setattr(process, "_identity", lambda _: dict(value["owner"]))
    assert process.execution_closed(value, PLAN, DISPATCH) is False
    monkeypatch.setattr(process, "_namespace", lambda: value["pid_namespace_inode"] + 1)
    monkeypatch.setattr(process, "_boot_id", lambda: str(uuid.uuid4()))
    assert process.execution_closed(value, PLAN, DISPATCH) is False


def test_docker_command_has_fixed_read_only_selector_and_bounded_projection(monkeypatch):
    calls = []

    def observe(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, json.dumps(observation(runtime())).encode())

    monkeypatch.setattr(process.subprocess, "run", observe)
    monkeypatch.setenv("DOCKER_HOST", "unused-substitution")
    assert process._docker_observation("f" * 64)["id"] == "f" * 64
    command, arguments = calls[0]
    assert command[:3] == ["/usr/bin/docker", "inspect", "--format"] and command[-1] == "f" * 64
    assert arguments["timeout"] == 5 and "DOCKER_HOST" not in arguments["env"]
    assert "Env" not in command[3] and "Mounts" not in command[3]
    for field in (
        "HostConfig.PidMode",
        "HostConfig.Privileged",
        "HostConfig.RestartPolicy.Name",
        "RestartCount",
        "State.StartedAt",
        "State.FinishedAt",
    ):
        assert field in command[3]


@pytest.mark.parametrize(
    "substitution",
    [
        {"pid_mode": "host"},
        {"pid_mode": "container:" + "1" * 64},
        {"privileged": True},
        {"restart_policy": "always"},
        {"restart_policy": "unless-stopped"},
        {"restart_policy": "on-failure"},
        {"restart_count": 1},
        {"restart_count": False},
        {"started_at": "0001-01-01T00:00:00Z"},
        {"started_at": "not-a-time"},
        {"finished_at": "0001-01-01T00:00:00Z"},
        {"finished_at": "2026-10-04T00:00:00Z"},
        {"finished_at": "2026-10-03T23:59:59Z"},
    ],
)
def test_cross_namespace_retirement_requires_private_nonrestarting_runtime(
    monkeypatch, substitution
):
    value = record()
    enrolled = runtime()
    value["runtime_container"] = enrolled
    seal(value)
    stopped = observation(enrolled, "exited", False, 0)
    stopped.update(
        pid_mode="",
        privileged=False,
        restart_policy="no",
        restart_count=0,
        started_at="2026-10-04T00:00:00Z",
        finished_at="2026-10-04T00:00:01Z",
    )
    monkeypatch.setattr(process, "_namespace", lambda: value["pid_namespace_inode"] + 1)
    monkeypatch.setattr(process, "_docker_observation", lambda _: stopped)
    assert process.execution_closed(value, PLAN, DISPATCH) is True
    stopped.update(substitution)
    assert process.execution_closed(value, PLAN, DISPATCH) is False


@pytest.mark.parametrize(
    "substitution",
    [
        {"pid_mode": "host"},
        {"pid_mode": "container:" + "1" * 64},
        {"privileged": True},
        {"privileged": 0},
        {"restart_policy": "always"},
        {"restart_count": 1},
        {"restart_count": False},
        {"started_at": "0001-01-01T00:00:00Z"},
        {"started_at": "2026-02-30T00:00:00Z"},
    ],
)
def test_capture_refuses_unproven_namespace_profile_before_effects(monkeypatch, substitution):
    value = runtime()
    observed = {**observation(value), **substitution}
    monkeypatch.setattr(process, "_docker_observation", lambda _: observed)
    with pytest.raises(RemediationRefusal):
        process.capture_execution(PLAN, DISPATCH, value)


@pytest.mark.parametrize("restart_policy", ["", "no"])
def test_private_runtime_capture_then_nanosecond_ordered_retirement(monkeypatch, restart_policy):
    value = runtime()
    observed = {**observation(value), "restart_policy": restart_policy}
    monkeypatch.setattr(process, "_docker_observation", lambda _: observed)
    captured = process.capture_execution(PLAN, DISPATCH, value)
    monkeypatch.setattr(process, "_namespace", lambda: captured["pid_namespace_inode"] + 1)
    assert process.execution_closed(captured, PLAN, DISPATCH) is False
    observed.update(
        status="exited",
        running=False,
        pid=0,
        started_at="2026-10-04T00:00:00.000000001Z",
        finished_at="2026-10-04T00:00:00.000000002Z",
    )
    assert process.execution_closed(captured, PLAN, DISPATCH) is True
    observed["finished_at"] = observed["started_at"]
    assert process.execution_closed(captured, PLAN, DISPATCH) is False


@pytest.mark.parametrize(
    "missing",
    ["pid_mode", "privileged", "restart_policy", "restart_count", "started_at", "finished_at"],
)
def test_missing_selected_runtime_evidence_refuses(monkeypatch, missing):
    value = record()
    enrolled = runtime()
    value["runtime_container"] = enrolled
    seal(value)
    observed = observation(enrolled, "exited", False, 0)
    observed.pop(missing)
    monkeypatch.setattr(process, "_namespace", lambda: value["pid_namespace_inode"] + 1)
    monkeypatch.setattr(process, "_docker_observation", lambda _: observed)
    assert process.execution_closed(value, PLAN, DISPATCH) is False
