# SPDX-License-Identifier: Apache-2.0
"""Token-budgeted construction of fiction generation context."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Protocol, Sequence

from pydantic import ValidationError

from gov_webui.context_summary import (
    ContextMaintenanceRequired,
    ContextPolicy,
    ContextSummary,
    ContextTooLarge,
    render_summary,
)
from gov_webui.session_store import ChatSession, SessionMessage
from gov_webui.model_providers import ConfiguredModel


class TokenCounter(Protocol):
    def count_text(self, text: str) -> int: ...
    def count_messages(self, messages: Sequence[dict[str, str]]) -> int: ...


class TiktokenCounter:
    """A real BPE token count with an explicit uncertainty margin."""

    def __init__(self, encoding_name: str = "o200k_base", safety_multiplier: float = 1.0):
        try:
            import tiktoken
        except ImportError as exc:  # pragma: no cover - deployment configuration failure
            raise RuntimeError("bounded context requires the tiktoken runtime dependency") from exc
        self.encoding = tiktoken.get_encoding(encoding_name)
        self.safety_multiplier = safety_multiplier

    def count_text(self, text: str) -> int:
        return math.ceil(len(self.encoding.encode(text)) * self.safety_multiplier)

    def count_messages(self, messages: Sequence[dict[str, str]]) -> int:
        raw = sum(
            len(self.encoding.encode(item["role"])) + len(self.encoding.encode(item["content"])) + 6
            for item in messages
        )
        return math.ceil(raw * self.safety_multiplier)


@dataclass(frozen=True)
class ContextMetrics:
    full_history_tokens: int
    application_tokens: int
    predicted_provider_tokens: int
    component_tokens: dict[str, int]
    recent_message_count: int
    summarized_message_count: int
    compacted: bool


@dataclass(frozen=True)
class BoundedGenerationContext:
    messages: list[dict[str, str]]
    metrics: ContextMetrics
    source_revision: int


def as_messages(items: Sequence[SessionMessage]) -> list[dict[str, str]]:
    return [item.as_context_message() for item in items]


def pair_boundaries(messages: Sequence[SessionMessage]) -> list[int]:
    """Candidate prefix ends that never split a user/assistant exchange."""
    boundaries = [0]
    index = 0
    while index < len(messages):
        if (
            messages[index].role == "user"
            and index + 1 < len(messages)
            and messages[index + 1].role == "assistant"
        ):
            index += 2
        else:
            index += 1
        boundaries.append(index)
    return boundaries


def choose_summary_prefix(
    session: ChatSession,
    fixed_messages: list[dict[str, str]],
    pending_user: str,
    policy: ContextPolicy,
    counter: TokenCounter,
    additional_reserve_tokens: int = 0,
) -> list[SessionMessage]:
    """Choose the smallest old prefix whose replacement leaves a safe suffix."""
    mandatory = [*fixed_messages, {"role": "user", "content": pending_user}]
    mandatory_tokens = counter.count_messages(mandatory)
    allowance = (
        policy.application_tokens
        - mandatory_tokens
        - policy.summary_max_tokens
        - additional_reserve_tokens
    )
    if allowance < 0:
        raise ContextTooLarge("mandatory project context and prompt exceed the input budget")
    for boundary in pair_boundaries(session.messages):
        suffix = as_messages(session.messages[boundary:])
        if counter.count_messages(suffix) <= allowance:
            return session.messages[:boundary]
    raise ContextTooLarge("recent authored context cannot fit the input budget")


def effective_context_policy(
    policy: ContextPolicy,
    context_window_tokens: int | None,
    *,
    provider_overhead_tokens: int | None = None,
    output_reserve_tokens: int | None = None,
    max_output_tokens: int | None = None,
) -> ContextPolicy:
    """Narrow the project budget to what the selected model can actually accept.

    ``target_provider_input_tokens`` is a per-project intent. A model declaring a
    smaller window cannot honour it, and launching anyway turns a knowable
    admission decision into an opaque provider error. Narrowing here keeps one
    authority for the budget: everything downstream reads the returned policy.

    A model whose window cannot satisfy the project's own floors is rejected as
    too large rather than silently truncated.
    """
    narrowed = policy.model_dump()
    if provider_overhead_tokens is not None:
        narrowed["provider_overhead_tokens"] = provider_overhead_tokens
    reserve = (
        output_reserve_tokens if output_reserve_tokens is not None else policy.output_reserve_tokens
    )
    # The actual output request may exceed the old project-wide default. Never
    # admit using a smaller reserve than the capacity sent to the endpoint.
    narrowed["output_reserve_tokens"] = max(reserve, max_output_tokens or 0)
    if context_window_tokens is not None:
        narrowed["target_provider_input_tokens"] = min(
            policy.target_provider_input_tokens,
            context_window_tokens - narrowed["output_reserve_tokens"],
        )
    if narrowed == policy.model_dump():
        return policy
    try:
        return ContextPolicy(**narrowed)
    except ValidationError as exc:
        raise ContextTooLarge(
            "the selected model's context window is too small for this project's "
            f"context policy (window={context_window_tokens}, "
            f"output_reserve={narrowed['output_reserve_tokens']}, "
            f"provider_overhead={narrowed['provider_overhead_tokens']})"
        ) from exc


def model_context_policy(policy: ContextPolicy, model: ConfiguredModel | None) -> ContextPolicy:
    """One route's reservations, used by admission and maintenance planning."""
    if model is None:
        return effective_context_policy(policy, None)
    return effective_context_policy(
        policy,
        model.context_window_tokens,
        provider_overhead_tokens=model.provider_overhead_tokens,
        output_reserve_tokens=model.output_reserve_tokens,
        max_output_tokens=model.max_output_tokens,
    )


