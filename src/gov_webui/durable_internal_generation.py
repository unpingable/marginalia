# SPDX-License-Identifier: Apache-2.0
"""Durable ag-ng generation for application-owned, non-narrative artifacts."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from gov_webui.writer_lock import store_writer_lock
from gov_webui.writer_placement import validate_captured_lock

from gov_webui.evidence_store import EncryptedEvidenceStore
from gov_webui.context_summary import SummarySource, message_prefix_hash
from gov_webui.generation_outcome import (
    AuthoredGeneration,
    BlockedGeneration,
    InvalidGenerationResult,
    classify_daemon_result,
)
from gov_webui.writer_lock import WriterLockRequired
from gov_webui.generation_store import (
    DispatchStatus,
    GenerationDisabled,
    GenerationStore,
    IdempotencyConflict,
    LogicalStatus,
)
from gov_webui.project_state import canon_fingerprint, guidance_fingerprint, project_state_lock
from gov_webui.session_store import SessionStore


class InternalGenerationError(RuntimeError):
    """An internal artifact could not obtain an applicable provider candidate."""


class InternalGenerationPending(InternalGenerationError):
    """Custody remains active or indeterminate; another execution is not authorized."""


class InternalGenerationDisabled(InternalGenerationError):
    """The operator paused new dispatch before this work obtained custody."""


@dataclass(frozen=True)
class InternalGenerationResult:
    content: str
    usage: dict[str, int]
    candidate_id: str
    provider_id: str
    model_id: str


def _identity(
    purpose: str,
    project_id: str,
    session_id: str,
    revision: int,
    model: str,
    messages: list[dict[str, str]],
    source: SummarySource | None = None,
) -> str:
    material = json.dumps(
        {
            "schema": "marginalia.internal-generation-identity/v2"
            if source
            else "marginalia.internal-generation-identity/v1",
            "purpose": purpose,
            "project_id": project_id,
            "session_id": session_id,
            "revision": revision if source is None else None,
            **({"source": source.model_dump(exclude={"observed_revision"})} if source else {}),
            "model": model,
            "messages": messages,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return f"internal-{purpose}-" + hashlib.sha256(material).hexdigest()


def _source_matches(source: SummarySource, session) -> bool:
    if (
        session is None
        or source.session_id != session.id
        or source.context_id != session.context_id
    ):
        return False
    ids = set(source.covered_message_ids)
    selected = [message for message in session.messages if message.id in ids]
    return [
        message.id for message in selected
    ] == source.covered_message_ids and message_prefix_hash(selected) == source.prefix_sha256


async def generate_internal(
    *,
    purpose: Literal["context-maintenance", "synthetic"],
    project_id: str,
    context_id: str,
    context_root: Path,
    session_id: str,
    session_store: SessionStore,
    generation_store: GenerationStore,
    evidence_store: EncryptedEvidenceStore,
    messages: list[dict[str, str]],
    configured_model: str,
    provider_id: str,
    timeout_seconds: float = 1_830,
    poll_seconds: float = 0.5,
    maintenance_source: SummarySource | None = None,
) -> InternalGenerationResult:
    """Queue exact work once, then reconcile its durable candidate.

    A local wait expiring never changes custody and never makes redispatch safe.
    Calling this function again with the same frozen inputs reconnects to the
    same logical request.
    """
    writer_lock = generation_store.writer_lock
    if writer_lock is None:
        raise WriterLockRequired("internal generation requires writer_lock")
    store_writer_lock(generation_store)
    validate_captured_lock(context_root, writer_lock)
    session = session_store.get(session_id)
    if session is None:
        raise InternalGenerationError("internal generation session does not exist")
    if maintenance_source is not None and (
        purpose != "context-maintenance" or not _source_matches(maintenance_source, session)
    ):
        raise InternalGenerationError("internal generation maintenance source changed")
    client_id = _identity(
        purpose,
        project_id,
        session_id,
        session.revision,
        configured_model,
        messages,
        maintenance_source,
    )
    with writer_lock.shared(), project_state_lock(context_root):
        current = session_store.get(session_id)
        if current is None or (
            not _source_matches(maintenance_source, current)
            if maintenance_source is not None
            else current.revision != session.revision
        ):
            raise InternalGenerationError("internal generation source revision changed")
        canon = canon_fingerprint(context_root)
        guidance = guidance_fingerprint(context_root)
        existing = generation_store.get_by_client_id(project_id, client_id)
        if (
            existing is not None
            and purpose == "context-maintenance"
            and maintenance_source is not None
            and existing.status is LogicalStatus.FAILED
            and existing.failure_type == "provider_unavailable"
            and existing.last_error == "frozen provider request does not have the exact v1 shape"
        ):
            # The old gateway rejected source metadata before preparing any
            # provider transaction. Preserve that terminal failure and give this
            # exact correction one durable successor identity. Repeated callers
            # reconnect to the successor; UNKNOWN/executed work never enters.
            dispatches = generation_store.list_dispatches(existing.id)
            old_payload = generation_store.request_payload(existing.id)
            bound = old_payload.get("maintenance_source")
            if (
                dispatches
                and all(
                    item.status is DispatchStatus.FAILED and item.provider_execution_id is None
                    for item in dispatches
                )
                and old_payload.get("messages") == messages
                and old_payload.get("context_id") == context_id
                and old_payload.get("model") == configured_model
                and bound is not None
                and SummarySource.model_validate(bound).model_dump(exclude={"observed_revision"})
                == maintenance_source.model_dump(exclude={"observed_revision"})
            ):
                client_id += "-provider-shape-correction-" + existing.id
                existing = generation_store.get_by_client_id(project_id, client_id)
        if existing is None:
            if maintenance_source is not None:
                # A v1 call may still own identical work from before this
                # deployment. A new identity is never authority to repeat an
                # unresolved execution that has no source binding.
                for previous in generation_store.list_requests():
                    if (
                        previous.project_id != project_id
                        or previous.session_id != session_id
                        or previous.purpose != purpose
                        or previous.original_model != configured_model
                        or previous.status
                        in {LogicalStatus.ACCEPTED, LogicalStatus.BLOCKED, LogicalStatus.FAILED}
                    ):
                        continue
                    payload = generation_store.request_payload(previous.id)
                    if (
                        payload.get("maintenance_source") is None
                        and payload.get("messages") == messages
                    ):
                        raise InternalGenerationPending(
                            "unresolved earlier maintenance custody requires reconciliation"
                        )
            if not generation_store.dispatch_enabled(project_id):
                raise InternalGenerationDisabled("new dispatches are disabled for this project")
            try:
                created = generation_store.create_request(
                    client_request_id=client_id,
                    project_id=project_id,
                    session_id=session_id,
                    purpose=purpose,
                    expected_revision=session.revision,
                    canon_fingerprint=canon,
                    guidance_fingerprint=guidance,
                    original_model=configured_model,
                    original_route=provider_id,
                    request={
                        "context_id": context_id,
                        "messages": messages,
                        "model": configured_model,
                        **(
                            {"maintenance_source": maintenance_source.model_dump(mode="json")}
                            if maintenance_source is not None
                            else {}
                        ),
                    },
                )
            except GenerationDisabled as exc:
                raise InternalGenerationDisabled(str(exc)) from exc
            except IdempotencyConflict as exc:
                raise InternalGenerationError(str(exc)) from exc
            logical = created.request
            try:
                generation_store.reserve_dispatch(logical.id)
            except GenerationDisabled as exc:
                if created.created:
                    generation_store.block_undispatched(logical.id, str(exc))
                raise InternalGenerationDisabled(str(exc)) from exc
        else:
            logical = existing
            if maintenance_source is not None:
                bound = generation_store.request_payload(logical.id).get("maintenance_source")
                if bound is None or SummarySource.model_validate(bound).model_dump(
                    exclude={"observed_revision"}
                ) != maintenance_source.model_dump(exclude={"observed_revision"}):
                    raise InternalGenerationError("internal generation source binding differs")

    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while True:
        logical = generation_store.get_request(logical.id)
        if logical is None:
            raise InternalGenerationError("internal generation custody disappeared")
        if logical.status in {LogicalStatus.CANDIDATE, LogicalStatus.ACCEPTED}:
            candidate_id = logical.candidate_id or logical.accepted_candidate_id
            if candidate_id is None:
                raise InternalGenerationError("candidate state omitted its identity")
            candidate = generation_store.get_candidate(candidate_id)
            dispatch = generation_store.get_dispatch(candidate.dispatch_id) if candidate else None
            if candidate is None or dispatch is None:
                raise InternalGenerationError("candidate custody record is incomplete")
            with writer_lock.shared(), project_state_lock(context_root):
                # Historical acceptance wins over present-day applicability.
                # A crash after the artifact was stored and marked consumed may
                # be followed by legitimate source/canon edits; recovery must
                # report the existing acceptance rather than trying to block it.
                if logical.status is not LogicalStatus.ACCEPTED:
                    current = session_store.get(session_id)
                    if current is None or (
                        not _source_matches(maintenance_source, current)
                        if maintenance_source is not None
                        else current.revision != logical.expected_revision
                    ):
                        generation_store.block_candidate(candidate_id, "source revision changed")
                        raise InternalGenerationError("internal generation source revision changed")
                    if canon_fingerprint(context_root) != logical.canon_fingerprint:
                        generation_store.block_candidate(candidate_id, "accepted canon changed")
                        raise InternalGenerationError("accepted canon changed")
                    if guidance_fingerprint(context_root) != logical.guidance_fingerprint:
                        generation_store.block_candidate(candidate_id, "project guidance changed")
                        raise InternalGenerationError("project guidance changed")
                response = evidence_store.read_reference(
                    candidate.evidence_ref, actor=f"{purpose}-consumer"
                )
            try:
                outcome = classify_daemon_result(response, dispatch.actual_model)
            except InvalidGenerationResult as exc:
                generation_store.block_candidate(candidate_id, "provider result was invalid")
                raise InternalGenerationError("provider result was invalid") from exc
            if isinstance(outcome, BlockedGeneration):
                generation_store.block_candidate(candidate_id, "provider result requires review")
                raise InternalGenerationError("provider result requires review")
            assert isinstance(outcome, AuthoredGeneration)
            try:
                generation_store.record_usage_observation(candidate.id, response)
            except Exception:
                logging.getLogger(__name__).warning("generation_usage_projection_unavailable")
            return InternalGenerationResult(
                content=outcome.content,
                usage=outcome.usage,
                candidate_id=candidate_id,
                provider_id=dispatch.actual_route,
                model_id=dispatch.actual_model,
            )
        if logical.status is LogicalStatus.UNKNOWN:
            raise InternalGenerationPending(
                "provider outcome is unknown; custody remains active and redispatch is unsafe"
            )
        if logical.status in {LogicalStatus.BLOCKED, LogicalStatus.FAILED}:
            raise InternalGenerationError(logical.last_error or f"generation {logical.status}")
        if asyncio.get_running_loop().time() >= deadline:
            raise InternalGenerationPending(
                "local wait ended while durable generation remains in progress"
            )
        await asyncio.sleep(poll_seconds)


def accept_internal_results(
    generation_store: GenerationStore,
    candidate_ids: list[str],
    *,
    artifact_id: str,
) -> None:
    """Record consumption only after the derived artifact is crash-safely stored."""
    for candidate_id in dict.fromkeys(candidate_ids):
        if generation_store.get_candidate(candidate_id) is not None:
            generation_store.accept_candidate(candidate_id, artifact_id)
