# SPDX-License-Identifier: Apache-2.0
"""Effect receipts, no repeat after uncertainty, and separate rollback actions."""

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from gov_webui.remediation_controllers import (
    ControllerRefusal,
    DeploymentController,
    DockerMechanics,
    SandboxProfile,
    TrustedSandbox,
    install,
)
from gov_webui.remediation_witness import canonical_reproducer, evaluate, validate_witness


IMAGE = "sha256:" + "a" * 64
PREVIOUS = "sha256:" + "b" * 64
SOURCE = "c" * 40
ACTION = "d" * 64


def test_fixed_docker_target_ignores_inherited_context(monkeypatch):
    # An inherited CLI context must not redirect fixed local controller effects.
    monkeypatch.setenv("DOCKER_HOST", "tcp://192.0.2.1:2375")
    monkeypatch.setenv("DOCKER_CONTEXT", "unrelated-context")
    monkeypatch.setenv("DOCKER_CONFIG", "/unrelated/configuration")
    calls = []

    def completed(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, b"[]", b"")

    DockerMechanics(command_runner=completed).command("image", "inspect", IMAGE)
    assert calls[0][0] == ["/usr/bin/docker", "image", "inspect", IMAGE]
    assert calls[0][1]["env"] == {"PATH": "/usr/bin:/bin", "DOCKER_CONFIG": "/nonexistent"}


