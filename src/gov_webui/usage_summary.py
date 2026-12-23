"""Read-only totals over project-owned recorded attempts, with explicit coverage."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal, localcontext
import math
import re
from typing import Any

from gov_webui.usage_observations import COUNTERS


def _numeric(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _amount_total(values: list[Any]) -> dict[str, Any]:
    known = [value for value in values if _numeric(value)]
    with localcontext() as context:
        # All inputs are finite binary64-compatible observations. Preserve
        # small values when adding them to large ones without float summation.
        context.prec = 700
        total = sum((Decimal(str(x)) for x in known), Decimal(0))
    return {
        "amount": str(total) if known else None,
        "records_with_value": len(known),
        "records_without_value": len(values) - len(known),
    }


def summarize_attempts(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """A copied message is not another attempt; an unknown outcome is not free."""
    executions: dict[str, dict[str, Any]] = {}
    conflicts: set[str] = set()
    duplicates = 0
    for row in rows:
        native = row.get("provider_execution_id")
        key = (
            native
            if isinstance(native, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", native)
            else "dispatch:" + row["id"]
        )
        if key in executions:
            duplicates += 1
            previous = executions[key]
            identities = ("actual_route", "actual_model", "purpose")
            observed = ("response_digest", "projection")
            if any(previous[name] != row[name] for name in identities) or any(
                previous.get(name) is not None
                and row.get(name) is not None
                and previous[name] != row[name]
                for name in observed
            ):
                conflicts.add(key)
            else:
                # Recovery can retain a richer observation for the same
                # execution. Missing data is not a contradictory observation.
                executions[key] = {
                    **previous,
                    **{
                        name: row[name]
                        for name in observed
                        if previous.get(name) is None and row.get(name) is not None
                    },
                }
            continue
        executions[key] = row
    selected = []
    for key, row in executions.items():
        copy = dict(row)
        if key in conflicts:
            copy["projection"] = None
        selected.append(copy)

    def totals(items: list[dict[str, Any]]) -> dict[str, Any]:
        projections = [
            x.get("projection") if isinstance(x.get("projection"), dict) else {} for x in items
        ]
        counters = {}
        for name in COUNTERS:
            known = [
                p[name]
                for p in projections
                if isinstance(p.get(name), int) and not isinstance(p[name], bool) and p[name] >= 0
            ]
            counters[name] = {
                "known_sum": sum(known) if known else None,
                "records_with_value": len(known),
                "records_without_value": len(items) - len(known),
            }
        return {
            "attempts": len(items),
            "statuses": dict(sorted(Counter(x["logical_status"] for x in items).items())),
            "observation_states": dict(
                sorted(Counter(p.get("raw_status", "unavailable") for p in projections).items())
            ),
            "tokens": counters,
            "reported_account_cost_usd": _amount_total(
                [p.get("reported_cost_usd") for p in projections]
            ),
            "reported_upstream_cost_usd": _amount_total(
                [p.get("upstream_inference_cost_usd") for p in projections]
            ),
            "configured_estimate_usd": _amount_total(
                [p.get("estimated_cost_usd") for p in projections]
            ),
            "tool_reported_estimate_usd": _amount_total(
                [p.get("tool_reported_estimate_usd") for p in projections]
            ),
            "known_local_api_no_charge_records": sum(
                p.get("local_api_no_charge") is True for p in projections
            ),
            "reported_cost_currency_unavailable_records": sum(
                p.get("reported_cost") is not None and p.get("reported_currency") is None
                for p in projections
            ),
        }

    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for row in selected:
        groups.setdefault((row["purpose"], row["actual_route"], row["actual_model"]), []).append(
            row
        )
    return {
        "schema": "marginalia.usage-summary/v1",
        "scope": "Recorded dispatch attempts owned by this project; inherited conversation copies are not new executions. Attempts can include refusals before sending. Unknown or missing observations are not treated as free.",
        "dispatch_records": len(rows),
        "duplicate_execution_records_excluded": duplicates,
        "conflicting_execution_records": len(conflicts),
        "totals": totals(selected),
        "groups": [
            {
                "purpose": purpose,
                "configured_provider_id": route,
                "configured_model_id": model,
                **totals(items),
            }
            for (purpose, route, model), items in sorted(groups.items())
        ],
        "billing_note": "Reported account charges, upstream cost and configured estimates are separate; do not add them together. Missing/expired legacy observations limit coverage. This is not a complete provider invoice or a quota.",
    }
