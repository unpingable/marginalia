"""Fresh closure must agree across native custody and the durable attempt row."""

import json
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

from gov_webui.generation_worker import GovernedGeneration
from gov_webui.native_writer import (
    NativeHandoff,
    NativeTransition,
    clear_closed_intents,
    native_verification_ready,
)
from gov_webui.writer_lock import WriterLock


@pytest.mark.parametrize("terminal", ["success", "failure"])
@pytest.mark.parametrize(
    "mismatch",
    [
        None,
        "row_state",
        "outcome_attempt",
        "outcome_marker",
        "row_marker",
        "outcome_receipt",
        "native_outcome",
        "settlement_attempt",
        "settlement_marker",
        "settlement_issuance",
    ],
)
def test_fresh_closure_retains_intent_on_any_custody_contradiction(
    tmp_path, monkeypatch, terminal, mismatch
):
    custody = {"issuance": "issuance", "attempt": "attempt", "executor_marker": "marker"}
    settlement = {
        **custody,
        "outcome": terminal,
        "receipt": "receipt",
    }
    outcome = {"attempt": "attempt", "marker": "marker", "receipt": "receipt", "outcome": terminal}
    row_state, row_marker = terminal, "marker"
    if mismatch == "row_state":
        row_state = "failure" if terminal == "success" else "success"
    elif mismatch and mismatch.startswith("outcome_"):
        outcome[mismatch.removeprefix("outcome_")] = "substituted"
    elif mismatch == "row_marker":
        row_marker = "substituted"
    elif mismatch and mismatch.startswith("settlement_"):
        field = mismatch.removeprefix("settlement_")
        settlement["executor_marker" if field == "marker" else field] = "substituted"
    native_settlement = dict(settlement)
    if mismatch == "native_outcome":
        native_settlement["outcome"] = "failure" if terminal == "success" else "success"
    attempt_path = tmp_path / "attempts.sqlite"
    with sqlite3.connect(attempt_path) as db:
        db.execute(
            "CREATE TABLE executor_attempt (attempt TEXT, marker TEXT, state TEXT, outcome_json TEXT)"
        )
        db.execute(
            "INSERT INTO executor_attempt VALUES (?,?,?,?)",
            (
                "attempt",
                row_marker,
                row_state,
                json.dumps(outcome),
            ),
        )
    plan = SimpleNamespace(
        identity="plan", subject="subject", scope="scope", attempt_store=attempt_path
    )
    record = {
        "status": "settled",
        "custody": custody,
        "settlement": native_settlement,
        "executor_plan": "plan",
        "issuance": {"subject": "subject", "scope": "scope"},
    }
    # Substitute only native process observations. Execute the real validator,
    # real SQLite query, durable intent and clear operation.
    monkeypatch.setattr(
        "gov_webui.generation_worker.subprocess.run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 0, json.dumps({"record": record}).encode(), b""
        ),
    )
    governed = GovernedGeneration.__new__(GovernedGeneration)
    governed.context_root = tmp_path
    governed.database = tmp_path / "campaign.sqlite"
    governed.config = SimpleNamespace(docket=tmp_path / "docket", command_timeout_seconds=1)
    governed._run = lambda *args: {
        "current": {
            "state": {
                "settled_observation_required": {
                    "dispatch": {"custody": custody},
                    "settlement": settlement,
                }
            }
        }
    }
    lock = WriterLock(tmp_path, create=True)
    with NativeTransition(
        lock,
        project_id="project",
        request_id="request",
        dispatch_id="dispatch",
        request_digest="digest",
        plan_id="plan",
        operation="recover",
        timeout_seconds=2,
    ) as owner:
        owner.set_process(2**30)
        client = NativeHandoff.from_environment(
            "plan", "digest", "dispatch", environment=owner.environment()
        )
        client.finish()
        owner.command_finished(returncode=0)
    before = owner.path.read_bytes()
    assert governed._native_closure(plan) is (mismatch is None)
    clear_closed_intents(
        lock,
        project_id="project",
        request_id="request",
        dispatch_id="dispatch",
        plan_id="plan",
        prove_closed=lambda: governed._native_closure(plan),
    )
    if mismatch is None:
        assert not owner.path.exists()
        assert native_verification_ready(tmp_path)
    else:
        assert owner.path.read_bytes() == before
        assert not native_verification_ready(tmp_path)
