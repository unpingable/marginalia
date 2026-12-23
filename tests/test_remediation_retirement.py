"""Private namespace correspondence fixtures; no physical Docker claim."""

import copy
import json
from dataclasses import asdict

import pytest
from gov_webui.remediation_fence import FenceRefusal, FenceTransition, _hash
from gov_webui.remediation_retirement import (
    NativeRetirementInspector,
    NamespaceStoppedContainer,
)

CID = "1" * 64
IMAGE = "sha256:" + "a" * 64
D = "sha256:" + "b" * 64
START = "2026-10-04T12:00:00.123456789Z"
FINISH = "2026-10-04T12:00:05.123456789Z"


@pytest.fixture
def fixture():
    row = {
        "id": CID,
        "image": IMAGE,
        "state": {
            "Running": True,
            "Pid": 45,
            "StartedAt": START,
            "FinishedAt": "0001-01-01T00:00:00Z",
            "Paused": False,
            "Restarting": False,
            "Dead": False,
            "OOMKilled": False,
            "Status": "running",
            "ExitCode": 0,
        },
        "restart_count": 0,
        "restart_policy": {"Name": "no", "MaximumRetryCount": 0},
        "profile": {
            "pid_mode": "",
            "privileged": False,
            "cap_add": None,
            "devices": [],
            "mounts": [
                {
                    "Source": "/data/marginalia",
                    "Destination": "/data",
                    "RW": True,
                    "Type": "bind",
                }
            ],
            "runtime": "runc",
            "ipc_mode": "private",
            "security_opt": None,
            "userns_mode": "",
            "cgroupns_mode": "private",
            "entrypoint": ["/app/entrypoint.sh"],
            "command": None,
            "user": "",
            "readonly_rootfs": False,
        },
    }
    event = {
        "Type": "container",
        "Action": "die",
        "Actor": {"ID": CID, "Attributes": {"exitCode": "0"}},
        "timeNano": 1791115205123456789,
    }
    runtime = {
        "Version": "29.1.3",
        "GitCommit": "fbf3ed2",
        "KernelVersion": "qualified-linux",
        "Components": [{"Name": "runc", "Version": "1.3.4"}],
    }
    calls = []

    def observe(*args):
        calls.append(args)
        return json.dumps(
            row if args[0] == "inspect" else runtime if args[0] == "version" else event
        ).encode()

    ins = NativeRetirementInspector(runtime_correspondence_sha256=_hash(runtime), observe=observe)
    capture = ins.capture_original(
        role="web",
        container_id=CID,
        image=IMAGE,
        source_revision="c" * 40,
        runtime_profile_sha256=_hash(row["profile"]),
        caller_and_owner_fence_sha256=D,
    )
    row["state"].update(Running=False, Pid=0, Status="exited", FinishedAt=FINISH)
    return ins, row, event, calls, capture


def stopped(fixture):
    ins, _, _, _, capture = fixture
    return ins.inspect_original_stop(
        capture, original_stop_intent_sha256=D, caller_and_owner_fence_sha256=D
    )


def test_exact_original_namespace_retirement_distinct_from_cgroup(fixture):
    result = stopped(fixture)
    assert result.receipt["owned_processes_retired"] is True
    assert result.receipt["physical_cgroup_empty_observed"] is False
    assert "cgroup_empty" not in asdict(result)
    assert all(call[0] in {"inspect", "events", "version"} for call in fixture[3])
    transition = FenceTransition(
        {
            r: str(i + 1) * 64
            for i, r in enumerate(("web", "synthetic", "generation", "provider", "backup"))
        },
        D,
    )
    transition.observe_stopped(result)
    assert transition.phase == "web_stopped"


