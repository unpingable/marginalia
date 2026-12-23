"""Native transition custody is independent of process exit and provider locks."""

import json
from pathlib import Path

import pytest

from gov_webui.native_writer import (
    NativeTransition,
    NativeHandoff,
    NativeHandoffError,
    pending_native_intents,
    native_verification_ready,
)
from gov_webui.writer_lock import WriterLock


def transition(root, **kwargs):
    return NativeTransition(
        WriterLock(root, create=True),
        project_id="project",
        request_id="request",
        dispatch_id="dispatch",
        request_digest="digest",
        plan_id="plan",
        operation="dispatch",
        timeout_seconds=2,
        **kwargs,
    )


@pytest.mark.parametrize("failure", ["missing", "mismatch", "expired", "nonzero", "released"])
def test_failed_handoff_retains_intent(tmp_path, failure):
    with transition(tmp_path) as owner:
        env = owner.environment()
        client_env = json.loads(env["MARGINALIA_NATIVE_HANDOFF"])
        if failure == "missing":
            with pytest.raises(NativeHandoffError):
                NativeHandoff.from_environment("plan", "digest", "dispatch", environment={})
        elif failure == "mismatch":
            with pytest.raises(NativeHandoffError):
                NativeHandoff.from_environment("other-plan", "digest", "dispatch", environment=env)
        elif failure == "expired":
            client_env["expires_at"] = 0
            env["MARGINALIA_NATIVE_HANDOFF"] = json.dumps(client_env)
            with pytest.raises(NativeHandoffError):
                NativeHandoff.from_environment("plan", "digest", "dispatch", environment=env)
        else:
            client = NativeHandoff.from_environment("plan", "digest", "dispatch", environment=env)
            if failure == "released":
                client.release("execute")
            # An executor's nonzero exit never sends its successful finish handshake.
        owner.command_finished(returncode=0)
    assert pending_native_intents(tmp_path)
    assert not native_verification_ready(tmp_path)