def maintenance_lookahead_tokens(policy: ContextPolicy) -> int:
    """Reserve meaningful growth so maintenance stays ahead of interactive use."""
    return min(12_000, policy.application_tokens // 3)


def choose_maintenance_prefix(
    session: ChatSession,
    fixed_messages: list[dict[str, str]],
    policy: ContextPolicy,
    counter: TokenCounter,
) -> list[SessionMessage]:
    """Prefer growth headroom, but never make it a prerequisite for preparation."""
    try:
        return choose_summary_prefix(
            session,
            fixed_messages,
            "Continue the story.",
            policy,
            counter,
            additional_reserve_tokens=maintenance_lookahead_tokens(policy),
        )
    except ContextTooLarge:
        return choose_summary_prefix(
            session,
            fixed_messages,
            "Continue the story.",
            policy,
            counter,
        )


def build_generation_context(
    *,
    session: ChatSession,
    pending_user: str,
    fixed_messages: list[dict[str, str]],
    policy: ContextPolicy,
    counter: TokenCounter,
    summary: ContextSummary | None,
    additional_reserve_tokens: int = 0,
) -> BoundedGenerationContext:
    durable = as_messages(session.messages)
    pending = {"role": "user", "content": pending_user}
    full = [*fixed_messages, *durable, pending]
    full_tokens = counter.count_messages(full)

    application_limit = policy.application_tokens - additional_reserve_tokens
    if application_limit < 0:
        raise ContextTooLarge("additional context reserve exceeds the application budget")

    if full_tokens <= application_limit:
        components = {
            "fixed": counter.count_messages(fixed_messages),
            "summary": 0,
            "recent": counter.count_messages(durable),
            "prompt": counter.count_messages([pending]),
        }
        return BoundedGenerationContext(
            messages=full,
            metrics=ContextMetrics(
                full_history_tokens=full_tokens,
                application_tokens=full_tokens,
                predicted_provider_tokens=full_tokens + policy.provider_overhead_tokens,
                component_tokens=components,
                recent_message_count=len(durable),
                summarized_message_count=0,
                compacted=False,
            ),
            source_revision=session.revision,
        )

    def _requirement() -> int:
        """The coverage a fresh plan would need, measured only when blocking."""
        return len(
            choose_summary_prefix(
                session,
                fixed_messages,
                pending_user,
                policy,
                counter,
                additional_reserve_tokens=additional_reserve_tokens,
            )
        )

    if summary is None:
        raise ContextMaintenanceRequired(
            "long conversation has no valid derived summary",
            required_covered_messages=_requirement(),
        )

    # Try the context that actually exists before asking for a bigger one.
    #
    # `choose_summary_prefix` plans against `summary_max_tokens`, the largest a
    # summary is allowed to become. The summary in hand is usually smaller, so
    # planning can demand coverage that the real composition does not need — and
    # while maintenance produces that surplus coverage the writer is told to wait
    # for preparation that was never necessary. Compose with the real summary and
    # measure. Only a measurement that genuinely overflows may block a turn.
    covered = len(summary.source.covered_message_ids)
    if covered <= len(durable):
        recent = durable[covered:]
        summary_message = render_summary(summary)
        bounded = [*fixed_messages, summary_message, *recent, pending]
        # Preserve a recent research exchange outside the model-written story summary.
        for index in range(covered - 1, 0, -1):
            answer = session.messages[index]
            if answer.research is None:
                continue
            question = session.messages[index - 1]
            research_memory = [
                question.as_context_message(),
                answer.as_context_message(),
            ]
            augmented = [*fixed_messages, summary_message, *research_memory, *recent, pending]
            if counter.count_messages(augmented) <= application_limit:
                bounded = augmented
                recent = [*research_memory, *recent]
            break
        application_tokens = counter.count_messages(bounded)
        if application_tokens <= application_limit:
            components = {
                "fixed": counter.count_messages(fixed_messages),
                "summary": counter.count_messages([summary_message]),
                "recent": counter.count_messages(recent),
                "prompt": counter.count_messages([pending]),
            }
            return BoundedGenerationContext(
                messages=bounded,
                metrics=ContextMetrics(
                    full_history_tokens=full_tokens,
                    application_tokens=application_tokens,
                    predicted_provider_tokens=(
                        application_tokens + policy.provider_overhead_tokens
                    ),
                    component_tokens=components,
                    recent_message_count=len(recent),
                    summarized_message_count=covered,
                    compacted=True,
                ),
                source_revision=session.revision,
            )

    raise ContextMaintenanceRequired(
        "derived summary does not cover enough older history",
        required_covered_messages=_requirement(),
    )
