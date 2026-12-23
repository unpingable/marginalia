# SPDX-License-Identifier: Apache-2.0
"""Application authority for revision-checked candidate insertion."""

from __future__ import annotations

from dataclasses import dataclass
from functools import wraps
from gov_webui.writer_lock import WriterLockRequired, writer_scope, store_writer_lock
from gov_webui.writer_placement import validate_captured_lock
from enum import StrEnum
import logging
from pathlib import Path
from typing import Any, Callable

from gov_webui.evidence_store import EncryptedEvidenceStore
from gov_webui.generation_outcome import (
    AuthoredGeneration,
    BlockedGeneration,
    GenerationFailureKind,
    InvalidGenerationResult,
    classify_daemon_result,
)
from gov_webui.generation_store import GenerationStore
from gov_webui.project_state import canon_fingerprint, guidance_fingerprint, project_state_lock
from gov_webui.research_mode import ConversationMode, ResearchOrigin, accept_research
from gov_webui.session_store import CandidateWriteResult, SessionMessage, SessionStore


class AcceptanceStatus(StrEnum):
    ACCEPTED = "accepted"
    ALREADY_ACCEPTED = "already_accepted"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class AcceptanceResult:
    status: AcceptanceStatus
    message_id: str | None = None
    reason: str | None = None
    failure_type: str | None = None
    """Machine-readable class from the shared taxonomy, for BLOCKED results.

    A context race (session revision, accepted canon, or project guidance moved
    while the provider was working) reports `stale_context`. Callers and the
    browser must branch on this rather than on `reason` prose.
    """


def _acceptance_transaction(method):
    @wraps(method)
    def locked(*args, **kwargs):
        store = kwargs["generation_store"]
        if store.writer_lock is None:
            raise WriterLockRequired("candidate acceptance requires writer_lock")
        store_writer_lock(kwargs["session_store"])
        store_writer_lock(kwargs["evidence_store"])
        validate_captured_lock(kwargs["context_root"], store.writer_lock)
        with writer_scope(store):
            return method(*args, **kwargs)

    return locked


