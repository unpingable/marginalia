# SPDX-License-Identifier: Apache-2.0
"""Source-bound maintenance requests shared by web processes on one data volume."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from gov_webui.context_summary import ContextSummaryStore, SummarySource, utc_now

# Only source-selection identity is persisted, never provider credentials or URLs.
WritingPolicy = (
    tuple[str, str, str, str, float, int | None]
    | tuple[str, str, str, str, float, int | None, int | None, int | None, int]
)


class MaintenanceJob(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    source: SummarySource
    writing_policy: WritingPolicy | None
    required_covered_messages: int | None = Field(default=None, ge=0)
    status: Literal["pending", "completed", "failed"] = "pending"
    updated_at: str


class MaintenanceJobs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = 1
    jobs: dict[str, MaintenanceJob] = Field(default_factory=dict)

    @model_validator(mode="after")
    def keys_match_policy(self):
        if any(key != policy_key(job.writing_policy) for key, job in self.jobs.items()):
            raise ValueError("maintenance job key differs from its writing policy")
        return self


def policy_key(policy: WritingPolicy | None) -> str:
    return hashlib.sha256(json.dumps(policy, separators=(",", ":")).encode()).hexdigest()


@asynccontextmanager
async def maintenance_lock(store: ContextSummaryStore, session_id: str, *, kind="summary"):
    """Kernel-owned local-filesystem lock, released on cancellation or process exit.

    No lease expires while a paused owner might still be executing. Lock files
    stay in place: unlinking one would let two processes lock different inodes.
    Nonblocking polling keeps the request event loop available to writers.
    """
    path = store.root / f"{store.summary_path(session_id).stem}.{kind}.lock"
    from gov_webui.writer_lock import WriterLockRequired, writer_scope

    if store.writer_lock is None:
        raise WriterLockRequired("maintenance lock requires writer_lock")
    with writer_scope(store):
        path.parent.mkdir(parents=True, exist_ok=True)
        opened = path.open("a")
    with opened as handle:
        waited = False
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                waited = True
                await asyncio.sleep(0.05)
        try:
            yield waited
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


class MaintenanceQueue:
    """Small atomic job records, separate from immutable summary checkpoints."""

    def __init__(self, store: ContextSummaryStore, session_id: str):
        self.store = store
        self.path = store.work_path(session_id).with_suffix(".jobs.json")
        self.lock_path = self.path.with_suffix(".lock")

    @contextmanager
    def _locked(self):
        from gov_webui.writer_lock import WriterLockRequired, writer_scope

        if self.store.writer_lock is None:
            raise WriterLockRequired("maintenance queue requires writer_lock")
        with writer_scope(self.store):
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            with self.lock_path.open("a") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle, fcntl.LOCK_UN)

    def read(self) -> MaintenanceJobs:
        if not self.path.exists():
            return MaintenanceJobs()
        return MaintenanceJobs.model_validate_json(self.path.read_text(encoding="utf-8"))

    def enqueue(
        self, source: SummarySource, policy: WritingPolicy | None, required: int | None
    ) -> MaintenanceJob:
        with self._locked():
            state = self.read()
            key = policy_key(policy)
            previous = state.jobs.get(key)
            if previous is not None and previous.status == "pending":
                old = previous.required_covered_messages
                required = (
                    max(old or 0, required or 0)
                    if old is not None or required is not None
                    else None
                )
                # Repeated requests for the identical source/policy are one job.
                if previous.source == source and previous.required_covered_messages == required:
                    return previous
            job = MaintenanceJob(
                id=str(uuid4()),
                source=source,
                writing_policy=policy,
                required_covered_messages=required,
                updated_at=utc_now(),
            )
            state.jobs[key] = job
            self.store._write(self.path, state.model_dump_json(indent=2) + "\n")
            return job

    def finish(self, job: MaintenanceJob, *, success: bool) -> bool:
        """CAS completion cannot erase a stronger request queued during execution."""
        with self._locked():
            state = self.read()
            key = policy_key(job.writing_policy)
            current = state.jobs.get(key)
            if current is None or current.id != job.id:
                return False
            state.jobs[key] = job.model_copy(
                update={
                    "status": "completed" if success else "failed",
                    "updated_at": utc_now(),
                }
            )
            self.store._write(self.path, state.model_dump_json(indent=2) + "\n")
            return True

    def pending(self) -> list[MaintenanceJob]:
        return [job for job in self.read().jobs.values() if job.status == "pending"]
