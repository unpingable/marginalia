# SPDX-License-Identifier: Apache-2.0
"""Typed outcomes at Marginalia's governed-generation boundary."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from gov_webui.usage_observations import validated_observation


class GenerationFailureKind(StrEnum):
    """Operational failure classes that must never become authored text."""

    TIMEOUT = "timeout"
    AUTHENTICATION = "authentication"
    PROJECT_PAUSED = "project_paused"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    PROVIDER_EXECUTION = "provider_execution"
    TRANSPORT = "transport"
    INVALID_RESULT = "invalid_result"
    STALE_CONTEXT = "stale_context"
    CONTEXT_MAINTENANCE = "context_maintenance"
    CONTEXT_TOO_LARGE = "context_too_large"
    SERVICE_MAINTENANCE = "service_maintenance"
    CLIENT_OUTDATED = "client_outdated"
    INTERNAL = "internal"


class InvalidGenerationResult(RuntimeError):
    """The provider/daemon returned no usable governed authored result."""


class ModelMismatchGenerationResult(InvalidGenerationResult):
    """The daemon substituted a model after explicit selection."""


@dataclass(frozen=True)
class AuthoredGeneration:
    outcome: Literal["authored"]
    content: str
    model: str
    usage: dict[str, int]
    receipt: dict[str, Any]
    execution_identity: dict[str, Any] | None = None
    footer: str | None = None
    usage_observation: dict[str, Any] | None = None


@dataclass(frozen=True)
class BlockedGeneration:
    outcome: Literal["blocked"]
    pending: dict[str, Any]
    model: str
    receipt: dict[str, Any]


@dataclass(frozen=True)
class FailedGeneration:
    outcome: Literal["failure"]
    kind: GenerationFailureKind
    message: str
    retryable: bool
    incident_id: str


GenerationOutcome = AuthoredGeneration | BlockedGeneration | FailedGeneration


def classify_daemon_result(
    result: Any, requested_model: str
) -> AuthoredGeneration | BlockedGeneration:
    """Convert an untyped daemon payload into a content-safe terminal outcome."""
    if not isinstance(result, dict):
        raise InvalidGenerationResult("governor returned a non-object generation result")

    receipt = result.get("receipt")
    if not isinstance(receipt, dict) or not isinstance(receipt.get("receipt_id"), str):
        raise InvalidGenerationResult("governor result omitted its authority receipt")

    model = result.get("model") or requested_model
    if not isinstance(model, str) or not model:
        raise InvalidGenerationResult("governor result omitted the generated model")

    pending = result.get("pending")
    if pending is not None:
        if not isinstance(pending, dict):
            raise InvalidGenerationResult("governor returned malformed pending state")
        return BlockedGeneration(outcome="blocked", pending=pending, model=model, receipt=receipt)

    content = result.get("content")
    if not isinstance(content, str) or not content.strip():
        raise InvalidGenerationResult("provider returned no usable authored content")

    raw_usage = result.get("usage") or {}
    if not isinstance(raw_usage, dict):
        raise InvalidGenerationResult("provider returned malformed usage data")
    usage: dict[str, int] = {}
    for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = raw_usage.get(name, 0)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise InvalidGenerationResult("provider returned malformed usage data")
        usage[name] = value

    reasoning = raw_usage.get("reasoning_tokens")
    if (
        isinstance(reasoning, int)
        and not isinstance(reasoning, bool)
        and 0 <= reasoning <= usage["completion_tokens"]
    ):
        usage["reasoning_tokens"] = reasoning

    footer = result.get("footer")
    if footer is not None and not isinstance(footer, str):
        raise InvalidGenerationResult("governor returned a malformed status footer")

    execution_identity = result.get("execution_identity")
    if execution_identity is not None:
        if not isinstance(execution_identity, dict):
            raise InvalidGenerationResult("provider returned malformed execution identity")
        required = {
            "configured_provider_id",
            "configured_model_id",
            "observed_provider_id",
            "observed_model_id",
            "observed_status",
        }
        if set(execution_identity) != required:
            raise InvalidGenerationResult("provider returned malformed execution identity")
        if execution_identity["observed_status"] not in {"attested", "unavailable"}:
            raise InvalidGenerationResult("provider returned malformed execution identity")
        for name in {"configured_provider_id", "configured_model_id"}:
            if not isinstance(execution_identity[name], str) or not execution_identity[name]:
                raise InvalidGenerationResult("provider returned malformed execution identity")
        for name in {"observed_provider_id", "observed_model_id"}:
            if execution_identity[name] is not None and not isinstance(
                execution_identity[name], str
            ):
                raise InvalidGenerationResult("provider returned malformed execution identity")
        if (
            execution_identity["observed_status"] == "attested"
            and execution_identity["observed_provider_id"] is None
            and execution_identity["observed_model_id"] is None
        ):
            raise InvalidGenerationResult("provider returned malformed execution identity")

    return AuthoredGeneration(
        outcome="authored",
        content=content,
        model=model,
        usage=usage,
        receipt=receipt,
        execution_identity=execution_identity,
        footer=footer,
        usage_observation=validated_observation(result.get("usage_observation")),
    )