def test_offline_build_requires_private_cli_state(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "tcp://192.0.2.1:2375")
    calls = []

    def completed(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    with pytest.raises(ControllerRefusal, match="private installed"):
        DockerMechanics(command_runner=completed).command(
            "build", "--network", "none", str(tmp_path)
        )
    root = tmp_path / "private-cli"
    DockerMechanics(command_runner=completed, configuration_root=root).command(
        "build", "--network", "none", str(tmp_path)
    )
    assert root.stat().st_mode & 0o777 == 0o700
    assert calls[0][1]["env"] == {
        "PATH": "/usr/bin:/bin",
        "DOCKER_CONFIG": str(root),
        "DOCKER_BUILDKIT": "0",
    }
    (root / "config.json").write_text("{}")
    with pytest.raises(ControllerRefusal, match="custody differs"):
        DockerMechanics(command_runner=completed, configuration_root=root).command(
            "build", str(tmp_path)
        )
    assert len(calls) == 1


class DockerFixture:
    def __init__(self, *, timeout=False):
        self.calls = []
        self.row = None
        self.timeout = timeout

    def command(self, *argv, timeout=30, check=True):
        self.calls.append(argv)
        if argv[0] == "create":
            self.row = {
                "id": "e" * 64,
                "image": IMAGE,
                "labels": {"marginalia.action": ACTION},
                "state": {
                    "Running": False,
                    "ExitCode": 0,
                    "OOMKilled": False,
                    "Status": "created",
                    "StartedAt": "0001-01-01T00:00:00Z",
                    "FinishedAt": "0001-01-01T00:00:00Z",
                },
            }
            return subprocess.CompletedProcess(argv, 0, ("e" * 64 + "\n").encode(), b"")
        if argv[0] == "start":
            self.row["state"]["Running"] = True
            self.row["state"].update(Status="running", StartedAt="2026-10-04T00:00:01Z")
        if argv[0] == "wait":
            if self.timeout and self.row["state"]["Running"]:
                raise subprocess.TimeoutExpired(argv, timeout)
            self.row["state"]["Running"] = False
            self.row["state"].update(
                Status="exited",
                FinishedAt="2026-10-04T00:00:02Z",
                ExitCode=137 if self.timeout else 0,
            )
            return subprocess.CompletedProcess(argv, 0, b"137\n" if self.timeout else b"0\n", b"")
        if argv[0] == "kill":
            self.row["state"]["Running"] = False
        return subprocess.CompletedProcess(argv, 0, b"local synthetic stdout", b"")

    def inspect(self, identity):
        return self.row


def sandbox(tmp_path, monkeypatch, *, timeout=False):
    monkeypatch.setattr("gov_webui.remediation_controllers.storage_admission", lambda _: {})
    docker = DockerFixture(timeout=timeout)
    runner = TrustedSandbox(
        tmp_path / "state",
        SandboxProfile("witness", IMAGE, ("/usr/local/bin/python", "/runner/check.py")),
        docker=docker,
    )
    mounts = {}
    for name in ("candidate_root", "runner_root", "input_root"):
        path = tmp_path / name
        path.mkdir()
        mounts[name] = path
    return runner, docker, mounts


def test_sandbox_terminal_replay_inspects_same_producer(tmp_path, monkeypatch):
    runner, docker, mounts = sandbox(tmp_path, monkeypatch)
    first = runner.run(ACTION, **mounts)
    assert first["passed"]
    prior = list(docker.calls)
    second = runner.run(ACTION, **mounts)
    assert second["container_id"] == first["container_id"]
    assert docker.calls == prior
    create = docker.calls[0]
    assert "none" in create and "--read-only" in create and "--cap-drop" in create
    assert all("docker.sock" not in argument for argument in create)


def test_sandbox_uncertain_create_does_not_create_again(tmp_path, monkeypatch):
    runner, docker, mounts = sandbox(tmp_path, monkeypatch)
    install(
        runner.root / ACTION / "intent.json",
        {
            "schema": "marginalia.remediation-sandbox-intent/v1",
            "action_id": ACTION,
            "container_name": "missing",
            "image": IMAGE,
            "profile": runner.profile.__dict__,
        },
    )
    value = runner.run(ACTION, **mounts)
    assert value["status"] == "indeterminate"
    assert docker.calls == []


def test_sandbox_deadline_kills_exact_producer_and_retains_failure(tmp_path, monkeypatch):
    runner, docker, mounts = sandbox(tmp_path, monkeypatch, timeout=True)
    value = runner.run(ACTION, **mounts)
    assert value["timeout"] and not value["passed"]
    assert ("kill", "e" * 64) in docker.calls
    assert not docker.row["state"]["Running"]


def test_sandbox_alternate_producer_refuses(tmp_path, monkeypatch):
    runner, docker, mounts = sandbox(tmp_path, monkeypatch)
    runner.run(ACTION, **mounts)
    docker.row["labels"]["marginalia.action"] = "f" * 64
    with pytest.raises(ControllerRefusal, match="binding"):
        runner.inspect(ACTION)


def test_completed_producer_lost_receipt_reconciles_without_execution(tmp_path, monkeypatch):
    runner, docker, mounts = sandbox(tmp_path, monkeypatch)
    original = runner.run(ACTION, **mounts)
    (runner.root / ACTION / "result.json").unlink()  # Controller receipt-loss fixture.
    calls = len(docker.calls)
    recovered = runner.inspect(ACTION)
    assert recovered["passed"] and recovered["recovered_after_completion"]
    assert recovered["container_id"] == original["container_id"]
    assert docker.calls[calls:] == [("logs", "e" * 64)]


def test_profile_boolean_limit_refuses():
    with pytest.raises(ControllerRefusal, match="integer"):
        SandboxProfile("witness", IMAGE, ("/python",), timeout_seconds=True).validate()


def test_completed_receipt_cannot_qualify_changed_source(tmp_path, monkeypatch):
    runner, docker, mounts = sandbox(tmp_path, monkeypatch)
    source = mounts["candidate_root"] / "code.py"
    source.write_text("original = True\n")
    runner.run(ACTION, **mounts)
    source.write_text("original = False\n")
    calls = list(docker.calls)
    with pytest.raises(ControllerRefusal, match="binding changed"):
        runner.inspect(ACTION)
    assert docker.calls == calls


def test_lost_timeout_receipt_never_becomes_success(tmp_path, monkeypatch):
    runner, docker, mounts = sandbox(tmp_path, monkeypatch, timeout=True)
    runner.run(ACTION, **mounts)
    (runner.root / ACTION / "result.json").unlink()
    recovered = runner.inspect(ACTION)
    assert recovered["timeout"] and not recovered["passed"]


def deployment(tmp_path, *, good=True):
    state = {"image": PREVIOUS, "ready": True}
    calls = []

    def deploy(image, revision):
        calls.append(("deploy", image))
        state["image"] = image

    def rollback(image):
        calls.append(("rollback", image))
        state["image"] = image

    def verify(image, revision):
        calls.append(("verify", image))
        return dict(
            identity_matches=True,
            ready=True,
            reproducer_passed=good,
            unrelated_project_passed=True,
            history_preserved=True,
            input_preserved=True,
        )

    controller = DeploymentController(
        tmp_path,
        inspect_target=lambda: dict(state),
        deploy_artifact=deploy,
        verify_artifact=verify,
        rollback_artifact=rollback,
    )
    return controller, calls, state


def test_deployment_is_not_incident_closure(tmp_path):
    controller, calls, state = deployment(tmp_path)
    result = controller.deploy(
        ACTION,
        candidate_image=IMAGE,
        predecessor_image=PREVIOUS,
        source_revision=SOURCE,
        qualification={"passed": True},
        rollback={"verified": True},
    )
    assert result["status"] == "DEPLOYED" and calls == [("deploy", IMAGE)]
    verified = controller.verify("f" * 64, candidate_image=IMAGE, source_revision=SOURCE)
    assert verified["status"] == "REPAIRED_AND_VERIFIED"
    controller.deploy(
        ACTION,
        candidate_image=IMAGE,
        predecessor_image=PREVIOUS,
        source_revision=SOURCE,
        qualification={"passed": True},
        rollback={"verified": True},
    )
    assert len(calls) == 2


def test_failed_verification_needs_separate_rollback_occurrence(tmp_path):
    controller, calls, state = deployment(tmp_path, good=False)
    controller.deploy(
        ACTION,
        candidate_image=IMAGE,
        predecessor_image=PREVIOUS,
        source_revision=SOURCE,
        qualification={"passed": True},
        rollback={"verified": True},
    )
    failed = controller.verify("f" * 64, candidate_image=IMAGE, source_revision=SOURCE)
    assert failed["status"] == "REPAIR_FAILED" and state["image"] == IMAGE
    result = controller.rollback(
        "1" * 64, candidate_image=IMAGE, predecessor_image=PREVIOUS, failed_verification=failed
    )
    assert result["status"] == "DEPLOYMENT_FAILED_ROLLED_BACK" and state["image"] == PREVIOUS
    assert calls[-1] == ("rollback", PREVIOUS)


@pytest.mark.parametrize(
    "qualification,rollback",
    [({"passed": False}, {"verified": True}), ({"passed": True}, {"verified": False})],
)
def test_bad_gates_never_deploy(tmp_path, qualification, rollback):
    controller, calls, _ = deployment(tmp_path)
    with pytest.raises(ControllerRefusal):
        controller.deploy(
            ACTION,
            candidate_image=IMAGE,
            predecessor_image=PREVIOUS,
            source_revision=SOURCE,
            qualification=qualification,
            rollback=rollback,
        )
    assert calls == []


def test_lost_deployment_ack_inspects_without_repeating(tmp_path):
    controller, calls, _ = deployment(tmp_path)
    install(tmp_path / ACTION / "intent.json", {"image": IMAGE})
    value = controller.deploy(
        ACTION,
        candidate_image=IMAGE,
        predecessor_image=PREVIOUS,
        source_revision=SOURCE,
        qualification={"passed": True},
        rollback={"verified": True},
    )
    assert value["status"] == "indeterminate" and calls == []


def test_witness_is_closed_data_and_current_invariant():
    witness = canonical_reproducer()
    assert evaluate(witness)["passed"]
    with pytest.raises(ValueError):
        validate_witness(b'{"schema":"a","schema":"b","cases":[]}')
    value = json.loads(witness)
    value["command"] = "change target"
    with pytest.raises(ValueError):
        validate_witness(json.dumps(value).encode())


def test_immutable_receipt_conflict_never_overwrites(tmp_path):
    path = tmp_path / "fact.json"
    before = install(path, {"original": True})
    with pytest.raises(ControllerRefusal):
        install(path, {"original": False})
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
