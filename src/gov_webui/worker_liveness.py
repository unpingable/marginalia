# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import fcntl
import json
import os
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from gov_webui.durable_io import write_json_atomic
from gov_webui.state_layout import shared_root
from gov_webui.writer_lock import WriterLock


HEARTBEAT_SCHEMA = "marginalia.generation-worker-heartbeat/v1"


@dataclass(frozen=True)
class WorkerObservation:
    ready: bool
    reason: str
    instance_id: str | None
    sequence: int | None


class WorkerLiveness:
    def __init__(self, *, poll_seconds: float) -> None:
        self.freshness_seconds = max(15.0, 3 * poll_seconds)
        self._instance_id: str | None = None
        self._sequence: int | None = None
        self._heartbeat_at: datetime | None = None
        self._observed_at: datetime | None = None
        self._monotonic_seconds: float | None = None
        self._progress_ready = False
        self._reason = "missing"

    def observe(
        self,
        document: dict | None,
        *,
        now: datetime,
        monotonic_seconds: float,
    ) -> WorkerObservation:
        parsed = self._parse(document, now)
        if isinstance(parsed, WorkerObservation):
            return parsed
        instance_id, sequence, heartbeat_at = parsed
        if instance_id != self._instance_id:
            reason = "replacement" if self._instance_id is not None else "initial"
            self._instance_id = instance_id
            self._sequence = sequence
            self._heartbeat_at = heartbeat_at
            self._observed_at = now
            self._monotonic_seconds = monotonic_seconds
            self._progress_ready = False
            self._reason = reason
            return WorkerObservation(False, reason, instance_id, sequence)

        if self._sequence is not None and sequence < self._sequence:
            self._sequence = sequence
            self._heartbeat_at = heartbeat_at
            self._observed_at = now
            self._monotonic_seconds = monotonic_seconds
            return self._not_ready("sequence_reset", instance_id, sequence)
        if self._observed_at is not None and now < self._observed_at:
            return self._not_ready("backward_time", instance_id, sequence)
        if self._monotonic_seconds is not None and monotonic_seconds < self._monotonic_seconds:
            return self._not_ready("backward_time", instance_id, sequence)
        if self._heartbeat_at is not None and heartbeat_at < self._heartbeat_at:
            return self._not_ready("backward_time", instance_id, sequence)

        if sequence == self._sequence:
            if (
                self._monotonic_seconds is not None
                and monotonic_seconds - self._monotonic_seconds > self.freshness_seconds
            ):
                self._progress_ready = False
                self._reason = "stalled"
            elif self._heartbeat_at is not None and heartbeat_at > self._heartbeat_at:
                self._heartbeat_at = heartbeat_at
                self._observed_at = now
                self._progress_ready = False
                self._reason = "stalled"
            return WorkerObservation(
                self._progress_ready,
                self._reason,
                instance_id,
                sequence,
            )

        self._sequence = sequence
        self._heartbeat_at = heartbeat_at
        self._observed_at = now
        self._monotonic_seconds = monotonic_seconds
        self._progress_ready = True
        self._reason = "progress"
        return WorkerObservation(True, "progress", instance_id, sequence)

    def _not_ready(self, reason: str, instance_id: str, sequence: int) -> WorkerObservation:
        self._progress_ready = False
        self._reason = reason
        return WorkerObservation(False, reason, instance_id, sequence)

    def _parse(self, document: dict | None, now: datetime):
        if document is None:
            return WorkerObservation(False, "missing", None, None)
        if not isinstance(document, dict) or document.get("schema") != HEARTBEAT_SCHEMA:
            return WorkerObservation(False, "malformed", None, None)
        instance_id = document.get("instance_id")
        sequence = document.get("sequence")
        if not isinstance(instance_id, str) or not instance_id:
            return WorkerObservation(False, "malformed", None, None)
        if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 1:
            return WorkerObservation(False, "malformed", instance_id, None)
        try:
            heartbeat_at = datetime.fromisoformat(document["heartbeat_at"])
            started_at = datetime.fromisoformat(document["started_at"])
        except (KeyError, TypeError, ValueError):
            return WorkerObservation(False, "malformed", instance_id, sequence)
        if heartbeat_at.tzinfo is None or started_at.tzinfo is None or heartbeat_at < started_at:
            return WorkerObservation(False, "malformed", instance_id, sequence)
        age = (now - heartbeat_at).total_seconds()
        if age > self.freshness_seconds:
            return self._not_ready("stale", instance_id, sequence)
        if age < -5:
            return self._not_ready("future", instance_id, sequence)
        return instance_id, sequence, heartbeat_at


class WorkerOwnership:
    def __init__(self, data_root: Path) -> None:
        self.path = shared_root(Path(data_root)) / "generation-worker-owner.lock"
        self._handle = None

    def __enter__(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._handle = self.path.open("a+b")
        os.fchmod(self._handle.fileno(), 0o600)
        try:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._handle.close()
            self._handle = None
            return False
        return True

    def __exit__(self, exc_type, exc, traceback) -> None:
        if self._handle is not None:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
            self._handle.close()
            self._handle = None


class WorkerHeartbeat:
    def __init__(self, data_root: Path, *, instance_id: str | None = None) -> None:
        self.instance_id = instance_id or uuid.uuid4().hex
        self.started_at = datetime.now(timezone.utc)
        self.path = shared_root(Path(data_root)) / "generation-worker-heartbeat.json"
        self.writer_lock = WriterLock(Path(data_root), create=True)

    def publish(self, sequence: int) -> None:
        document = {
            "schema": HEARTBEAT_SCHEMA,
            "instance_id": self.instance_id,
            "started_at": self.started_at.isoformat(),
            "heartbeat_at": datetime.now(timezone.utc).isoformat(),
            "sequence": sequence,
        }
        with self.writer_lock.shared():
            write_json_atomic(self.path, document)