@pytest.mark.parametrize(
    "field,value",
    [
        ("Running", True),
        ("Pid", 1),
        ("Pid", False),
        ("Paused", True),
        ("Restarting", True),
        ("Dead", True),
        ("OOMKilled", True),
        ("StartedAt", "2026-10-04T12:00:01Z"),
        ("FinishedAt", START),
        ("Status", "created"),
    ],
)
def test_original_task_state_counterexamples(fixture, field, value):
    fixture[1]["state"][field] = value
    with pytest.raises(FenceRefusal):
        stopped(fixture)


@pytest.mark.parametrize(
    "field,value",
    [
        ("pid_mode", "host"),
        ("pid_mode", "container:" + CID),
        ("privileged", True),
        ("cap_add", ["SYS_ADMIN"]),
        ("devices", [{"PathOnHost": "/dev/kvm"}]),
        ("ipc_mode", "host"),
        (
            "mounts",
            [{"Source": "/var/run/docker.sock", "Destination": "/var/run/docker.sock"}],
        ),
    ],
)
def test_current_profile_substitution_refuses(fixture, field, value):
    fixture[1]["profile"][field] = value
    with pytest.raises(FenceRefusal):
        stopped(fixture)


@pytest.mark.parametrize(
    "change",
    [
        "image",
        "restart_count",
        "restart_policy",
        "event_id",
        "event_action",
        "event_time",
        "event_exit",
        "owner",
    ],
)
def test_native_binding_and_admission_changes(fixture, change):
    ins, row, event, _, capture = fixture
    kwargs = {"original_stop_intent_sha256": D, "caller_and_owner_fence_sha256": D}
    if change == "image":
        row["image"] = "sha256:" + "f" * 64
    if change == "restart_count":
        row["restart_count"] = 1
    if change == "restart_policy":
        row["restart_policy"]["Name"] = "unless-stopped"
    if change == "event_id":
        event["Actor"]["ID"] = "2" * 64
    if change == "event_action":
        event["Action"] = "start"
    if change == "event_time":
        event["timeNano"] = 1
    if change == "event_exit":
        event["Actor"]["Attributes"]["exitCode"] = "137"
    if change == "owner":
        kwargs["caller_and_owner_fence_sha256"] = "sha256:" + "f" * 64
    with pytest.raises(FenceRefusal):
        ins.inspect_original_stop(capture, **kwargs)


def test_missing_and_duplicate_native_die_refuse(fixture):
    ins, row, event, _, capture = fixture
    for events in (
        b"",
        json.dumps(event).encode() + b"\n" + json.dumps(event).encode(),
    ):
        original = ins.observe
        ins.observe = lambda *args, original=original, events=events: (
            events if args[0] == "events" else original(*args)
        )
        with pytest.raises(FenceRefusal):
            stopped(fixture)


def test_bare_stopped_flags_do_not_create_namespace_proof(fixture):
    r = stopped(fixture)
    for field in (
        "native_die_event_sha256",
        "runtime_correspondence_sha256",
        "original_stop_intent_sha256",
    ):
        receipt = copy.deepcopy(r.receipt)
        receipt.pop(field)
        with pytest.raises(FenceRefusal):
            NamespaceStoppedContainer(r.role, r.container_id, r.image, receipt).validate()
    receipt = copy.deepcopy(r.receipt)
    receipt["physical_cgroup_empty_observed"] = True
    with pytest.raises(FenceRefusal):
        NamespaceStoppedContainer(r.role, r.container_id, r.image, receipt).validate()