@_acceptance_transaction
def accept_candidate(
    *,
    generation_store: GenerationStore,
    evidence_store: EncryptedEvidenceStore,
    session_store: SessionStore,
    context_root: Path,
    project_id: str,
    candidate_id: str,
    accounting_resolver: Callable[
        [str, str, dict[str, int], int | None, dict[str, Any] | None], dict[str, Any]
    ]
    | None = None,
    corrected_text: str | None = None,
    continuity_override_reason: str | None = None,
) -> AcceptanceResult:
    """Accept once while revision, canon, and guidance remain frozen."""
    candidate = generation_store.get_candidate(candidate_id)
    if candidate is None:
        raise KeyError(candidate_id)
    request = generation_store.get_request(candidate.logical_request_id)
    dispatch = generation_store.get_dispatch(candidate.dispatch_id)
    if request is None or dispatch is None:
        raise RuntimeError("candidate custody record is incomplete")
    if request.project_id != project_id:
        raise PermissionError("candidate belongs to another project")
    if request.purpose != "conversation":
        raise PermissionError("candidate is not eligible for conversation acceptance")

    with project_state_lock(context_root):
        # This must precede current fingerprint checks. A crash after insertion
        # establishes historical acceptance even if canon legitimately changed.
        prior = session_store.candidate_message_id(request.session_id, candidate_id)
        if prior is not None:
            generation_store.accept_candidate(candidate_id, prior)
            return AcceptanceResult(AcceptanceStatus.ALREADY_ACCEPTED, message_id=prior)

        session = session_store.get(request.session_id)
        if session is None:
            return _block(
                generation_store,
                candidate_id,
                "target session no longer exists",
                failure_type=GenerationFailureKind.STALE_CONTEXT,
            )
        if session.revision != request.expected_revision:
            return _block(
                generation_store,
                candidate_id,
                "session revision changed",
                failure_type=GenerationFailureKind.STALE_CONTEXT,
            )
        if canon_fingerprint(context_root) != request.canon_fingerprint:
            return _block(
                generation_store,
                candidate_id,
                "accepted canon changed",
                failure_type=GenerationFailureKind.STALE_CONTEXT,
            )
        if guidance_fingerprint(context_root) != request.guidance_fingerprint:
            return _block(
                generation_store,
                candidate_id,
                "project guidance changed",
                failure_type=GenerationFailureKind.STALE_CONTEXT,
            )

        response = evidence_store.read_reference(
            candidate.evidence_ref, actor="generation-acceptance"
        )
        try:
            outcome = classify_daemon_result(response, dispatch.actual_model)
        except InvalidGenerationResult as exc:
            return _block(
                generation_store,
                candidate_id,
                f"response is not authored output: {exc}",
                failure_type=GenerationFailureKind.INVALID_RESULT,
            )
        if isinstance(outcome, BlockedGeneration):
            return _block(generation_store, candidate_id, "governor response requires review")
        assert isinstance(outcome, AuthoredGeneration)

        # Recover only a derived projection after candidate retention; no
        # provider re-execution or new price basis is authorized by this read.
        usage_basis = None
        try:
            generation_store.record_usage_observation(candidate.id, response)
            usage_basis = generation_store.usage_basis(dispatch.id)
        except Exception:
            logging.getLogger(__name__).warning("generation_usage_projection_unavailable")

        authored_content = outcome.content
        if corrected_text is not None:
            authored_content = corrected_text.strip()
            if not authored_content:
                return _block(
                    generation_store,
                    candidate_id,
                    "corrected response is empty",
                    failure_type=GenerationFailureKind.INVALID_RESULT,
                )

        provider_request = generation_store.request_payload(request.id)
        turn = provider_request.get("turn", {})
        mode = ConversationMode(turn.get("mode", "writing"))
        if session.mode is not ConversationMode(turn.get("session_mode", mode)):
            return _block(
                generation_store,
                candidate_id,
                "conversation mode changed",
                failure_type=GenerationFailureKind.STALE_CONTEXT,
            )

        # Deterministic application policy remains outside ag-ng. The provider
        # response is evidence, not acceptance authority. Warning-only reports
        # are advisory; correction/rejection findings require an explicit writer
        # fix or proceed decision.
        from gov_webui.writer_continuity import (
            ContinuityChecker,
            RecommendedAction,
            create_registry,
        )

        if mode is ConversationMode.WRITING:
            report = ContinuityChecker().check(
                authored_content,
                create_registry(context_root / ".governor").all(),
            )
            requires_resolution = (
                not report.passed and report.recommended_action is not RecommendedAction.ACCEPT
            )
            if requires_resolution and not continuity_override_reason:
                return _block(
                    generation_store,
                    candidate_id,
                    "response conflicts with accepted story constraints",
                    detail={
                        "conflict": {
                            "violations": [item.to_dict() for item in report.violations],
                            "recommended_action": report.recommended_action.value,
                            "checked_anchors": report.checked_anchors,
                        }
                    },
                )

        prompts = provider_request.get("messages")
        pending_user = next(
            (
                item.get("content")
                for item in reversed(prompts if isinstance(prompts, list) else [])
                if isinstance(item, dict) and item.get("role") == "user"
            ),
            None,
        )
        pending_user = turn.get("question", pending_user)
        if not isinstance(pending_user, str) or not pending_user.strip():
            return _block(
                generation_store,
                candidate_id,
                "frozen request has no user turn",
                failure_type=GenerationFailureKind.INVALID_RESULT,
            )
        research = None
        if mode is ConversationMode.RESEARCH:
            try:
                if corrected_text is not None or continuity_override_reason is not None:
                    raise ValueError("A research answer has to be accepted as retrieved.")
                research = accept_research(
                    authored_content,
                    pending_user,
                    turn["lookup"],
                    passages=turn.get("passages"),
                    origin=ResearchOrigin(
                        project_id=request.project_id,
                        session_id=request.session_id,
                        request_id=request.id,
                    ),
                )
                authored_content = research.display_text()
            except (KeyError, ValueError) as exc:
                return _block(
                    generation_store,
                    candidate_id,
                    str(exc)
                    if not isinstance(exc, KeyError)
                    else "The research response has no retained evidence.",
                    failure_type=GenerationFailureKind.INVALID_RESULT,
                )
        try:
            accounting = (
                accounting_resolver(
                    dispatch.actual_model,
                    dispatch.actual_route,
                    outcome.usage,
                    request.estimated_prompt_tokens,
                    outcome.execution_identity,
                )
                if accounting_resolver
                else None
            )
        except ValueError:
            return _block(
                generation_store,
                candidate_id,
                "provider evidence identity differs from the frozen dispatch",
                failure_type=GenerationFailureKind.INVALID_RESULT,
            )
        messages = [
            SessionMessage.create(role="user", content=pending_user, mode=mode),
            SessionMessage.create(
                role="assistant",
                content=authored_content,
                model=outcome.model,
                usage=outcome.usage,
                provider_id=dispatch.actual_route,
                model_id=(accounting or {}).get("model_id", dispatch.actual_model),
                accounting=accounting,
                generation_candidate_id=candidate_id,
                usage_observation=outcome.usage_observation,
                usage_basis=usage_basis,
                mode=mode,
                research=research,
            ),
        ]
        result, message_id = session_store.append_candidate_if_revision(
            request.session_id,
            request.expected_revision,
            candidate_id,
            messages,
        )
        if result is CandidateWriteResult.CONFLICT:
            return _block(
                generation_store,
                candidate_id,
                "session revision changed",
                failure_type=GenerationFailureKind.STALE_CONTEXT,
            )
        if result is CandidateWriteResult.NOT_FOUND:
            return _block(
                generation_store,
                candidate_id,
                "target session no longer exists",
                failure_type=GenerationFailureKind.STALE_CONTEXT,
            )
        assert message_id is not None
        generation_store.accept_candidate(candidate_id, message_id)
        status = (
            AcceptanceStatus.ALREADY_ACCEPTED
            if result is CandidateWriteResult.ALREADY_COMMITTED
            else AcceptanceStatus.ACCEPTED
        )
        return AcceptanceResult(status, message_id=message_id)


def _block(
    store: GenerationStore,
    candidate_id: str,
    reason: str,
    *,
    failure_type: str | None = None,
    detail: dict[str, Any] | None = None,
) -> AcceptanceResult:
    store.block_candidate(candidate_id, reason, failure_type=failure_type, detail=detail)
    return AcceptanceResult(AcceptanceStatus.BLOCKED, reason=reason, failure_type=failure_type)