def test_no_intents_is_read_only(tmp_path):
    assert native_verification_ready(tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_handoff_reacquisition_excludes_observer_and_metadata_is_private(tmp_path):
    with transition(tmp_path) as owner:
        env = owner.environment()
        client = NativeHandoff.from_environment("plan", "digest", "dispatch", environment=env)
        assert "MARGINALIA_NATIVE_HANDOFF" not in env
        with client.provider_segment("execute"):
            with WriterLock(tmp_path, create=False, timeout_seconds=0.1).exclusive():
                assert not native_verification_ready(tmp_path)
        from gov_webui.writer_lock import WriterLockTimeout

        with pytest.raises(WriterLockTimeout):
            with WriterLock(tmp_path, create=False, timeout_seconds=0.05).exclusive():
                pass
        client.finish()
        owner.command_finished(returncode=0)
    # A successful child exit is still not independent durable closure proof.
    intents = pending_native_intents(tmp_path)
    assert len(intents) == 1 and intents[0]["phase"] == "local_finished"
    payload = json.dumps(intents)
    assert "token" not in payload and "socket" not in payload
    assert not native_verification_ready(tmp_path)


def test_crashed_intent_needs_recovery_and_fresh_proof(tmp_path):
    from gov_webui.native_writer import clear_closed_intents

    with transition(tmp_path) as owner:
        owner.set_process(2**30)  # A vanished native session, not elapsed-time evidence.
        client = NativeHandoff.from_environment(
            "plan", "digest", "dispatch", environment=owner.environment()
        )
        client.release("execute")
        owner.command_finished(returncode=0)
    kwargs = dict(
        project_id="project", request_id="request", dispatch_id="dispatch", plan_id="plan"
    )
    clear_closed_intents(WriterLock(tmp_path, create=False), **kwargs, prove_closed=lambda: True)
    assert not native_verification_ready(tmp_path)
    clear_closed_intents(
        WriterLock(tmp_path, create=False), **kwargs, recovered=True, prove_closed=lambda: False
    )
    assert not native_verification_ready(tmp_path)
    clear_closed_intents(
        WriterLock(tmp_path, create=False), **kwargs, recovered=True, prove_closed=lambda: True
    )
    assert native_verification_ready(tmp_path)


def test_provider_exception_reacquires_before_local_handling(tmp_path):
    from gov_webui.writer_lock import WriterLockTimeout

    with transition(tmp_path) as owner:
        client = NativeHandoff.from_environment(
            "plan", "digest", "dispatch", environment=owner.environment()
        )
        with pytest.raises(ValueError, match="provider fixture"):
            with client.provider_segment("fetch"):
                raise ValueError("provider fixture")
        with pytest.raises(WriterLockTimeout):
            with WriterLock(tmp_path, create=False, timeout_seconds=0.05).exclusive():
                pass
        client.finish()
        owner.command_finished(returncode=0)
    assert not native_verification_ready(tmp_path)


def test_timeout_and_eof_after_release_remain_pending(tmp_path):
    import socket

    with transition(tmp_path) as owner:
        client = NativeHandoff.from_environment(
            "plan", "digest", "dispatch", environment=owner.environment()
        )
        client.release("execute")
        # The coordinator sees a real prematurely closed IPC connection.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.connect(owner.socket_path)
        owner.command_finished(returncode=0)
    assert not native_verification_ready(tmp_path)


def test_stalled_ipc_times_out_and_retains_intent(tmp_path):
    import socket

    owner = NativeTransition(
        WriterLock(tmp_path, create=True),
        project_id="project",
        request_id="request",
        dispatch_id="dispatch",
        request_digest="digest",
        plan_id="plan",
        operation="dispatch",
        timeout_seconds=0.15,
    )
    with owner:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.connect(owner.socket_path)
            peer.sendall(b"{")
            # Wait for actual bounded server timeout / EOF, not just client expiry.
            peer.settimeout(2)
            assert peer.recv(1) == b""
        owner.command_finished(returncode=0)
    assert not owner.safe
    assert not native_verification_ready(tmp_path)


def test_unreadable_intent_namespace_refuses_prospective_verification(tmp_path, monkeypatch):
    from gov_webui.native_writer import intent_root

    root = intent_root(tmp_path)
    root.mkdir(parents=True)
    original = Path.iterdir

    def denied(path):
        if path == root:
            raise PermissionError("fixture denies intent inventory")
        return original(path)

    monkeypatch.setattr(Path, "iterdir", denied)
    assert not native_verification_ready(tmp_path)


@pytest.mark.parametrize(
    "shape",
    [
        "root_dangling_symlink",
        "root_symlink",
        "root_file",
        "project_symlink",
        "project_dangling_symlink",
        "project_file",
        "staging_directory",
        "staging_file",
        "invalid_project",
        "uppercase_project",
        "intent_symlink",
        "intent_dangling_symlink",
        "intent_directory",
        "invalid_intent_name",
        "uppercase_intent",
        "staging_intent",
    ],
)
def test_invalid_namespace_shapes_are_blockers_without_following_links(
    tmp_path, monkeypatch, shape
):
    from gov_webui.native_writer import SCHEMA, intent_root

    root = intent_root(tmp_path)
    root.parent.mkdir(parents=True)
    target = tmp_path / "outside"
    target.mkdir()
    project_name, intent_name = "a" * 64, "b" * 32 + ".json"
    if shape.startswith("root_"):
        if shape == "root_file":
            root.write_text("invalid")
        else:
            root.symlink_to(
                target / "missing" if "dangling" in shape else target, target_is_directory=True
            )
    else:
        root.mkdir()
        project = root / project_name
        if shape.startswith("project_"):
            if shape == "project_file":
                project.write_text("invalid")
            else:
                project.symlink_to(
                    target / "missing" if "dangling" in shape else target, target_is_directory=True
                )
        elif shape in {"staging_directory", "invalid_project", "uppercase_project"}:
            name = {
                "staging_directory": ".staging",
                "invalid_project": "not-a-project",
                "uppercase_project": "A" * 64,
            }[shape]
            (root / name).mkdir()
        elif shape == "staging_file":
            (root / ".staging").write_text("invalid")
        else:
            project.mkdir()
            intent = project / intent_name
            if shape in {"intent_symlink", "intent_dangling_symlink"}:
                outside = target / "record.json"
                if shape == "intent_symlink":
                    outside.write_text(json.dumps({"schema": SCHEMA, "phase": "local"}))
                intent.symlink_to(outside)
            elif shape == "intent_directory":
                intent.mkdir()
            else:
                name = {
                    "invalid_intent_name": "unknown.json",
                    "uppercase_intent": "B" * 32 + ".json",
                    "staging_intent": ".stage.tmp",
                }[shape]
                (project / name).write_text(json.dumps({"schema": SCHEMA, "phase": "local"}))
    # No invalid entry is allowed to reach content inspection or follow a target.
    monkeypatch.setattr(Path, "read_text", lambda *a, **kw: pytest.fail("invalid entry was read"))
    assert pending_native_intents(tmp_path) == [{"schema": SCHEMA, "phase": "unreadable"}]
    assert not native_verification_ready(tmp_path)


def test_legitimate_empty_project_namespace_remains_ready(tmp_path):
    from gov_webui.native_writer import intent_root

    project = intent_root(tmp_path) / ("a" * 64)
    project.mkdir(parents=True)
    assert pending_native_intents(tmp_path) == []
    assert native_verification_ready(tmp_path)


@pytest.mark.parametrize("level", ["root", "project", "intent"])
def test_unreadable_namespace_levels_refuse_verification(tmp_path, monkeypatch, level):
    from gov_webui.native_writer import SCHEMA, intent_root

    root = intent_root(tmp_path)
    project = root / ("a" * 64)
    project.mkdir(parents=True)
    intent = project / ("b" * 32 + ".json")
    intent.write_text(json.dumps({"schema": SCHEMA, "phase": "local"}))
    original_iterdir, original_read = Path.iterdir, Path.read_text
    denied = {"root": root, "project": project, "intent": intent}[level]

    def enumerate_path(path):
        if path == denied:
            raise PermissionError("unreadable fixture")
        return original_iterdir(path)

    def read_path(path, *args, **kwargs):
        if path == denied:
            raise PermissionError("unreadable fixture")
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "iterdir", enumerate_path)
    monkeypatch.setattr(Path, "read_text", read_path)
    assert not native_verification_ready(tmp_path)


def test_clear_does_not_follow_project_alias(tmp_path):
    from gov_webui.native_writer import clear_closed_intents

    with transition(tmp_path) as owner:
        owner.set_process(2**30)
        client = NativeHandoff.from_environment(
            "plan", "digest", "dispatch", environment=owner.environment()
        )
        client.finish()
        owner.command_finished(returncode=0)
    outside = tmp_path / "outside-project"
    owner.path.parent.rename(outside)
    owner.path.parent.symlink_to(outside, target_is_directory=True)
    original = outside / owner.path.name
    before = original.read_bytes()
    clear_closed_intents(
        WriterLock(tmp_path, create=False),
        project_id="project",
        request_id="request",
        dispatch_id="dispatch",
        plan_id="plan",
        prove_closed=lambda: True,
    )
    assert original.exists()
    assert original.read_bytes() == before
    assert not native_verification_ready(tmp_path)
