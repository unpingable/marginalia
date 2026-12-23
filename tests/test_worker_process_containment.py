# SPDX-License-Identifier: Apache-2.0
"""Real process-group timeout, durable unknown, and independent continuation."""

from __future__ import annotations

from writer_fixtures import generation_writer_lock

import json
import os
import signal
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from test_generation_worker import _worker_config
from gov_webui.generation_store import GenerationStore, GenerationTransitionError, LogicalStatus
from gov_webui.generation_worker import GovernedGeneration, GenerationWorkerError, process_one


def _active(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().split()[2] not in {"Z", "X"}
    except FileNotFoundError:
        return False


@pytest.mark.parametrize(
    "ignore_term,close_child_pipes,separate_session",
    [(False, False, False), (True, False, False), (True, True, False), (False, False, True)],
)
def test_timeout_contains_own_group_and_preserves_unknown_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ignore_term: bool,
    close_child_pipes: bool,
    separate_session: bool,
) -> None:
    command = tmp_path / "fixture-ag-loopctl"
    lock = tmp_path / "fixture-resource.lock"
    identity = tmp_path / "fixture-descendant.json"
    attempts = tmp_path / "fixture-mechanics-count"
    child = tmp_path / "fixture-descendant.py"
    child.write_text(
        "import fcntl,json,os,signal,time\nfrom pathlib import Path\n"
        + ("signal.signal(signal.SIGTERM,signal.SIG_IGN)\n" if ignore_term else "")
        + f"lock=Path({str(lock)!r}).open('a')\nfcntl.flock(lock,fcntl.LOCK_EX)\n"
        + f"Path({str(identity)!r}).write_text(json.dumps({{'pid':os.getpid(),"
        "'pgid':os.getpgrp(),'leader_pid':os.getppid(),"
        "'start_ticks':Path(f'/proc/{os.getpid()}/stat').read_text().split()[21]}))\n"
        "time.sleep(20)\n"
    )
    redirects = ",stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL" if close_child_pipes else ""
    if separate_session:
        redirects += ",start_new_session=True"
    command.write_text(
        f"#!{sys.executable}\nimport fcntl,json,subprocess,sys,time\nfrom pathlib import Path\n"
        "if sys.argv[1] == 'fixture-block':\n"
        f" Path({str(attempts)!r}).write_text('mechanics entered once')\n"
        f" subprocess.Popen([{sys.executable!r},{str(child)!r}]{redirects})\n"
        f" while not Path({str(identity)!r}).exists(): time.sleep(0.01)\n"
        " time.sleep(20)\n"
        "else:\n"
        f" lock=Path({str(lock)!r}).open('a')\n"
        " try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)\n"
        " except BlockingIOError: print('fixture resource retained',file=sys.stderr);sys.exit(23)\n"
        " print(json.dumps({'fixture':'independent command succeeded'}))\n"
    )
    command.chmod(0o700)
    config = replace(
        _worker_config(tmp_path, tmp_path, command_timeout_seconds=1.0), ag_loopctl=command
    )
    store = GenerationStore(
        tmp_path / "generation.sqlite",
        writer_lock=generation_writer_lock(tmp_path / "generation.sqlite"),
    )
    body = {
        "context_id": "fixture",
        "model": "fixture",
        "messages": [{"role": "user", "content": "Preserve this campaign fixture input."}],
    }
    request = store.create_request(
        client_request_id="fixture-containment",
        project_id="fixture",
        session_id="fixture",
        expected_revision=0,
        canon_fingerprint="fixture-canon",
        guidance_fingerprint="fixture-guidance",
        original_model="fixture",
        original_route="fixture",
        request=body,
    ).request
    dispatch = store.reserve_dispatch(request.id)
    worker = GovernedGeneration(config, store, request, dispatch)
    # The authorization/companion phases are substituted here, not qualified.
    # Real process_one exception handling, subprocess execution and stores run.
    monkeypatch.setattr(
        GovernedGeneration, "prepare", lambda self: self.logs_dir.mkdir(parents=True, exist_ok=True)
    )
    monkeypatch.setattr(GovernedGeneration, "drive", lambda self: self._run("fixture-block"))
    process_identity = None
    try:
        began = time.monotonic()
        with pytest.raises(GenerationWorkerError, match="1-second command bound") as caught:
            process_one(config, store, request)
        assert time.monotonic() - began < 5
        assert identity.exists(), "fixture child did not acquire its resource before the deadline"
        process_identity = json.loads(identity.read_text())
        assert _active(process_identity["pid"]) is separate_session
        assert process_identity["pgid"] != os.getpgrp()
        with pytest.raises(ChildProcessError):
            os.waitpid(process_identity["leader_pid"], os.WNOHANG)
        assert store.get_request(request.id).status is LogicalStatus.UNKNOWN
        assert store.request_payload(request.id) == body
        assert attempts.read_text() == "mechanics entered once"
        assert len(store.list_dispatches(request.id)) == 1
        with pytest.raises(GenerationTransitionError):
            store.reserve_dispatch(request.id)
        if separate_session:
            assert "output EOF was not observed" in str(caught.value)
            assert "process-group boundary applies" in str(caught.value)
            with pytest.raises(GenerationWorkerError, match="refused"):
                worker._run("fixture-independent")
        else:
            assert worker._run("fixture-independent") == {
                "fixture": "independent command succeeded"
            }
        assert store.get_request(request.id).status is LogicalStatus.UNKNOWN
        assert store.request_payload(request.id) == body
    finally:
        if process_identity is None and identity.exists():
            process_identity = json.loads(identity.read_text())
        if process_identity and _active(process_identity["pid"]):
            pid = process_identity["pid"]
            assert str(child).encode() in Path(f"/proc/{pid}/cmdline").read_bytes()
            assert (
                Path(f"/proc/{pid}/stat").read_text().split()[21] == process_identity["start_ticks"]
            )
            os.kill(pid, signal.SIGKILL)
            until = time.monotonic() + 2
            while _active(pid) and time.monotonic() < until:
                time.sleep(0.02)
        assert worker._run("fixture-independent") == {"fixture": "independent command succeeded"}