def test_actual_cycle_lock_and_exact_original_worker_admission(tmp_path):
    import os, fcntl, hashlib
    from gov_webui.remediation_retirement import (
        inspect_installed_worker,
        worker_configuration_boundary,
    )

    configpath = tmp_path / "worker.json"
    registry = tmp_path / "registry.sqlite"
    config = {
        "state_root": str(tmp_path),
        "registry": str(registry),
        "policy_digest": D,
        "pipeline_profile_digest": D,
    }
    raw = json.dumps(config).encode()
    configpath.write_bytes(raw)
    configpath.chmod(0o600)
    daemon = 'schema="ag.config.providerd.v2"\nsocket="/run/marginalia/providerd/provider.sock"\n[rpc_signing_identity]\nprincipal="provider"\nkey_id="provider-key"\npublic_key="provider-public"\n[caller_peer]\nstable_principal_root="generation"\n[caller_peer.rpc_key]\nprincipal="generation"\nkey_id="generation-key"\npublic_key="generation-public"\n'
    client = 'schema="ag.config.providerctl.v1"\nproviderd_socket="/run/marginalia/providerd/provider.sock"\n[rpc_signing_identity]\nprincipal="generation"\nkey_id="generation-key"\npublic_key="generation-public"\n[providerd_peer.rpc_key]\nprincipal="provider"\nkey_id="provider-key"\npublic_key="provider-public"\n'
    files = []
    for kind, name in [
        ("daemon-policy", "providerd.toml"),
        ("client-policy", "providerctl.toml"),
    ]:
        path = tmp_path / name
        path.write_text(daemon if kind == "daemon-policy" else client)
        path.chmod(0o600)
        files.append(
            {
                "kind": kind,
                "path": str(path),
                "sha256": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        )
    argv = [
        "/fixed/python",
        "-m",
        "gov_webui.remediation_worker",
        "serve",
        "--config",
        str(configpath),
    ]
    d = {
        "schema": "marginalia.household-worker-admission/v2",
        "worker_argv": argv,
        "worker_config": {
            "path": str(configpath),
            "boundary_sha256": worker_configuration_boundary(config),
        },
        "worker_state_root": str(tmp_path),
        "registry_path": str(registry),
        "provider_public_files": files,
    }
    row = {
        "pid": os.getpid(),
        "parent": 1,
        "start_ticks": 123,
        "pid_namespace_inode": os.stat("/proc/self/ns/pid").st_ino,
        "argv": argv,
    }
    fd = os.open(tmp_path / ".worker.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with pytest.raises(FenceRefusal, match="retain exclusive"):
            inspect_installed_worker(d, process=lambda pid: dict(row))
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        proof = inspect_installed_worker(d, process=lambda pid: dict(row))
        assert proof["worker"]["pid"] == os.getpid()
        assert proof["config_sha256"] == "sha256:" + hashlib.sha256(raw).hexdigest()
        changed = copy.deepcopy(d)
        changed["registry_path"] = str(tmp_path / "alternate.sqlite")
        with pytest.raises(FenceRefusal, match="state/policy"):
            inspect_installed_worker(changed, process=lambda pid: dict(row))
        changed = copy.deepcopy(row)
        changed["argv"] = ["unrelated-fixed-command"]
        with pytest.raises(FenceRefusal, match="no installed original"):
            inspect_installed_worker(d, process=lambda pid: dict(changed))
        changed = copy.deepcopy(row)
        changed["pid_namespace_inode"] += 1
        with pytest.raises(FenceRefusal, match="ancestry correspondence"):
            inspect_installed_worker(d, process=lambda pid: dict(changed))
        files[0]["sha256"] = "sha256:" + "f" * 64
        with pytest.raises(Exception, match="digest differs"):
            inspect_installed_worker(d, process=lambda pid: dict(row))
    finally:
        os.close(fd)


def test_static_worker_boundary_allows_acyclic_enrollment_but_binds_other_fields():
    from gov_webui.remediation_retirement import worker_configuration_boundary

    config = {"state_root": "/fixed/state", "policy_digest": D, "pipeline_profile_digest": D}
    boundary = worker_configuration_boundary(config)
    complete = {**config, "policy_digest": IMAGE, "pipeline_profile_digest": IMAGE}
    assert worker_configuration_boundary(complete) == boundary
    assert _hash(complete) != _hash(config)
    assert worker_configuration_boundary({**complete, "state_root": "/alternate"}) != boundary
    with pytest.raises(FenceRefusal):
        worker_configuration_boundary({**complete, "policy_digest": "missing"})
