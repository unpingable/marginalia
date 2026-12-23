# SPDX-License-Identifier: Apache-2.0
"""Closed regression vectors; executable witness code is operator owned.

The controller validates vectors without importing a candidate. Only the isolated
test process invokes ``evaluate`` against the admitted candidate package.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


SCHEMA = "marginalia.remediation-parser-witness/v1"
MAX_BYTES = 16_384


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate witness key")
        value[key] = item
    return value


def validate_witness(content: bytes) -> dict[str, Any]:
    if not isinstance(content, bytes) or not 1 <= len(content) <= MAX_BYTES:
        raise ValueError("witness size outside admitted bound")
    value = json.loads(
        content,
        object_pairs_hook=_object,
        parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite")),
    )
    if (
        not isinstance(value, dict)
        or set(value) != {"schema", "cases"}
        or value["schema"] != SCHEMA
    ):
        raise ValueError("unsupported witness shape")
    cases = value["cases"]
    if not isinstance(cases, list) or not 1 <= len(cases) <= 16:
        raise ValueError("witness case count outside bound")
    for case in cases:
        if not isinstance(case, dict) or set(case) != {
            "protocol",
            "model_id",
            "response",
            "expected",
        }:
            raise ValueError("witness case shape differs")
        if not isinstance(case["protocol"], str) or case["protocol"] not in {
            "openai-compatible",
            "anthropic-messages",
        }:
            raise ValueError("witness protocol unsupported")
        if not isinstance(case["model_id"], str) or not 1 <= len(case["model_id"]) <= 128:
            raise ValueError("witness model identity invalid")
        if not isinstance(case["response"], dict):
            raise ValueError("witness response must be structured synthetic JSON")
        expected = case["expected"]
        if not isinstance(expected, dict) or set(expected) != {"outcome", "content"}:
            raise ValueError("witness expected shape differs")
        if not isinstance(expected["outcome"], str) or expected["outcome"] not in {
            "authored",
            "ProviderOutcomeUnknown",
            "ProviderDefinitiveFailure",
        }:
            raise ValueError("witness outcome invalid")
        if expected["outcome"] == "authored":
            if (
                not isinstance(expected["content"], str)
                or not 1 <= len(expected["content"]) <= 4096
            ):
                raise ValueError("witness authored text invalid")
        elif expected["content"] is not None:
            raise ValueError("non-authored witness must not claim canonical content")

    # JSON bounds also limit nesting before tool execution; explicit depth keeps
    # nested evidence from exhausting a trusted validation process.
    def depth(item, level=0):
        if level > 16:
            raise ValueError("witness nesting outside bound")
        if isinstance(item, dict):
            for child in item.values():
                depth(child, level + 1)
        elif isinstance(item, list):
            for child in item:
                depth(child, level + 1)

    depth(value)
    return value


def evaluate(content: bytes) -> dict[str, Any]:
    """Invoke inside the fixed network-disabled qualification container only."""
    from gov_webui.ag_provider_gateway import AgProviderGateway
    from gov_webui.model_providers import ConfiguredModel

    value = validate_witness(content)
    results = []
    for index, case in enumerate(value["cases"]):
        model = ConfiguredModel(
            id="synthetic-witness",
            label="Synthetic witness",
            provider_id="fixture",
            model_id=case["model_id"],
            protocol=case["protocol"],
            base_url=None,
            api_key_env=None,
            connect_timeout_seconds=1,
            read_timeout_seconds=1,
            timeout_seconds=1,
        )
        try:
            text, _, _ = AgProviderGateway._parse_body(model, json.dumps(case["response"]))
            observed = {"outcome": "authored", "content": text}
        except Exception as exc:
            observed = {"outcome": type(exc).__name__, "content": None}
        results.append(
            {
                "case": index,
                "passed": observed == case["expected"],
                "observed_outcome": observed["outcome"],
            }
        )
    return {
        "schema": "marginalia.remediation-witness-result/v1",
        "witness_sha256": hashlib.sha256(content).hexdigest(),
        "passed": all(item["passed"] for item in results),
        "cases": results,
    }


def canonical_reproducer() -> bytes:
    """Frozen ordinary completion invariant; no incident testimony is executable."""
    value = {
        "schema": SCHEMA,
        "cases": [
            {
                "protocol": "openai-compatible",
                "model_id": "synthetic-model",
                "response": {
                    "model": "synthetic-model",
                    "choices": [
                        {
                            "message": {"content": "A synthetic complete response."},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 5},
                },
                "expected": {"outcome": "authored", "content": "A synthetic complete response."},
            }
        ],
    }
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
