"""Capability-scoped, pre-conversation prompt drafts.

This is deliberately application state, not a conversation or a generation.
The opaque capability is a possession boundary for Marginalia's single-user
deployment; it is not an authentication system.
"""

from __future__ import annotations

from gov_webui.durable_io import PublicationUncertainError, write_json_atomic
from gov_webui.writer_lock import WriterLock, writer_transaction

import hashlib
import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from gov_webui.project_state import project_state_lock


class PromptDraftError(RuntimeError):
    pass


class PromptDraftNotFound(PromptDraftError):
    pass


class PromptDraftConflict(PromptDraftError):
    def __init__(self, revision: int):
        self.revision = revision


class PromptDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    project_id: str
    capability_hash: str
    revision: int = Field(ge=0)
    content: str = ""
    state: Literal["editing", "submitted"] = "editing"
    session_id: str | None = None
    client_request_id: str | None = None
    updated_at: str

    def public(self) -> dict:
        return self.model_dump(exclude={"capability_hash"})


class PromptDraftState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: int = 1
    context_id: str
    drafts: dict[str, PromptDraft] = Field(default_factory=dict)


class PromptDraftStore:
    writer_path_attributes = ("path",)
    MAX_CONTENT = 20_000

    def __init__(
        self, context_root: Path, context_id: str, *, writer_lock: WriterLock | None = None
    ):
        self.writer_lock = writer_lock
        self.context_root, self.context_id = context_root, context_id
        self.path = context_root / "marginalia" / "prompt-drafts.json"

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _hash(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()

    @staticmethod
    def content_hash(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()

    def _load(self) -> PromptDraftState:
        if not self.path.exists():
            return PromptDraftState(context_id=self.context_id)
        state = PromptDraftState.model_validate_json(self.path.read_text(encoding="utf-8"))
        if state.context_id != self.context_id:
            raise PromptDraftError("prompt drafts belong to another context")
        return state

    def validate(self) -> None:
        """Validate a restored sidecar without exposing or listing drafts."""
        self._load()

    def export_project(self, project_id: str) -> list[dict]:
        state = self._load()
        drafts = [draft for draft in state.drafts.values() if draft.project_id == project_id]
        drafts.sort(key=lambda draft: (draft.updated_at, draft.id))
        return [draft.public() for draft in drafts]

    @writer_transaction
    def _save(self, state: PromptDraftState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            write_json_atomic(self.path, state.model_dump(mode="json"))
        except PublicationUncertainError:
            if self._load() == state:
                return
            raise

    @writer_transaction
    def create(self, project_id: str) -> tuple[PromptDraft, str]:
        with project_state_lock(self.context_root):
            state = self._load()
            capability = secrets.token_urlsafe(32)
            draft = PromptDraft(
                id=secrets.token_urlsafe(18),
                project_id=project_id,
                capability_hash=self._hash(capability),
                revision=0,
                updated_at=self._now(),
            )
            state.drafts[draft.id] = draft
            self._save(state)
            return draft, capability

    def _authorized(
        self, state: PromptDraftState, draft_id: str, project_id: str, capability: str
    ) -> PromptDraft:
        draft = state.drafts.get(draft_id)
        if (
            not draft
            or draft.project_id != project_id
            or not secrets.compare_digest(draft.capability_hash, self._hash(capability))
        ):
            raise PromptDraftNotFound()
        return draft

    def get(self, draft_id: str, project_id: str, capability: str) -> PromptDraft:
        return self._authorized(self._load(), draft_id, project_id, capability).model_copy(
            deep=True
        )

    @writer_transaction
    def put(
        self, draft_id: str, project_id: str, capability: str, content: str, expected_revision: int
    ) -> PromptDraft:
        if len(content) > self.MAX_CONTENT:
            raise ValueError("prompt draft is too long")
        with project_state_lock(self.context_root):
            state = self._load()
            draft = self._authorized(state, draft_id, project_id, capability)
            if draft.revision != expected_revision:
                raise PromptDraftConflict(draft.revision)
            if draft.state != "editing":
                raise PromptDraftConflict(draft.revision)
            if draft.content != content:
                draft.content, draft.revision, draft.updated_at = (
                    content,
                    draft.revision + 1,
                    self._now(),
                )
                self._save(state)
            return draft.model_copy(deep=True)

    @writer_transaction
    def submit(
        self,
        draft_id: str,
        project_id: str,
        capability: str,
        expected_revision: int,
        session_id: str,
        client_request_id: str,
        content_hash: str,
    ) -> PromptDraft:
        with project_state_lock(self.context_root):
            state = self._load()
            draft = self._authorized(state, draft_id, project_id, capability)
            if (
                draft.revision != expected_revision
                or self.content_hash(draft.content) != content_hash
            ):
                raise PromptDraftConflict(draft.revision)
            if (
                draft.state == "submitted"
                and draft.session_id == session_id
                and draft.client_request_id == client_request_id
            ):
                return draft.model_copy(deep=True)
            if draft.state != "editing":
                raise PromptDraftConflict(draft.revision)
            draft.state, draft.session_id, draft.client_request_id = (
                "submitted",
                session_id,
                client_request_id,
            )
            draft.revision += 1
            draft.updated_at = self._now()
            self._save(state)
            return draft.model_copy(deep=True)

    @writer_transaction
    def delete(
        self,
        draft_id: str,
        project_id: str,
        capability: str,
        expected_revision: int,
        content_hash: str,
    ) -> None:
        with project_state_lock(self.context_root):
            state = self._load()
            draft = self._authorized(state, draft_id, project_id, capability)
            if (
                draft.revision != expected_revision
                or self.content_hash(draft.content) != content_hash
            ):
                raise PromptDraftConflict(draft.revision)
            del state.drafts[draft_id]
            self._save(state)
