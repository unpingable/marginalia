"""Durable fail-closed custody across native/provider process boundaries.

The root lock is owned by one coordinator thread. Executors authenticate a
blocking release/reacquire protocol; no lock descriptor crosses exec. A surviving
intent is deliberately stronger than process exit and requires exact closure.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat as stat_types
import secrets
import socket
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from gov_webui.durable_io import fsync_directory, write_json_atomic
from gov_webui.state_layout import application_root
from gov_webui.writer_lock import WriterLock

ENVIRONMENT_KEY = "MARGINALIA_NATIVE_HANDOFF"
SCHEMA = "marginalia.native-writer-transition/v1"


class NativeHandoffError(RuntimeError):
    """Coordination failed: no further executor mutation is authorized."""


def intent_root(data_root: Path) -> Path:
    return application_root(data_root) / "native-writer-intents"


def _intent_entries(data_root: Path):
    """Yield valid regular intent paths, or None for any malformed namespace.

    lstat never follows namespace aliases. Only an absent root before inspection
    is empty; disappearance or unreadability during enumeration is a blocker.
    Callers making a custody/capture decision hold root ownership throughout.
    """
    root = intent_root(data_root)
    try:
        mode = root.lstat().st_mode
    except FileNotFoundError:
        return
    except OSError:
        yield None
        return
    if not stat_types.S_ISDIR(mode):
        yield None
        return
    try:
        projects = sorted(root.iterdir())
    except OSError:
        yield None
        return
    for project in projects:
        try:
            if not re.fullmatch(r"[0-9a-f]{64}", project.name) or not stat_types.S_ISDIR(
                project.lstat().st_mode
            ):
                yield None
                continue
            paths = sorted(project.iterdir())
        except OSError:
            yield None
            continue
        for path in paths:
            try:
                if not re.fullmatch(r"[0-9a-f]{32}\.json", path.name) or not stat_types.S_ISREG(
                    path.lstat().st_mode
                ):
                    yield None
                    continue
            except OSError:
                yield None
                continue
            yield path


def pending_native_intents(data_root: Path) -> list[dict[str, Any]]:
    """Read-only, fail-closed input for future capture/readiness policies.

    Call under exclusive root ownership when making a capture decision. Malformed
    records, aliases, inaccessible entries and uncertain staging files block too.
    This API never repairs state.
    """
    pending = []
    for path in _intent_entries(data_root):
        try:
            if path is None:
                raise ValueError("invalid namespace")
            value = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(value, dict) or value.get("schema") != SCHEMA:
                raise ValueError("invalid intent")
            pending.append(value)
        except (OSError, ValueError):
            pending.append({"schema": SCHEMA, "phase": "unreadable"})
    return pending


def native_verification_ready(data_root: Path) -> bool:
    """Prospective native-only gate; does NOT override the interim backup guard."""
    return not pending_native_intents(data_root)


def _receive(connection: socket.socket) -> dict[str, Any]:
    content = bytearray()
    while not content.endswith(b"\n"):
        chunk = connection.recv(1)
        if not chunk or len(content) >= 8192:
            raise NativeHandoffError("native handoff closed or oversized")
        content.extend(chunk)
    value = json.loads(content)
    if not isinstance(value, dict):
        raise NativeHandoffError("invalid native handoff")
    return value


def _send(connection: socket.socket, value: dict[str, Any]) -> None:
    connection.sendall(json.dumps(value, separators=(",", ":")).encode() + b"\n")


class NativeHandoff:
    """Executor endpoint. Metadata is consumed before provider subprocesses exist."""

    @classmethod
    def from_environment(cls, plan_id, request_digest, dispatch_id, *, environment=None):
        environment = os.environ if environment is None else environment
        try:
            value = json.loads(environment.pop(ENVIRONMENT_KEY))
            if (
                value["plan_id"] != plan_id
                or value["request_digest"] != request_digest
                or value["dispatch_id"] != dispatch_id
                or time.time() >= value["expires_at"]
            ):
                raise ValueError("substitution or expiry")
            client = cls(value)
            client._request("hello")
            return client
        except (KeyError, ValueError, OSError, TypeError) as exc:
            raise NativeHandoffError("missing, mismatched or expired native handoff") from exc

    def __init__(self, value):
        self._value = value
        self._sequence = 0

    def _request(self, action, provider_operation=None):
        self._sequence += 1
        try:
            remaining = self._value["expires_at"] - time.time()
            if remaining <= 0:
                raise NativeHandoffError("native handoff expired")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(remaining)
                connection.connect(self._value["socket"])
                _send(
                    connection,
                    {
                        "token": self._value["token"],
                        "handoff_id": self._value["handoff_id"],
                        "sequence": self._sequence,
                        "action": action,
                        "provider_operation": provider_operation,
                        "plan_id": self._value["plan_id"],
                        "dispatch_id": self._value["dispatch_id"],
                        "request_digest": self._value["request_digest"],
                    },
                )
                response = _receive(connection)
                if response != {"ok": True, "sequence": self._sequence}:
                    raise NativeHandoffError("native handoff refused")
        except (OSError, ValueError, KeyError) as exc:
            raise NativeHandoffError("native handoff unavailable") from exc

    def release(self, operation):
        self._request("release", operation)

    @contextmanager
    def provider_segment(self, operation):
        self.release(operation)
        try:
            yield
        finally:
            # Even a provider exception cannot escape into local bookkeeping
            # until the coordinator has acknowledged reacquisition.
            self._request("reacquire", operation)

    def finish(self):
        self._request("finish")


class NativeTransition:
    """One composite native command; successful exit alone never clears intent."""

    def __init__(
        self,
        writer_lock: WriterLock,
        *,
        project_id: str,
        request_id: str,
        dispatch_id: str,
        request_digest: str,
        plan_id: str,
        operation: str,
        timeout_seconds: float,
    ):
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("invalid native handoff timeout")
        self.writer_lock = writer_lock
        self.data_root = writer_lock.path.parent.parent
        self.handoff_id = uuid.uuid4().hex
        self.record = {
            "schema": SCHEMA,
            "project_id": project_id,
            "request_id": request_id,
            "dispatch_id": dispatch_id,
            "request_digest": request_digest,
            "plan_id": plan_id,
            "operation": operation,
            "handoff_id": self.handoff_id,
            "phase": "local",
            "created_at": time.time(),
            "updated_at": time.time(),
            "expires_at": time.time() + timeout_seconds,
            "native_session": None,
        }
        project_key = hashlib.sha256(project_id.encode()).hexdigest()
        self.path = intent_root(self.data_root) / project_key / (self.handoff_id + ".json")
        self._token = secrets.token_hex(32)
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._sequence = 0
        self._hello = False
        self._finished = False
        self._returncode = None
        self._fault = None
        self._process_id = None
        self.safe = False

    def __enter__(self):
        self._temporary = tempfile.TemporaryDirectory(prefix="marginalia-handoff-")
        os.chmod(self._temporary.name, 0o700)
        self.socket_path = str(Path(self._temporary.name) / "ipc")
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        self._ready.wait()
        if self._fault is not None:
            self.__exit__(None, None, None)
            raise NativeHandoffError("native intent publication failed") from self._fault
        return self

    def environment(self):
        return {
            **os.environ,
            ENVIRONMENT_KEY: json.dumps(
                {
                    key: self.record[key]
                    for key in (
                        "handoff_id",
                        "expires_at",
                        "plan_id",
                        "request_digest",
                        "dispatch_id",
                    )
                }
                | {"socket": self.socket_path, "token": self._token}
            ),
        }

    def set_process(self, pid):
        self._process_id = pid

    def command_finished(self, *, returncode):
        self._returncode = returncode

    def __exit__(self, *exception):
        self._stop.set()
        self._thread.join()
        self._temporary.cleanup()

    def _publish(self):
        self.record["updated_at"] = time.time()
        write_json_atomic(self.path, self.record)

    def _serve(self):
        held = None
        try:
            acquisition = self.writer_lock.shared()
            acquisition.__enter__()
            held = acquisition
            self.path.parent.parent.mkdir(mode=0o700, exist_ok=True)
            self.path.parent.mkdir(mode=0o700, exist_ok=True)
            # Persist each newly created ancestor before the native process starts.
            fsync_directory(self.path.parent)
            fsync_directory(self.path.parent.parent)
            fsync_directory(self.path.parent.parent.parent)
            fsync_directory(self.data_root)
            self._publish()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(self.socket_path)
                os.chmod(self.socket_path, 0o600)
                server.listen(4)
                server.settimeout(0.05)
                self._ready.set()
                while not self._stop.is_set():
                    if (
                        held is not None
                        and self._process_id is not None
                        and self.record["native_session"] is None
                    ):
                        self.record["native_session"] = self._process_id
                        self._publish()
                    try:
                        connection, _ = server.accept()
                    except socket.timeout:
                        continue
                    with connection:
                        connection.settimeout(max(0.01, self.record["expires_at"] - time.time()))
                        request = _receive(connection)
                        if (
                            time.time() >= self.record["expires_at"]
                            or request.get("token") != self._token
                            or request.get("handoff_id") != self.handoff_id
                            or request.get("sequence") != self._sequence + 1
                            or any(
                                request.get(k) != self.record[k]
                                for k in ("plan_id", "request_digest", "dispatch_id")
                            )
                        ):
                            raise NativeHandoffError("invalid native handoff identity")
                        action = request.get("action")
                        operation = request.get("provider_operation")
                        if action == "hello" and not self._hello and held is not None:
                            self._hello = True
                        elif (
                            action == "release"
                            and self._hello
                            and not self._finished
                            and held is not None
                            and operation in {"execute", "fetch", "acknowledge"}
                        ):
                            self.record["phase"] = "provider"
                            self.record["provider_operation"] = operation
                            self._publish()
                            held.__exit__(None, None, None)
                            held = None
                        elif (
                            action == "reacquire"
                            and held is None
                            and operation == self.record.get("provider_operation")
                        ):
                            acquisition = self.writer_lock.shared()
                            acquisition.__enter__()
                            held = acquisition
                            if time.time() >= self.record["expires_at"]:
                                raise NativeHandoffError(
                                    "native handoff expired during reacquisition"
                                )
                            self.record["phase"] = "local"
                            self._publish()
                        elif (
                            action == "finish"
                            and self._hello
                            and not self._finished
                            and held is not None
                        ):
                            self._finished = True
                        else:
                            raise NativeHandoffError("invalid native handoff phase")
                        self._sequence += 1
                        _send(connection, {"ok": True, "sequence": self._sequence})
                self.safe = (
                    self._returncode == 0
                    and held is not None
                    and (not self._hello or self._finished)
                )
                if self.safe:
                    self.record["native_session"] = self._process_id
                    self.record["phase"] = "local_finished"
                    self._publish()
        except BaseException as exc:
            self._fault = exc
            self.safe = False
        finally:
            self._ready.set()
            if held is not None:
                held.__exit__(None, None, None)


def session_alive(session_id: int) -> bool:
    """A dead session leader is insufficient: its descendants may still write."""
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = stat.read_text().rsplit(")", 1)[1].split()
            if int(fields[3]) == session_id and fields[0] != "Z":
                return True
        except FileNotFoundError:
            continue
    return False


def clear_closed_intents(
    writer_lock: WriterLock,
    *,
    project_id: str,
    request_id: str,
    dispatch_id: str,
    plan_id: str,
    prove_closed,
    recovered: bool = False,
) -> None:
    """Only exact existing reconciliation + fresh native read may discharge custody.

    prove_closed executes under shared ownership. It must re-open exact AG/Docket
    state, not reuse command stdout or infer closure from child exit.
    """
    root = writer_lock.path.parent.parent
    with writer_lock.shared():
        candidates = []
        for path in _intent_entries(root):
            if path is None:
                return
            value = json.loads(path.read_text())
            if all(
                value.get(k) == v
                for k, v in {
                    "schema": SCHEMA,
                    "project_id": project_id,
                    "request_id": request_id,
                    "dispatch_id": dispatch_id,
                    "plan_id": plan_id,
                }.items()
            ):
                if value.get("phase") != "local_finished" and not recovered:
                    return
                if value.get("native_session") is None or session_alive(value["native_session"]):
                    return
                candidates.append(path)
        if candidates and prove_closed():
            for path in candidates:
                path.unlink()
                fsync_directory(path.parent)
