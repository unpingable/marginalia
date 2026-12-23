"""Fixed target boundary qualification with local substitution fixtures only."""

from writer_fixtures import generation_writer_lock

import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from gov_webui import remediation_target as module
from gov_webui.remediation_controllers import ControllerRefusal, canonical
from gov_webui.remediation_target import TrustedTargetAdapter, QUIESCENCE, INPUT_CUSTODY, VERIFY

OLD = "sha256:" + "a" * 64
NEW = "sha256:" + "b" * 64
OLD_REV = "a" * 40
NEW_REV = "b" * 40
PROVIDER = "c" * 40
BINARY = "sha256:" + "d" * 64


def digest(raw):
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def test_deployment_checks_current_job_source_not_first_job(fixture, tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    first, second = (jobs / job / "candidate" for job in ("job-1", "job-2"))
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    fixture.data["source_root"] = str(first)
    adapter = TrustedTargetAdapter.from_profile(fixture.profile, fixture.write())
    monkeypatch.setattr(adapter, "_command", fixture.command)
    monkeypatch.setattr(adapter, "_http", fixture.http)
    original_profile = copy.deepcopy(adapter.data)
    adapter.bind_candidate_source(first, jobs_root=jobs, job_id="job-1")
    assert adapter._candidate_source_root == first
    adapter.bind_candidate_source(second, jobs_root=jobs, job_id="job-2")
    inspected = []

    def inspect_current(path, revision):
        inspected.append((path, revision))
        assert path == second, "deployment checked a different job's checkout"
        assert revision == NEW_REV
        return {"source_revision": revision}

    monkeypatch.setattr(module, "inspect_clean_commit", inspect_current)
    assert adapter.deploy(NEW, NEW_REV)["status"] == "DEPLOYED"
    assert inspected == [(second, NEW_REV)]
    assert adapter.data == original_profile


@pytest.mark.parametrize(
    "condition",
    [
        "other-job",
        "external-root",
        "malformed-profile",
        "candidate-symlink",
        "job-symlink",
        "jobs-symlink",
        "not-normalized",
        "jobs-not-normalized",
        "missing",
        "not-directory",
    ],
)
def test_candidate_source_binding_cannot_widen_namespace(fixture, tmp_path, condition):
    jobs = tmp_path / "jobs"
    first, second = (jobs / job / "candidate" for job in ("job-1", "job-2"))
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    fixture.data["source_root"] = str(first)
    if condition == "malformed-profile":
        fixture.data["source_root"] = str(jobs / "job-1" / "other")
    adapter = TrustedTargetAdapter.from_profile(fixture.profile, fixture.write())
    original_source = adapter._candidate_source_root
    candidate = second
    if condition == "other-job":
        candidate = first
    elif condition == "external-root":
        jobs = tmp_path / "external"
        candidate = jobs / "job-2" / "candidate"
        candidate.mkdir(parents=True)
    elif condition in {"candidate-symlink", "job-symlink", "jobs-symlink"}:
        selected = {
            "candidate-symlink": second,
            "job-symlink": second.parent,
            "jobs-symlink": jobs,
        }[condition]
        retained = selected.with_name(selected.name + "-retained")
        selected.rename(retained)
        selected.symlink_to(retained, target_is_directory=True)
    elif condition == "not-normalized":
        candidate = str(jobs) + "/./job-2/candidate"
    elif condition == "jobs-not-normalized":
        jobs = str(jobs) + "/."
    elif condition == "missing":
        second.rmdir()
    elif condition == "not-directory":
        second.rmdir()
        second.write_text("fixture")
    with pytest.raises(ControllerRefusal):
        adapter.bind_candidate_source(candidate, jobs_root=jobs, job_id="job-2")
    assert adapter._candidate_source_root == original_source
    assert not fixture.machine.calls and not fixture.machine.gate
    assert list(fixture.state.iterdir()) == []


def test_bound_source_pathname_replacement_refuses_before_deployment(
    fixture, tmp_path, monkeypatch
):
    jobs = tmp_path / "jobs"
    first, second = (jobs / job / "candidate" for job in ("job-1", "job-2"))
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    fixture.data["source_root"] = str(first)
    adapter = TrustedTargetAdapter.from_profile(fixture.profile, fixture.write())
    monkeypatch.setattr(adapter, "_command", fixture.command)
    monkeypatch.setattr(adapter, "_http", fixture.http)
    adapter.bind_candidate_source(second, jobs_root=jobs, job_id="job-2")
    retained = second.with_name("retained")
    second.rename(retained)
    second.symlink_to(retained, target_is_directory=True)
    with pytest.raises(ControllerRefusal):
        adapter.deploy(NEW, NEW_REV)
    assert not fixture.machine.gate and not fixture.machine.posts
    assert not any("up" in call for call in fixture.machine.calls)
    assert not list(fixture.state.glob("deploy-*"))


@pytest.mark.parametrize("refusal", ["dirty checkout", "deployment source revision differs"])
def test_bound_job_source_retains_clean_commit_gate(fixture, tmp_path, monkeypatch, refusal):
    jobs = tmp_path / "jobs"
    first, second = (jobs / job / "candidate" for job in ("job-1", "job-2"))
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    fixture.data["source_root"] = str(first)
    adapter = TrustedTargetAdapter.from_profile(fixture.profile, fixture.write())
    monkeypatch.setattr(adapter, "_command", fixture.command)
    monkeypatch.setattr(adapter, "_http", fixture.http)
    adapter.bind_candidate_source(second, jobs_root=jobs, job_id="job-2")

    def refuse(path, revision):
        assert (path, revision) == (second, NEW_REV)
        raise ControllerRefusal(refusal)

    monkeypatch.setattr(module, "inspect_clean_commit", refuse)
    with pytest.raises(ControllerRefusal, match=refusal):
        adapter.deploy(NEW, NEW_REV)
    assert not fixture.machine.gate and not fixture.machine.posts
    assert not any("up" in call for call in fixture.machine.calls)
    assert not list(fixture.state.glob("deploy-*"))


def test_pre_effect_refusal_observation_preserves_target(fixture):
    adapter, machine = fixture.adapter, fixture.machine
    (adapter.state / "owner.lock").touch(mode=0o600)
    before = {p.name: p.read_bytes() for p in adapter.state.iterdir()}
    proof = adapter.inspect_pre_effect_refusal(NEW, NEW_REV)
    assert proof == {
        "schema": "marginalia.remediation-pre-effect-refusal/v1",
        "target_id": adapter.data["id"],
        "image": OLD,
        "source_revision": OLD_REV,
        "requested_image": NEW,
        "requested_source_revision": NEW_REV,
        "no_target_mutation": True,
        "ready": True,
    }
    assert machine.image == OLD and not machine.gate and not machine.posts
    assert {p.name: p.read_bytes() for p in adapter.state.iterdir()} == before


@pytest.mark.parametrize(
    "condition",
    [
        "lock-missing",
        "intent",
        "up-intent",
        "history",
        "directory-symlink",
        "changed-image",
        "not-ready",
    ],
)
def test_unproved_pre_effect_refusal_never_releases_custody(fixture, condition):
    adapter, machine = fixture.adapter, fixture.machine
    if condition != "lock-missing":
        (adapter.state / "owner.lock").touch(mode=0o600)
    directory = adapter.state / ("deploy-" + hashlib.sha256(canonical([NEW, NEW_REV])).hexdigest())
    if condition in {"intent", "up-intent", "history"}:
        directory.mkdir()
        (directory / (condition + ".json")).write_text("{}")
    elif condition == "directory-symlink":
        directory.symlink_to(adapter.state, target_is_directory=True)
    elif condition == "changed-image":
        machine.image = NEW
    elif condition == "not-ready":
        machine.ready = False
    with pytest.raises(ControllerRefusal):
        adapter.inspect_pre_effect_refusal(NEW, NEW_REV)
    assert not machine.gate and not machine.posts


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    root = tmp_path / "fixture"
    root.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    (source / "source.py").write_text("FIXED = True\n")
    for name in ("compose.yaml", "fixture.env"):
        (root / name).write_text("FIXED fixture " + name + "\n")
        (root / name).chmod(0o600)
    receipt = tmp_path / "predecessor.json"
    receipt.write_bytes(
        canonical(
            {
                "target_id": "fixture-target",
                "image": OLD,
                "source_revision": OLD_REV,
                "verification": {k: True for k in VERIFY},
            }
        )
    )
    receipt.chmod(0o600)
    p = {
        "schema": "marginalia.remediation-target/v1",
        "id": "fixture-target",
        "kind": "isolated-docker",
        "services": ["web", "worker", "provider"],
        "roles": {"web": "web", "generation": "worker", "provider": "provider"},
        "compose": {
            "project_name": "remediation-fixture",
            "cwd": str(root),
            "env_file": {
                "path": str(root / "fixture.env"),
                "sha256": digest((root / "fixture.env").read_bytes()),
            },
            "files": [
                {
                    "path": str(root / "compose.yaml"),
                    "sha256": digest((root / "compose.yaml").read_bytes()),
                }
            ],
        },
        "fixture_root": str(root),
        "state_root": str(state),
        "source_root": str(source),
        "predecessor": {
            "image": OLD,
            "source_revision": OLD_REV,
            "verification_receipt": {"path": str(receipt), "sha256": digest(receipt.read_bytes())},
        },
        "companions": {"provider_source": PROVIDER, "provider_binary_sha256": BINARY},
        "endpoint": "http://127.0.0.1:4101",
        "verification": {
            "context_id": "remediation:fixture",
            "model_alias": "glm",
            "primary": {"project_id": "project-primary", "session_id": "session-primary"},
            "unrelated": {"project_id": "project-unrelated", "session_id": "session-unrelated"},
            "prompt": "Synthetic parser qualification. Reply in one short sentence.",
        },
        "budgets": {
            "http_timeout_seconds": 1,
            "ready_timeout_seconds": 1,
            "poll_timeout_seconds": 1,
            "max_new_requests": 2,
            "expected_storage_bytes": 1048576,
        },
    }
    profile = tmp_path / "profile.json"

    def write(data=p):
        profile.write_bytes(canonical(data))
        profile.chmod(0o600)
        return digest(profile.read_bytes())

    d = write()
    adapter = TrustedTargetAdapter.from_profile(profile, d)
    clock = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    monkeypatch.setattr(module, "storage_admission", lambda amount: {"fixture": True})
    monkeypatch.setattr(module, "inspect_clean_commit", lambda path, rev: {"source_revision": rev})
    machine = SimpleNamespace(
        image=OLD,
        gate=False,
        active=0,
        calls=[],
        posts=[],
        generations={},
        lost_ack=False,
        unknown=False,
        failed_primary=False,
        ready=True,
        wrong_session=False,
        companion=BINARY[7:],
        source_override=None,
    )
    machine.sessions = {
        i["session_id"]: {
            "id": i["session_id"],
            "project_id": i["project_id"],
            "messages": [
                {"id": "old-user", "role": "user", "content": "Public synthetic baseline"},
                {
                    "id": "old-assistant",
                    "role": "assistant",
                    "content": "Public synthetic response",
                },
            ],
        }
        for i in (p["verification"]["primary"], p["verification"]["unrelated"])
    }
    cfg = {
        "services": {s: {"volumes": [], "ports": []} for s in p["services"]},
        "volumes": {},
        "networks": {},
    }

    def command(*args, **kwargs):
        machine.calls.append(args)
        if args[0] == "compose":
            if "config" in args:
                return canonical(cfg)
            if "ps" in args:
                return (str(p["services"].index(args[-1]) + 1) * 64).encode()
            if "up" in args:
                index = max(i for i, x in enumerate(args) if x == "-f")
                override = json.loads(Path(args[index + 1]).read_bytes())
                machine.image = override["services"]["web"]["image"]
                return b""
        if args[0] == "inspect":
            service = p["services"][int(args[-1][0]) - 1]
            return canonical(
                {
                    "id": args[-1],
                    "image": machine.image,
                    "running": True,
                    "service": service,
                    "project": "remediation-fixture",
                }
            )
        if args[:2] == ("image", "inspect"):
            return canonical(
                {
                    "image": args[-1],
                    "source": machine.source_override or (OLD_REV if args[-1] == OLD else NEW_REV),
                    "provider_source": PROVIDER,
                    "provider_binary": machine.companion,
                }
            )
        if args[0] == "exec":
            script = args[4] if len(args) > 4 else ""
            if script == QUIESCENCE:
                return canonical({"active_or_unproven": machine.active, "closed_count": 0})
            if script == INPUT_CUSTODY:
                q = json.loads(args[5])
                found = [
                    {"request_id": rid, "input_preserved": True}
                    for rid, row in machine.generations.items()
                    if row["body"]["client_request_id"] == q["client_request_id"]
                ]
                return canonical({"matches": found})
            if args[2:5] == ("python3", "-m", "gov_webui.target_maintenance"):
                from gov_webui.target_maintenance import mutate_marker
                from gov_webui.writer_lock import WriterLock

                assert args[6:9] == ("--data-root", "/data", "--marker")
                target_root = tmp_path / "synthetic-target-data"
                mutate_marker(target_root, WriterLock(target_root, create=True), args[5], args[9])
                machine.gate = args[5] == "create"
                return b""
            if "'exists':p.exists()" in script:
                return canonical({"exists": machine.gate, "ours": machine.gate})
        raise AssertionError(("unexpected fixture command", args))

    def http(method, path, body=None):
        u = urlsplit(path)
        if path == "/health/ready":
            return (200 if machine.ready else 503), {
                "status": "ready" if machine.ready else "not_ready",
                "runtime": {"status": "healthy"},
                "deployment": {"build_sha": OLD_REV if machine.image == OLD else NEW_REV},
            }
        if method == "GET" and u.path.startswith("/sessions/"):
            session = copy.deepcopy(machine.sessions[u.path.split("/")[-1]])
            if machine.wrong_session:
                session["project_id"] = "unrelated-user-owned"
            return 200, session
        if method == "POST":
            assert path == "/v1/chat/completions"
            machine.posts.append(copy.deepcopy(body))
            rid = "gen-" + str(len(machine.posts))
            machine.generations[rid] = {"body": copy.deepcopy(body)}
            if not machine.unknown and not (
                machine.failed_primary and body["project_id"] == "project-primary"
            ):
                machine.sessions[body["session_id"]]["messages"] += [
                    {
                        "id": rid + "-user",
                        "role": "user",
                        "content": body["messages"][-1]["content"],
                    },
                    {
                        "id": rid + "-assistant",
                        "role": "assistant",
                        "content": "Synthetic complete reply.",
                    },
                ]
            if machine.lost_ack:
                raise OSError("fixture acknowledgement loss")
            return 202, {
                "outcome": "pending",
                "request_id": rid,
                "client_request_id": body["client_request_id"],
            }
        if method == "GET" and u.path == "/v1/generations":
            q = parse_qs(u.query)
            assert q.get("client_request_id")
            return 200, {
                "generations": [
                    {"request_id": rid, "client_request_id": row["body"]["client_request_id"]}
                    for rid, row in machine.generations.items()
                    if row["body"]["client_request_id"] == q["client_request_id"][0]
                ]
            }
        if method == "GET" and u.path.startswith("/v1/generations/"):
            rid = u.path.split("/")[-1]
            row = machine.generations[rid]
            return 200, {
                "request_id": rid,
                "client_request_id": row["body"]["client_request_id"],
                "outcome": "unknown"
                if machine.unknown
                else "failure"
                if machine.failed_primary and row["body"]["project_id"] == "project-primary"
                else "authored",
                "execution_terminal": False,
            }
        raise AssertionError((method, path))

    monkeypatch.setattr(adapter, "_command", command)
    monkeypatch.setattr(adapter, "_http", http)
    return SimpleNamespace(
        adapter=adapter,
        data=p,
        profile=profile,
        write=write,
        machine=machine,
        config=cfg,
        root=root,
        state=state,
        receipt=receipt,
        http=http,
        command=command,
    )


@pytest.mark.parametrize(
    "variant",
    [
        "extra",
        "kind_type",
        "wrong_kind",
        "bool_budget",
        "too_many_requests",
        "wrong_scope",
        "overlap_projects",
        "nonliteral_origin",
        "remote_isolated",
        "wrong_namespace",
        "config_outside",
        "household_layout",
        "missing_role",
        "credential_url",
        "image_tag",
        "relative_state",
    ],
)
def test_closed_operator_profile_refuses_scope_changes(fixture, variant):
    p = copy.deepcopy(fixture.data)
    if variant == "extra":
        p["model_command"] = "anything"
    elif variant == "kind_type":
        p["kind"] = {}
    elif variant == "wrong_kind":
        p["kind"] = "generic-command"
    elif variant == "bool_budget":
        p["budgets"]["http_timeout_seconds"] = True
    elif variant == "too_many_requests":
        p["budgets"]["max_new_requests"] = 3
    elif variant == "wrong_scope":
        p["verification"]["context_id"] = "household"
    elif variant == "overlap_projects":
        p["verification"]["unrelated"]["project_id"] = p["verification"]["primary"]["project_id"]
    elif variant == "nonliteral_origin":
        p["endpoint"] = "http://example.com:4101"
    elif variant == "remote_isolated":
        p["endpoint"] = "http://192.0.2.30:4101"
    elif variant == "wrong_namespace":
        p["compose"]["project_name"] = "household"
    elif variant == "config_outside":
        p["compose"]["env_file"]["path"] = "/opt/household.env"
    elif variant == "household_layout":
        p["kind"] = "household-compose"
    elif variant == "missing_role":
        p["roles"]["provider"] = "missing"
    elif variant == "credential_url":
        p["endpoint"] = "http://name:secret@127.0.0.1:4101"
    elif variant == "image_tag":
        p["predecessor"]["image"] = "latest"
    else:
        p["state_root"] = "relative"
    d = fixture.write(p)
    with pytest.raises(ControllerRefusal):
        TrustedTargetAdapter.from_profile(fixture.profile, d)


def test_profile_digest_and_single_link_capture_refuse_substitution(fixture, tmp_path):
    with pytest.raises(ControllerRefusal):
        TrustedTargetAdapter.from_profile(fixture.profile, "sha256:" + "0" * 64)
    alias = tmp_path / "profile-alias"
    alias.symlink_to(fixture.profile)
    with pytest.raises(ControllerRefusal):
        TrustedTargetAdapter.from_profile(alias, digest(fixture.profile.read_bytes()))


def test_deploy_verify_two_exact_pairs_duplicate_safe_and_no_data_restore(fixture):
    a = fixture.adapter
    assert a.inspect() == {"image": OLD, "source_revision": OLD_REV, "ready": True}
    result = a.deploy(NEW, NEW_REV)
    assert result["status"] == "DEPLOYED" and not fixture.machine.gate
    assert a.deploy(NEW, NEW_REV) == result
    verified = a.verify(NEW, NEW_REV)
    assert all(verified[k] is True for k in VERIFY)
    assert verified["execution_terminal"] is True
    assert verified["image"] == NEW and verified["source_revision"] == NEW_REV
    assert len(fixture.machine.posts) == 2
    assert a.verify(NEW, NEW_REV) == verified and len(fixture.machine.posts) == 2
    assert {b["project_id"] for b in fixture.machine.posts} == {
        "project-primary",
        "project-unrelated",
    }
    assert all(
        b["messages"][-1]["content"].startswith("Synthetic parser qualification.")
        for b in fixture.machine.posts
    )
    assert not any("down" in c or "rm" in c for c in fixture.machine.calls)


def test_unknown_owner_refuses_before_compose_up_and_releases_only_own_gate(fixture):
    fixture.machine.active = 1
    with pytest.raises(ControllerRefusal):
        fixture.adapter.deploy(NEW, NEW_REV)
    assert fixture.machine.image == OLD and not fixture.machine.gate
    assert not any("up" in c for c in fixture.machine.calls)
    before = len(fixture.machine.calls)
    with pytest.raises(ControllerRefusal):
        fixture.adapter.deploy(NEW, NEW_REV)
    assert len(fixture.machine.calls) == before


@pytest.mark.parametrize(
    "variant",
    ["provider_companion", "source_revision", "dirty_source", "predecessor", "rollback_proof"],
)
def test_deployment_identity_and_rollback_gates_before_mutation(fixture, monkeypatch, variant):
    if variant == "provider_companion":
        fixture.machine.companion = "0" * 64
    elif variant == "source_revision":
        fixture.machine.source_override = "0" * 40
    elif variant == "dirty_source":

        def dirty(*a):
            raise ControllerRefusal("dirty checkout")

        monkeypatch.setattr(module, "inspect_clean_commit", dirty)
    elif variant == "predecessor":
        fixture.machine.image = NEW
    else:
        fixture.receipt.write_text("{}")
    with pytest.raises(ControllerRefusal):
        fixture.adapter.deploy(NEW, NEW_REV)
    assert not fixture.machine.gate and not any("up" in c for c in fixture.machine.calls)


@pytest.mark.parametrize(
    "variant",
    [
        "external_volume",
        "other_named_volume",
        "bind_outside",
        "broad_permissions",
        "host_network",
        "public_port",
        "external_network",
        "secret_outside",
        "volumes_from",
        "extra_service",
    ],
)
def test_isolated_definition_cannot_reuse_household_runtime(fixture, variant):
    s = fixture.config["services"]["web"]
    if variant == "external_volume":
        fixture.config["volumes"] = {"data": {"name": "remediation-fixture_data", "external": True}}
    elif variant == "other_named_volume":
        fixture.config["volumes"] = {"data": {"name": "marginalia_data"}}
    elif variant == "bind_outside":
        s["volumes"] = [{"type": "bind", "source": "/home/user", "target": "/data"}]
    elif variant == "broad_permissions":
        s["privileged"] = True
    elif variant == "host_network":
        s["network_mode"] = "host"
    elif variant == "public_port":
        s["ports"] = [{"host_ip": "0.0.0.0", "published": "4101", "target": 8000}]
    elif variant == "external_network":
        fixture.config["networks"] = {"shared": {"external": True}}
    elif variant == "secret_outside":
        fixture.config["secrets"] = {"key": {"file": "/opt/household/key"}}
    elif variant == "volumes_from":
        s["volumes_from"] = ["household-service"]
    else:
        fixture.config["services"]["household-extra"] = {}
    with pytest.raises(ControllerRefusal):
        fixture.adapter.deploy(NEW, NEW_REV)
    assert not any("up" in c for c in fixture.machine.calls)


def _existing_native_credential_bind(fixture, monkeypatch, tmp_path):
    """Substitute Docker mount metadata; never create or read credential bytes."""
    source = str(tmp_path / "already-bound" / "openrouter-api-key")
    destination = "/run/credentials/marginalia-providerd/openrouter-api-key"
    mount = {"type": "bind", "source": source, "target": destination, "read_only": True}
    actual = [{"Type": "bind", "Source": source, "Destination": destination, "RW": False}]
    fixture.config["services"]["provider"]["volumes"] = [mount]

    def command(*args, **kwargs):
        if args[0] == "inspect" and ".Mounts" in args[2]:
            assert args[-1] == "3" * 64  # Original enrolled provider, never another service.
            fixture.machine.calls.append(args)
            return canonical(actual)
        return fixture.command(*args, **kwargs)

    monkeypatch.setattr(fixture.adapter, "_command", command)
    return mount, actual


@pytest.mark.parametrize("current_image", [OLD, NEW])
def test_existing_native_credential_bind_retained_only_on_original_provider(
    fixture, monkeypatch, tmp_path, current_image
):
    _existing_native_credential_bind(fixture, monkeypatch, tmp_path)
    fixture.machine.image = current_image
    if current_image == NEW:
        attempt = fixture.state / "deploy-fixture"
        attempt.mkdir()
        (attempt / "up-intent.json").write_bytes(canonical({"image": NEW}))
        (attempt / "up-intent.json").chmod(0o600)
    assert fixture.adapter._config() == fixture.config
    assert any(c[0] == "inspect" and ".Mounts" in c[2] for c in fixture.machine.calls)
    assert not any("up" in c for c in fixture.machine.calls)


@pytest.mark.parametrize(
    "variant",
    [
        "web_role",
        "generation_role",
        "wrong_destination",
        "wrong_source",
        "writable",
        "missing_readonly",
        "duplicate_compose",
        "duplicate_actual",
        "actual_other_source",
        "actual_other_destination",
        "actual_writable",
        "actual_wrong_type",
        "unbound",
        "unknown_image",
        "candidate_without_intent",
        "candidate_wrong_intent",
        "other_outside_bind",
        "source_symlink",
        "parent_symlink",
    ],
)
def test_native_credential_exception_refuses_unbound_or_changed_authority(
    fixture, monkeypatch, tmp_path, variant
):
    mount, actual = _existing_native_credential_bind(fixture, monkeypatch, tmp_path)
    provider = fixture.config["services"]["provider"]
    if variant in {"web_role", "generation_role"}:
        role = "web" if variant == "web_role" else "worker"
        provider["volumes"] = []
        fixture.config["services"][role]["volumes"] = [mount]
    elif variant == "wrong_destination":
        mount["target"] = "/run/credentials/other-key"
    elif variant == "wrong_source":
        mount["source"] = str(tmp_path / "other-existing-key")
    elif variant == "writable":
        mount["read_only"] = False
    elif variant == "missing_readonly":
        del mount["read_only"]
    elif variant == "duplicate_compose":
        provider["volumes"].append(copy.deepcopy(mount))
    elif variant == "duplicate_actual":
        actual.append(copy.deepcopy(actual[0]))
    elif variant == "actual_other_source":
        actual[0]["Source"] = str(tmp_path / "different-original-key")
    elif variant == "actual_other_destination":
        actual[0]["Destination"] = "/run/credentials/other-key"
    elif variant == "actual_writable":
        actual[0]["RW"] = True
    elif variant == "actual_wrong_type":
        actual[0]["Type"] = "volume"
    elif variant == "unbound":
        actual.clear()
    elif variant == "unknown_image":
        fixture.machine.image = "sha256:" + "f" * 64
    elif variant in {"candidate_without_intent", "candidate_wrong_intent"}:
        fixture.machine.image = NEW
        if variant == "candidate_wrong_intent":
            attempt = fixture.state / "deploy-fixture"
            attempt.mkdir()
            (attempt / "up-intent.json").write_bytes(canonical({"image": OLD}))
            (attempt / "up-intent.json").chmod(0o600)
    elif variant == "source_symlink":
        source = Path(mount["source"])
        source.parent.mkdir()
        source.symlink_to(tmp_path / "public-metadata-only")
    elif variant == "parent_symlink":
        Path(mount["source"]).parent.symlink_to(tmp_path)
    else:
        provider["volumes"].append(
            {
                "type": "bind",
                "source": str(tmp_path / "unrelated"),
                "target": "/unrelated",
                "read_only": True,
            }
        )
    with pytest.raises(ControllerRefusal):
        fixture.adapter._config()
    assert not any("up" in c for c in fixture.machine.calls)


def test_lost_acknowledgement_recovers_exact_client_request_without_repost(fixture):
    fixture.adapter.deploy(NEW, NEW_REV)
    fixture.machine.lost_ack = True
    verified = fixture.adapter.verify(NEW, NEW_REV)
    assert all(verified[k] for k in VERIFY)
    assert len(fixture.machine.posts) == 2
    assert fixture.adapter.verify(NEW, NEW_REV) == verified and len(fixture.machine.posts) == 2


def test_pending_unknown_is_not_authored_and_never_replayed(fixture):
    fixture.adapter.deploy(NEW, NEW_REV)
    fixture.machine.unknown = True
    verified = fixture.adapter.verify(NEW, NEW_REV)
    assert verified["reproducer_passed"] is False and verified["unrelated_project_passed"] is False
    assert verified["history_preserved"] is True and verified["input_preserved"] is True
    assert verified["execution_terminal"] is False
    assert len(fixture.machine.posts) == 2
    assert fixture.adapter.verify(NEW, NEW_REV) == verified and len(fixture.machine.posts) == 2


def test_predeployment_history_loss_is_detected_before_probe(fixture):
    fixture.adapter.deploy(NEW, NEW_REV)
    fixture.machine.sessions["session-primary"]["messages"] = []
    verified = fixture.adapter.verify(NEW, NEW_REV)
    assert verified["history_preserved"] is False and not fixture.machine.posts


def test_wrong_session_project_binding_prevents_household_read_write(fixture):
    fixture.machine.wrong_session = True
    with pytest.raises(ControllerRefusal):
        fixture.adapter.deploy(NEW, NEW_REV)
    assert not fixture.machine.posts and not fixture.machine.gate


def test_failed_verification_then_exact_rollback_preserves_added_pairs(fixture):
    a = fixture.adapter
    a.deploy(NEW, NEW_REV)
    fixture.machine.failed_primary = True
    verified = a.verify(NEW, NEW_REV)
    before = copy.deepcopy(fixture.machine.sessions)
    assert verified["reproducer_passed"] is False and verified["unrelated_project_passed"] is True
    assert verified["history_preserved"] is True and verified["input_preserved"] is True
    rolled = a.rollback(OLD)
    assert (
        rolled["status"] == "ROLLED_BACK"
        and fixture.machine.image == OLD
        and not fixture.machine.gate
    )
    assert fixture.machine.sessions == before
    assert a.rollback(OLD) == rolled
    with pytest.raises(ControllerRefusal):
        a.rollback("sha256:" + "f" * 64)


def test_recorded_uncertain_compose_effect_is_not_repeated(fixture, monkeypatch):
    original = fixture.adapter._up

    def lose_after_up(*a):
        original(*a)
        raise OSError("local supervisor loss fixture")

    monkeypatch.setattr(fixture.adapter, "_up", lose_after_up)
    with pytest.raises(OSError):
        fixture.adapter.deploy(NEW, NEW_REV)
    assert fixture.machine.image == NEW and fixture.machine.gate
    up_count = sum("up" in c for c in fixture.machine.calls)
    with pytest.raises(ControllerRefusal):
        fixture.adapter.deploy(NEW, NEW_REV)
    assert sum("up" in c for c in fixture.machine.calls) == up_count
    monkeypatch.setattr(fixture.adapter, "_up", original)
    assert fixture.adapter.rollback(OLD)["status"] == "ROLLED_BACK"
    assert not fixture.machine.gate


@pytest.mark.parametrize(
    "state", ["queued", "reserved", "unknown_unproven", "unknown_closed", "wrong_native"]
)
def test_fixed_quiescence_script_reads_actual_sqlite_without_schema_or_outcome_writes(
    tmp_path, monkeypatch, capsys, state
):
    import base64
    import sqlite3
    from gov_webui.generation_store import GenerationStore
    from gov_webui import generation_worker, ag_provider_gateway

    contexts = tmp_path / "contexts"
    path = contexts / "fixture/marginalia/generation.sqlite"
    store = GenerationStore(path, writer_lock=generation_writer_lock(path))
    request = store.create_request(
        client_request_id="fixed-client",
        project_id="fixed-project",
        session_id="fixed-session",
        expected_revision=0,
        canon_fingerprint="sha256:canon",
        guidance_fingerprint="sha256:guidance",
        original_model="glm",
        original_route="openrouter",
        request={"messages": [{"role": "user", "content": "Synthetic exact input."}]},
    ).request
    provider = "sha256:" + "f" * 64
    raw = canonical({"event": "transport_failure", "class": "other"})
    if state != "queued":
        dispatch = store.reserve_dispatch(request.id)
        if state != "reserved":
            store.mark_executing(dispatch.id, provider)
            store.mark_unknown(dispatch.id, "Typed unknown fixture")
        if state in {"unknown_closed", "wrong_native"}:
            store.record_execution_closure(
                dispatch.id,
                provider_dispatch=provider,
                exact_event_stream=digest(raw),
                event_stream=raw,
            )
    original_connect = sqlite3.connect

    def snapshot():
        c = original_connect(path.as_uri() + "?mode=ro", uri=True)
        try:
            return [
                c.execute("SELECT * FROM " + table).fetchall()
                for table in ("logical_request", "dispatch", "generation_event")
            ]
        finally:
            c.close()

    before = snapshot()
    connections = []
    native = []

    def connect(database, **kwargs):
        assert str(database).endswith("?mode=ro") and kwargs == {"uri": True}
        c = original_connect(database, **kwargs)
        connections.append(c)
        return c

    monkeypatch.setattr(sqlite3, "connect", connect)
    cfg = SimpleNamespace(
        contexts_root=contexts,
        providerctl=Path("/fixture/ctl"),
        providerctl_config=Path("/fixture/config"),
        model_config=Path("/fixture/model"),
    )
    monkeypatch.setattr(
        generation_worker.WorkerConfig, "from_environment", classmethod(lambda cls: cfg)
    )

    class ReadOnlyNative:
        def __init__(self, *args):
            pass

        def _invoke(self, command, request, **kwargs):
            assert command == "call" and request == {
                "method": "fetch_inference",
                "dispatch": provider,
            }
            native.append(request)
            return {
                "response": {
                    "kind": "inference",
                    "dispatch": provider,
                    "exact_event_stream": digest(raw)
                    if state != "wrong_native"
                    else "sha256:" + "0" * 64,
                    "event_stream": base64.b64encode(raw).decode(),
                }
            }

        def _ok_response(self, result):
            return result["response"]

    monkeypatch.setattr(ag_provider_gateway, "AgProviderGateway", ReadOnlyNative)
    exec(QUIESCENCE, {"__name__": "fixed_trusted_quiescence"})
    result = json.loads(capsys.readouterr().out)
    assert result["active_or_unproven"] == (0 if state == "unknown_closed" else 1)
    assert result["closed_count"] == (1 if state == "unknown_closed" else 0)
    assert snapshot() == before
    assert len(native) == (1 if state in {"unknown_closed", "wrong_native"} else 0)
    for c in connections:
        with pytest.raises(sqlite3.ProgrammingError):
            c.execute("SELECT 1")


def test_http_redirect_is_denied_before_second_request(fixture):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    second_hits = []

    class Second(BaseHTTPRequestHandler):
        def do_GET(self):
            second_hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    second = ThreadingHTTPServer(("127.0.0.1", 0), Second)

    class First(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header(
                "Location", "http://127.0.0.1:" + str(second.server_port) + "/unadmitted"
            )
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    first = ThreadingHTTPServer(("127.0.0.1", 0), First)
    threads = [
        threading.Thread(target=server.serve_forever, daemon=True) for server in (first, second)
    ]
    for thread in threads:
        thread.start()
    try:
        fixture.adapter.data["endpoint"] = "http://127.0.0.1:" + str(first.server_port)
        with pytest.raises(ControllerRefusal, match="before a second request"):
            TrustedTargetAdapter._http(fixture.adapter, "GET", "/health/ready")
        assert second_hits == []
    finally:
        for server in (first, second):
            server.shutdown()
            server.server_close()
        for thread in threads:
            thread.join(timeout=2)


def test_cached_verification_cannot_claim_current_identity_after_transition(fixture):
    fixture.adapter.deploy(NEW, NEW_REV)
    fixture.adapter.verify(NEW, NEW_REV)
    fixture.machine.image = OLD
    with pytest.raises(ControllerRefusal, match="historical"):
        fixture.adapter.verify(NEW, NEW_REV)
    assert len(fixture.machine.posts) == 2


def test_closed_unknown_probe_is_terminal_failure_with_preserved_input(fixture, monkeypatch):
    fixture.adapter.deploy(NEW, NEW_REV)
    fixture.machine.unknown = True
    original = fixture.adapter._http

    def closed(method, path, body=None):
        status, payload = original(method, path, body)
        if path.startswith("/v1/generations/"):
            payload["execution_terminal"] = True
        return status, payload

    monkeypatch.setattr(fixture.adapter, "_http", closed)
    result = fixture.adapter.verify(NEW, NEW_REV)
    assert result["execution_terminal"] is True and result["reproducer_passed"] is False
    assert result["input_preserved"] is True and result["history_preserved"] is True


@pytest.mark.parametrize("operation", ["deploy", "rollback"])
def test_household_mutation_refuses_without_complete_admission_fence(fixture, operation):
    fixture.adapter.data["kind"] = "household-compose"
    with pytest.raises(ControllerRefusal, match="admitted execution context"):
        if operation == "deploy":
            fixture.adapter.deploy(NEW, NEW_REV)
        else:
            fixture.adapter.rollback(OLD)
    assert not fixture.machine.calls and not fixture.machine.posts and not fixture.machine.gate


def held_verification_files(fixture):
    return {
        str(p): p.read_bytes()
        for p in fixture.state.rglob("*.json")
        if p.name
        in {
            "result.json",
            "primary-result.json",
            "unrelated-result.json",
            "primary-intent.json",
            "unrelated-intent.json",
            "primary-admission.json",
            "unrelated-admission.json",
        }
    }


def finish_original_generations(fixture):
    fixture.machine.unknown = False
    for rid, row in fixture.machine.generations.items():
        body = row["body"]
        fixture.machine.sessions[body["session_id"]]["messages"] += [
            {"id": rid + "-user", "role": "user", "content": body["messages"][-1]["content"]},
            {"id": rid + "-assistant", "role": "assistant", "content": "Synthetic complete reply."},
        ]


def test_pending_original_completion_inspection_is_get_only_and_keeps_old_facts(
    fixture, monkeypatch
):
    a = fixture.adapter
    a.deploy(NEW, NEW_REV)
    fixture.machine.unknown = True
    original = a.verify(NEW, NEW_REV)
    held = held_verification_files(fixture)
    assert original["execution_terminal"] is False
    finish_original_generations(fixture)
    reads = []
    http = a._http

    def readonly(method, path, body=None):
        assert method == "GET"
        reads.append(path)
        return http(method, path, body)

    monkeypatch.setattr(a, "_http", readonly)
    completed = a.inspect_verification(NEW, NEW_REV)
    assert all(completed[k] for k in VERIFY)
    assert completed["execution_terminal"] is True and completed["verification_complete"] is True
    assert completed["requires_new_authority"] is False and len(fixture.machine.posts) == 2
    assert held_verification_files(fixture) == held
    assert sum("/v1/generations/" in p for p in reads) == 2
    assert a.verify(NEW, NEW_REV) == completed and a.inspect_verification(NEW, NEW_REV) == completed
    assert len(fixture.machine.posts) == 2 and held_verification_files(fixture) == held
    assert list(fixture.state.rglob("verification-observation-*.json"))


def test_lost_acknowledgement_original_closed_unknown_inspects_same_client_ids(
    fixture, monkeypatch
):
    a = fixture.adapter
    a.deploy(NEW, NEW_REV)
    fixture.machine.unknown = True
    fixture.machine.lost_ack = True
    a.verify(NEW, NEW_REV)
    held = held_verification_files(fixture)
    before_ids = {r["body"]["client_request_id"] for r in fixture.machine.generations.values()}
    http = a._http
    queries = []

    def closed_read(method, path, body=None):
        assert method == "GET"
        status, payload = http(method, path, body)
        if path.startswith("/v1/generations?"):
            queries.append(parse_qs(urlsplit(path).query)["client_request_id"][0])
        if path.startswith("/v1/generations/"):
            payload["execution_terminal"] = True
        return status, payload

    monkeypatch.setattr(a, "_http", closed_read)
    closed = a.inspect_verification(NEW, NEW_REV)
    assert closed["execution_terminal"] is True and closed["verification_complete"] is True
    assert closed["reproducer_passed"] is False and closed["unrelated_project_passed"] is False
    assert closed["history_preserved"] is True and closed["input_preserved"] is True
    assert set(queries) == before_ids and len(fixture.machine.posts) == 2
    assert held_verification_files(fixture) == held


def test_loss_between_primary_and_unrelated_requires_new_authority_without_post(
    fixture, monkeypatch
):
    a = fixture.adapter
    a.deploy(NEW, NEW_REV)
    probe = a._probe

    def die_before_unrelated(label, *args):
        if label == "unrelated":
            raise OSError("exact controller loss before second admission")
        return probe(label, *args)

    monkeypatch.setattr(a, "_probe", die_before_unrelated)
    with pytest.raises(OSError):
        a.verify(NEW, NEW_REV)
    assert len(fixture.machine.posts) == 1
    held = held_verification_files(fixture)
    http = a._http

    def readonly(method, *args):
        assert method == "GET"
        return http(method, *args)

    monkeypatch.setattr(a, "_http", readonly)
    result = a.inspect_verification(NEW, NEW_REV)
    assert result["execution_terminal"] is True and result["verification_complete"] is False
    assert (
        result["requires_new_authority"] is True
        and result["diagnostic_code"] == "unsubmitted_probe_requires_new_authority"
    )
    assert result["reproducer_passed"] is True and result["unrelated_project_passed"] is False
    assert result["history_preserved"] is True and result["input_preserved"] is True
    assert a.verify(NEW, NEW_REV) == result and len(fixture.machine.posts) == 1
    assert held_verification_files(fixture) == held


def test_unsubmitted_second_probe_with_active_first_stays_unproven(fixture, monkeypatch):
    a = fixture.adapter
    a.deploy(NEW, NEW_REV)
    fixture.machine.unknown = True
    probe = a._probe

    def stop(label, *args):
        if label == "unrelated":
            raise OSError("before second probe")
        return probe(label, *args)

    monkeypatch.setattr(a, "_probe", stop)
    with pytest.raises(OSError):
        a.verify(NEW, NEW_REV)
    result = a.inspect_verification(NEW, NEW_REV)
    assert result["execution_terminal"] is False and result["requires_new_authority"] is True
    assert result["verification_complete"] is False and len(fixture.machine.posts) == 1


def test_pure_inspection_before_any_probe_refuses_without_state_creation(fixture):
    fixture.adapter.deploy(NEW, NEW_REV)
    before = {str(p): p.read_bytes() for p in fixture.state.rglob("*") if p.is_file()}
    with pytest.raises(ControllerRefusal, match="existing verification state"):
        fixture.adapter.inspect_verification(NEW, NEW_REV)
    assert not fixture.machine.posts
    assert {str(p): p.read_bytes() for p in fixture.state.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("missing", ["owner_lock", "state_directory", "empty_verification"])
def test_pure_inspection_missing_custody_creates_nothing(fixture, monkeypatch, missing):
    a = fixture.adapter
    if missing == "state_directory":
        fixture.state.rmdir()
    elif missing == "empty_verification":
        (fixture.state / "owner.lock").write_bytes(b"")
        a._verification_directory(NEW, NEW_REV).mkdir()
    before = {str(p): p.read_bytes() for p in fixture.state.parent.rglob("*") if p.is_file()}

    def no_call(*args):
        raise AssertionError("Missing custody cannot inspect target or submit work")

    monkeypatch.setattr(a, "inspect", no_call)
    monkeypatch.setattr(a, "_http", no_call)
    with pytest.raises(ControllerRefusal, match="existing"):
        a.inspect_verification(NEW, NEW_REV)
    assert {
        str(p): p.read_bytes() for p in fixture.state.parent.rglob("*") if p.is_file()
    } == before
    assert not fixture.machine.calls and not fixture.machine.posts
    assert fixture.state.exists() == (missing != "state_directory")


@pytest.mark.parametrize(
    "variant", ["image", "readiness", "request_id", "session_id", "client_request_id"]
)
def test_inspection_refuses_target_or_original_generation_substitution(
    fixture, monkeypatch, variant
):
    a = fixture.adapter
    a.deploy(NEW, NEW_REV)
    fixture.machine.unknown = True
    a.verify(NEW, NEW_REV)
    http = a._http
    if variant == "image":
        fixture.machine.image = OLD
    elif variant == "readiness":
        fixture.machine.ready = False
    else:

        def substitute(method, path, body=None):
            assert method == "GET"
            status, payload = http(method, path, body)
            if path.startswith("/v1/generations/"):
                payload[variant] = "different-original-binding"
            return status, payload

        monkeypatch.setattr(a, "_http", substitute)
    with pytest.raises(ControllerRefusal):
        a.inspect_verification(NEW, NEW_REV)
    assert len(fixture.machine.posts) == 2


def test_actual_loopback_pending_to_authored_inspection_never_posts(fixture, monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    a = fixture.adapter
    a.deploy(NEW, NEW_REV)
    fixture.machine.unknown = True
    a.verify(NEW, NEW_REV)
    held = held_verification_files(fixture)
    finish_original_generations(fixture)
    calls = []

    class LocalReads(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(("GET", self.path))
            status, payload = fixture.http("GET", self.path)
            raw = canonical(payload)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            calls.append(("POST", self.path))
            self.send_response(405)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), LocalReads)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        a.data["endpoint"] = "http://127.0.0.1:" + str(server.server_port)
        # Enrolled identity/readiness mechanics are the original fixture. All
        # generation/session reads use a real loopback HTTP server here.
        monkeypatch.setattr(
            a, "inspect", lambda: {"image": NEW, "source_revision": NEW_REV, "ready": True}
        )
        monkeypatch.setattr(a, "_http", lambda *args: TrustedTargetAdapter._http(a, *args))
        result = a.inspect_verification(NEW, NEW_REV)
        assert all(result[k] for k in VERIFY) and result["execution_terminal"] is True
        assert calls and all(method == "GET" for method, path in calls)
        assert sum("/v1/generations/" in path for method, path in calls) == 2
        assert held_verification_files(fixture) == held and len(fixture.machine.posts) == 2
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def household_profile(p):
    p = copy.deepcopy(p)
    p["kind"] = "household-compose"
    p["fixture_root"] = None
    p["services"] = list(module.HOUSEHOLD)
    p["roles"] = {
        "web": "marginalia",
        "generation": "marginalia-generation",
        "provider": "marginalia-providerd",
    }
    p["source_root"] = "/srv/marginalia-jobs/job-1/source"
    p["state_root"] = "/srv/marginalia-remediation-state"
    p["compose"]["cwd"] = "/srv/marginalia-stack"
    p["compose"]["env_file"]["path"] = "/srv/marginalia-stack/.env.ag-ng"
    paths = [
        "/srv/marginalia-stack/compose.ag-ng-base.yaml",
        "/srv/marginalia-stack/compose.ag-ng-overlay.yaml",
        "/srv/marginalia-releases/qualified/base/compose.candidate.yaml",
        "/srv/marginalia-releases/qualified/web1/compose.web-new.yaml",
        "/srv/marginalia-releases/qualified/web2/compose.web-new.yaml",
    ]
    p["compose"]["files"] = [{"path": path, "sha256": BINARY} for path in paths]
    peers = {s: {"image": NEW, "source_revision": NEW_REV} for s in module.HOUSEHOLD}
    peers["marginalia"] = {"image": OLD, "source_revision": OLD_REV}
    p["household"] = {
        "schema": "marginalia.household-installation/v2",
        "release_root": "/srv/marginalia-releases",
        "admission": {
            "path": "/srv/marginalia-stack/remediation/admission.json",
            "sha256": BINARY,
        },
        "runtime_correspondence_sha256": BINARY,
        "service_profiles": {s: BINARY for s in module.HOUSEHOLD},
        "predecessor_artifacts": peers,
    }
    return p


def test_household_exact_five_overlay_mixed_predecessor_profile(fixture):
    adapter, machine, p, write = (
        fixture.adapter,
        fixture.machine,
        fixture.data,
        fixture.write,
    )
    installed = household_profile(p)
    module.TrustedTargetAdapter._validate(installed)
    for case in (
        "extra_overlay",
        "outside_overlay",
        "relocated_base",
        "relocated_environment",
        "release_root_is_source",
        "release_root_too_broad",
        "release_root_beside_source",
        "release_root_is_state",
        "installation_inside_source",
        "web_predecessor",
        "extra_service",
        "missing_peer",
    ):
        changed = copy.deepcopy(installed)
        if case == "extra_overlay":
            changed["compose"]["files"].append(changed["compose"]["files"][-1])
        if case == "outside_overlay":
            changed["compose"]["files"][2]["path"] = "/tmp/compose.candidate.yaml"
        if case == "relocated_base":
            changed["compose"]["files"][0]["path"] = "/srv/other/compose.ag-ng-base.yaml"
        if case == "relocated_environment":
            changed["compose"]["env_file"]["path"] = "/srv/other/.env.ag-ng"
        if case == "release_root_is_source":
            changed["household"]["release_root"] = changed["source_root"]
        if case == "release_root_too_broad":
            changed["household"]["release_root"] = "/srv"
        if case == "release_root_beside_source":
            changed["household"]["release_root"] = str(
                Path(changed["source_root"]).parent / "mechanics"
            )
        if case == "release_root_is_state":
            changed["household"]["release_root"] = changed["state_root"]
        if case == "installation_inside_source":
            changed["compose"]["cwd"] = changed["source_root"] + "/deploy"
        if case == "web_predecessor":
            changed["household"]["predecessor_artifacts"]["marginalia"]["image"] = NEW
        if case == "extra_service":
            changed["services"].append("alternate-worker")
        if case == "missing_peer":
            changed["household"]["predecessor_artifacts"].pop("marginalia-backup")
        with pytest.raises(ControllerRefusal):
            module.TrustedTargetAdapter._validate(changed)


def test_household_inspect_preserves_actual_role_artifacts(fixture, monkeypatch):
    adapter, machine, p, write = (
        fixture.adapter,
        fixture.machine,
        fixture.data,
        fixture.write,
    )
    adapter.data = household_profile(p)
    mapping = adapter.data["household"]["predecessor_artifacts"]
    rows = {
        s: {"id": str(i + 1) * 64, "image": a["image"], "running": True}
        for i, (s, a) in enumerate(mapping.items())
    }
    monkeypatch.setattr(adapter, "_current", lambda: None)
    monkeypatch.setattr(adapter, "_containers", lambda: rows)
    monkeypatch.setattr(
        adapter,
        "_image",
        lambda image: {"source": OLD_REV if image == OLD else NEW_REV},
    )
    monkeypatch.setattr(
        adapter,
        "_http",
        lambda *args: (
            200,
            {
                "status": "ready",
                "runtime": {"status": "healthy"},
                "deployment": {"build_sha": OLD_REV},
            },
        ),
    )
    assert adapter.inspect() == {
        "image": OLD,
        "source_revision": OLD_REV,
        "ready": True,
    }
    rows["marginalia-backup"]["image"] = "sha256:" + "e" * 64
    with pytest.raises(ControllerRefusal):
        adapter.inspect()


def test_household_no_activation_without_live_cut_and_owner_proof(fixture):
    adapter, machine, p, write = (
        fixture.adapter,
        fixture.machine,
        fixture.data,
        fixture.write,
    )
    adapter.data = household_profile(p)
    before = list(machine.calls)
    with pytest.raises(ControllerRefusal, match="admitted execution context"):
        adapter.deploy(NEW, NEW_REV)
    with pytest.raises(ControllerRefusal, match="admitted execution context"):
        adapter.rollback(OLD)
    assert machine.calls == before


def test_household_admission_reads_exact_held_slot_no_registry_creation(
    fixture, monkeypatch, tmp_path
):
    import sqlite3
    from gov_webui import remediation_retirement

    adapter = fixture.adapter
    adapter.data = household_profile(fixture.data)
    descriptor = {
        "registry_path": str(tmp_path / "registry.sqlite"),
        "worker_state_root": str(tmp_path / "worker"),
    }
    path = tmp_path / "admission.json"
    path.write_bytes(canonical(descriptor))
    path.chmod(0o600)
    adapter.data["household"]["admission"] = {
        "path": str(path),
        "sha256": digest(path.read_bytes()),
    }
    monkeypatch.setattr(adapter, "_current", lambda: None)
    monkeypatch.setattr(
        remediation_retirement,
        "inspect_installed_worker",
        lambda d: {
            "admission_sha256": digest(canonical(d)),
            "policy_digest": BINARY,
            "config_sha256": BINARY,
        },
    )
    with pytest.raises(sqlite3.OperationalError):
        adapter.inspect_household_admission(inspection=True)
    assert not Path(descriptor["registry_path"]).exists()
    with sqlite3.connect(descriptor["registry_path"]) as c:
        c.executescript(
            "CREATE TABLE coding_slot(action_id TEXT);CREATE TABLE deploy_slot(action_id TEXT);CREATE TABLE actions(action_id TEXT,job_id TEXT,owner_id TEXT,owner_generation INTEGER,kind TEXT,state TEXT);CREATE TABLE jobs(job_id TEXT,policy_digest TEXT);"
        )
        c.execute("INSERT INTO jobs VALUES (?,?)", ("job", BINARY))
        c.execute(
            "INSERT INTO actions VALUES (?,?,?,?,?,?)",
            ("action", "job", "owner", 2, "deploy", "INTENDED"),
        )
        c.execute("INSERT INTO deploy_slot VALUES (?)", ("action",))
    admission_root = Path(descriptor["worker_state_root"]) / "jobs" / "job"
    admission_root.mkdir(parents=True)
    admission = {
        "schema": "marginalia.remediation-operator-admission/v1",
        "job_id": "job",
        "policy_digest": BINARY,
        "worker_configuration_digest": BINARY,
    }
    admission_path = admission_root / "admission.json"
    admission_path.write_bytes(canonical(admission))
    admission_path.chmod(0o600)
    before = Path(descriptor["registry_path"]).read_bytes()
    assert adapter.inspect_household_admission(inspection=True)["effect"]["action_id"] == "action"
    assert Path(descriptor["registry_path"]).read_bytes() == before
    admission_path.write_bytes(canonical({**admission, "worker_configuration_digest": NEW}))
    with pytest.raises(ControllerRefusal, match="full worker configuration"):
        adapter.inspect_household_admission(inspection=True)
    assert Path(descriptor["registry_path"]).read_bytes() == before
    admission_path.write_bytes(canonical(admission))
    with sqlite3.connect(descriptor["registry_path"]) as c:
        c.execute("INSERT INTO coding_slot VALUES (?)", ("pending-coding",))
    with pytest.raises(ControllerRefusal, match="coding effect"):
        adapter.inspect_household_admission(inspection=True)
    with sqlite3.connect(descriptor["registry_path"]) as c:
        c.execute("DELETE FROM coding_slot")
        c.execute("UPDATE actions SET state='UNCERTAIN'")
    with pytest.raises(ControllerRefusal, match="admitted execution context"):
        adapter.inspect_household_admission()


def test_household_verification_action_ids_do_not_reuse_previous_probe(fixture):
    adapter = fixture.adapter
    adapter.data = household_profile(fixture.data)
    adapter._execution_context = SimpleNamespace(
        plan=SimpleNamespace(action_kind="verify", action_id="a" * 64)
    )
    first = adapter._verification_directory(NEW, NEW_REV)
    adapter._execution_context.plan.action_id = "b" * 64
    second = adapter._verification_directory(NEW, NEW_REV)
    assert first != second and first.parent == second.parent == adapter.state
    adapter._execution_context = None
    with pytest.raises(ControllerRefusal, match="admitted verify action"):
        adapter._verification_directory(NEW, NEW_REV)
    assert not fixture.machine.posts


def test_household_probe_rechecks_owner_after_durable_intent_before_post(fixture):
    adapter = fixture.adapter
    adapter.data["kind"] = "household-compose"

    def lost_owner(plan, *, current):
        assert current is True
        raise ControllerRefusal("verifier owner changed")

    adapter._execution_context = SimpleNamespace(
        plan=SimpleNamespace(action_kind="verify"), config=SimpleNamespace(validate_plan=lost_owner)
    )
    d = adapter.state / "own-verify"
    with pytest.raises(ControllerRefusal, match="owner changed"):
        adapter._probe("primary", NEW, NEW_REV, d)
    assert (d / "primary-intent.json").exists()
    assert not fixture.machine.posts
