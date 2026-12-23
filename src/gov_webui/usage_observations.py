"""Optional provider observations. No value here grants admission or authority."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any
from urllib.parse import urlsplit

SCHEMA = "marginalia.provider-usage/v1"
RAW_LIMIT_BYTES = 16 * 1024
COUNTERS = (
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "reasoning_tokens",
    "cached_tokens",
    "cache_write_tokens",
)


def accounting_basis(model: Any) -> dict[str, Any]:
    """Freeze configured units/rates before execution, outside the response hash."""
    try:
        origin = urlsplit(model.base_url or "")
        known_usd = (
            origin.scheme == "https"
            and origin.hostname == "openrouter.ai"
            and origin.port in {None, 443}
            and model.protocol == "openai-compatible"
        )
    except ValueError:
        known_usd = False
    return {
        "schema": "marginalia.usage-basis/v1",
        "source": "configured_model_before_execution",
        "provider_id": model.provider_id,
        "configured_model_id": model.id,
        "model_id": model.model_id,
        "currency": "USD" if known_usd else None,
        "input_cost_per_million_usd": _amount(model.input_cost_per_million_usd),
        "output_cost_per_million_usd": _amount(model.output_cost_per_million_usd),
        "local_api_no_charge": model.inference == "local",
    }


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _amount(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except (OverflowError, ValueError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def _raw(value: Any) -> tuple[str, dict[str, Any] | None, str | None]:
    if value is None:
        return "missing", None, None
    if not isinstance(value, dict):
        return "invalid", None, None
    chunks: list[bytes] = []
    size = 0
    try:
        for piece in json.JSONEncoder(
            sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).iterencode(value):
            encoded = piece.encode("utf-8")
            size += len(encoded)
            if size > RAW_LIMIT_BYTES:
                return "omitted_size", None, None
            chunks.append(encoded)
        raw = b"".join(chunks)
        return "retained", json.loads(raw), hashlib.sha256(raw).hexdigest()
    except (TypeError, ValueError, OverflowError, RecursionError, UnicodeError):
        return "invalid", None, None


def capture_provider_usage(model: Any, body: str, usage: dict[str, int]) -> dict[str, Any]:
    """Retain decoded usage, bounded separately from the exact native body receipt.

    Unknown fields stay only in the encrypted response and accepted message.
    The derived index uses a closed numeric projection, never raw provider text.
    """
    raw = None
    document: Any = {}
    try:
        if model.protocol in {"existing-command", "local-command"} and (
            model.command is None or model.command.adapter != "claude-code"
        ):
            records = [json.loads(line) for line in body.splitlines() if line.strip()]
            document = next(
                (x for x in reversed(records) if isinstance(x, dict) and "usage" in x), {}
            )
        else:
            document = json.loads(body)
            if isinstance(document, list):
                document = next(
                    (x for x in document if isinstance(x, dict) and x.get("type") == "result"), {}
                )
        if isinstance(document, dict):
            raw = document.get("usage")
    except (ValueError, TypeError, RecursionError):
        pass
    raw_dict = raw if isinstance(raw, dict) else {}
    completion_details = raw_dict.get("completion_tokens_details")
    prompt_details = raw_dict.get("prompt_tokens_details")
    costs = raw_dict.get("cost_details")
    completion_details = completion_details if isinstance(completion_details, dict) else {}
    prompt_details = prompt_details if isinstance(prompt_details, dict) else {}
    costs = costs if isinstance(costs, dict) else {}
    prompt = _count(raw_dict.get("prompt_tokens", raw_dict.get("input_tokens")))
    completion = _count(raw_dict.get("completion_tokens", raw_dict.get("output_tokens")))
    reasoning = _count(completion_details.get("reasoning_tokens"))
    if reasoning is not None and (completion is None or reasoning > completion):
        reasoning = None
    reported = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": _count(raw_dict.get("total_tokens")),
        "reasoning_tokens": reasoning,
        "cached_tokens": _count(
            prompt_details.get("cached_tokens", raw_dict.get("cache_read_input_tokens"))
        ),
        "cache_write_tokens": _count(
            prompt_details.get("cache_write_tokens", raw_dict.get("cache_creation_input_tokens"))
        ),
        "cost": _amount(raw_dict.get("cost")),
        "upstream_inference_cost": _amount(costs.get("upstream_inference_cost")),
        "currency_declared": raw_dict.get("currency") is not None,
        "currency": "USD" if raw_dict.get("currency") == "USD" else None,
    }
    # A tool's USD-equivalent estimate is not evidence of a subscription charge.
    tool_cost = (
        document.get("total_cost_usd")
        if isinstance(document, dict)
        and model.command is not None
        and model.command.adapter == "claude-code"
        else None
    )
    tool_status, tool_raw, _ = _raw(
        {"total_cost_usd": tool_cost} if tool_cost is not None else None
    )
    status, retained, checksum = _raw(raw)
    return {
        "schema": SCHEMA,
        "protocol": model.protocol,
        "raw_status": status,
        "raw_usage": retained,
        "raw_usage_sha256": checksum,
        "raw_limit_bytes": RAW_LIMIT_BYTES,
        "reported": reported,
        "tool_reported_estimate_usd": _amount(tool_cost),
        "raw_cost_fields": tool_raw,
        "raw_cost_fields_status": tool_status,
    }


def numeric_projection(observation: Any, basis: Any = None) -> dict[str, Any] | None:
    """Closed, content-free facts for the derived attempt index."""
    if not isinstance(observation, dict) or observation.get("schema") != SCHEMA:
        return None
    reported = observation.get("reported")
    if not isinstance(reported, dict):
        return None
    basis = basis if isinstance(basis, dict) else {}
    currency = "USD" if basis.get("currency") == "USD" else None
    if reported.get("currency_declared") is True:
        currency = "USD" if reported.get("currency") == "USD" else None
    input_rate = _amount(basis.get("input_cost_per_million_usd"))
    output_rate = _amount(basis.get("output_cost_per_million_usd"))
    prompt, completion = (
        _count(reported.get("prompt_tokens")),
        _count(reported.get("completion_tokens")),
    )
    estimate = None
    if (
        input_rate is not None
        and output_rate is not None
        and prompt is not None
        and completion is not None
    ):
        try:
            estimate = _amount((prompt * input_rate + completion * output_rate) / 1_000_000)
        except OverflowError:
            pass
    result = {name: _count(reported.get(name)) for name in COUNTERS}
    if result["reasoning_tokens"] is not None and (
        completion is None or result["reasoning_tokens"] > completion
    ):
        result["reasoning_tokens"] = None
    result.update(
        reported_cost=_amount(reported.get("cost")),
        reported_currency=currency,
        reported_cost_usd=_amount(reported.get("cost")) if currency else None,
        upstream_inference_cost_usd=_amount(reported.get("upstream_inference_cost"))
        if currency
        else None,
        estimated_cost_usd=estimate,
        local_api_no_charge=basis.get("local_api_no_charge") is True,
        tool_reported_estimate_usd=_amount(observation.get("tool_reported_estimate_usd")),
        raw_status=observation.get("raw_status")
        if observation.get("raw_status") in ("retained", "missing", "invalid", "omitted_size")
        else "invalid",
    )
    return result


def validated_observation(value: Any) -> dict[str, Any] | None:
    """Malformed optional metadata never changes the authored outcome."""
    if not isinstance(value, dict) or value.get("schema") != SCHEMA:
        return None
    if not isinstance(value.get("reported"), dict):
        return None
    projected = numeric_projection(value)
    assert projected is not None
    status, raw, checksum = _raw(value.get("raw_usage"))
    if raw is None and value.get("raw_status") in ("missing", "invalid", "omitted_size"):
        status = value["raw_status"]
    protocol = value.get("protocol")
    if protocol not in (
        "openai-compatible",
        "anthropic-messages",
        "existing-command",
        "local-command",
    ):
        protocol = "unknown"
    tool_status, tool_raw, _ = _raw(value.get("raw_cost_fields"))
    if tool_raw is None and value.get("raw_cost_fields_status") in (
        "missing",
        "invalid",
        "omitted_size",
    ):
        tool_status = value["raw_cost_fields_status"]
    return {
        "schema": SCHEMA,
        "protocol": protocol,
        "raw_status": status,
        "raw_usage": raw,
        "raw_usage_sha256": checksum,
        "raw_limit_bytes": RAW_LIMIT_BYTES,
        "reported": {
            **{name: projected[name] for name in COUNTERS},
            "cost": projected["reported_cost"],
            "upstream_inference_cost": _amount(value["reported"].get("upstream_inference_cost")),
            "currency_declared": value["reported"].get("currency_declared") is True,
            "currency": "USD" if value["reported"].get("currency") == "USD" else None,
        },
        "tool_reported_estimate_usd": _amount(value.get("tool_reported_estimate_usd")),
        "raw_cost_fields": tool_raw,
        "raw_cost_fields_status": tool_status,
    }


def with_provider_usage(
    accounting: dict[str, Any], observation: Any, basis: Any = None
) -> dict[str, Any]:
    """Add optional observations without changing the normalized usage contract."""
    observation = validated_observation(observation)
    projected = numeric_projection(observation, basis)
    if projected is None:
        return accounting
    result = dict(accounting)
    result.update(
        usage_observation=observation,
        usage_basis=basis,
        reported_source="provider_reported"
        if any(projected[n] is not None for n in COUNTERS)
        else "unavailable",
        reported_cost=projected["reported_cost"],
        reported_currency=projected["reported_currency"],
        reported_cost_usd=projected["reported_cost_usd"],
        upstream_inference_cost_usd=projected["upstream_inference_cost_usd"],
        estimated_cost_usd=projected["estimated_cost_usd"],
        tool_reported_estimate_usd=projected["tool_reported_estimate_usd"],
    )
    for name in COUNTERS:
        result["reported_" + name] = projected[name]
    if projected["reported_cost_usd"] is not None:
        result.update(
            cost_status="reported",
            cost_usd=projected["reported_cost_usd"],
            cost_note="Reported account charge; provider billing remains authoritative. Configured estimates and upstream cost are separate observations.",
        )
    elif projected["local_api_no_charge"]:
        result.update(
            cost_status="known",
            cost_usd=0.0,
            cost_note="No provider API charge; local compute and electricity are not priced.",
        )
    elif projected["estimated_cost_usd"] is not None:
        result.update(
            cost_status="estimated",
            cost_usd=projected["estimated_cost_usd"],
            cost_note="Estimated from configured rates frozen before execution; provider billing remains authoritative.",
        )
    else:
        result.update(
            cost_status="unavailable",
            cost_usd=None,
            cost_note="Provider charge in a known currency is unavailable; no zero or price is inferred.",
        )
    return result
