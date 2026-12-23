# SPDX-License-Identifier: Apache-2.0
"""Closed Docket transport for operator-installed remediation action handlers."""

from __future__ import annotations

from gov_webui.writer_placement import reject_captured_paths

from gov_webui.writer_lock import WriterLock

import hashlib
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from gov_webui.generation_boundaries import canonical
from gov_webui.generation_executor import (
    AttemptState,
    DocketDispatch,
    ExecutorAttemptStore,
    ExecutorOutcome,
)
from gov_webui.generation_worker import GovernedGeneration
from gov_webui.remediation_boundaries import (
    MAX_JSON_BYTES,
    PLAN_SCHEMA,
    RemediationActionPlan,
    RemediationRefusal,
    RemediationRuntimeConfig,
    json_digest,
    read_json,
    require_digest,
    strict_json,
)


def parse_dispatch(raw: bytes) -> DocketDispatch:
    value = strict_json(raw)
    keys = {"attempt", "marker", "work_schema", "work", "subject", "scope"}
    if not isinstance(value, dict) or set(value) != keys or value["work_schema"] != PLAN_SCHEMA:
        raise RemediationRefusal("dispatch is not the closed remediation transport")
    for key in keys - {"work_schema"}:
        require_digest(value[key], key)
    return DocketDispatch(**value)


@dataclass(frozen=True)
class RemediationExecutionContext:
    plan: RemediationActionPlan
    dispatch: DocketDispatch
    config: RemediationRuntimeConfig
    descriptor: dict[str, Any]
    action: dict[str, Any]
    store: Any

    @property
    def owner_id(self):
        return self.action["owner_id"]


@dataclass(frozen=True)
class RemediationMechanicsResult:
    """A trusted mechanics observation, never incident closure or new authority."""

    outcome: str
    receipt_digest: str
    producer: dict[str, Any]
    facts: dict[str, Any]

    def value(self):
        if self.outcome not in {"success", "failure", "indeterminate"}:
            raise RemediationRefusal("unrecognized mechanics observation")
        require_digest(self.receipt_digest, "mechanics receipt")
        if (
            not isinstance(self.producer, dict)
            or not self.producer
            or not isinstance(self.facts, dict)
        ):
            raise RemediationRefusal("mechanics requires exact producer and bounded facts")
        value = {
            "outcome": self.outcome,
            "receipt_digest": self.receipt_digest,
            "producer": self.producer,
            "facts": self.facts,
        }
        if len(canonical(value)) > 64_000:
            raise RemediationRefusal("mechanics receipt exceeds 64 KiB")
        return value


class RemediationExecutor:
    def __init__(
        self,
        config: RemediationRuntimeConfig,
        *,
        execute_action: Callable[[RemediationExecutionContext], RemediationMechanicsResult],
        inspect_action: Callable[[RemediationExecutionContext], RemediationMechanicsResult],
    ):
        reject_captured_paths(config.executor_journal)
        if config.action_plan is None:
            raise RemediationRefusal("executor requires the exact action plan config")
        self.config = config
        self.plan = RemediationActionPlan.from_file(config.action_plan)
        self.execute_action = execute_action
        self.inspect_action = inspect_action
        self.journal = ExecutorAttemptStore(
            config.executor_journal,
            writer_lock=WriterLock(config.executor_journal.parent, create=True),
        )
        self.receipts = config.executor_journal.parent / "executor-receipts"
        self.receipts.mkdir(mode=0o700, exist_ok=True)
        # Mechanical action-to-dispatch uniqueness supplements attempt/marker
        # idempotence. It does not own job standing, stages or AG spending.
        with self.journal._connect() as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS remediation_dispatch (
                action_id TEXT PRIMARY KEY, work TEXT NOT NULL UNIQUE,
                dispatch_json TEXT NOT NULL, plan_json TEXT NOT NULL)""")

    def _validate_dispatch(self, dispatch):
        if (
            dispatch.work_schema != PLAN_SCHEMA
            or dispatch.work != self.plan.identity
            or dispatch.subject != self.plan.subject
            or dispatch.scope != self.plan.scope
        ):
            raise RemediationRefusal("dispatch substituted exact remediation work")
        for value in (dispatch.attempt, dispatch.marker):
            require_digest(value, "Docket identity")

    def _binding(self, dispatch, *, create):
        payload = canonical(dispatch.canonical_value()).decode()
        plan = canonical(self.plan.data).decode()
        with self.journal._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM remediation_dispatch WHERE action_id=? OR work=?",
                (self.plan.action_id, self.plan.identity),
            ).fetchone()
            if row is not None:
                if (
                    row["action_id"] != self.plan.action_id
                    or row["work"] != self.plan.identity
                    or row["dispatch_json"] != payload
                    or row["plan_json"] != plan
                ):
                    raise RemediationRefusal("action already owns a different exact dispatch")
                return False
            if not create:
                raise RemediationRefusal("inspection has no existing exact dispatch intent")
            connection.execute(
                "INSERT INTO remediation_dispatch VALUES(?,?,?,?)",
                (self.plan.action_id, self.plan.identity, payload, plan),
            )
            return True

    def _context(self, dispatch, *, current):
        row = self.config.validate_plan(self.plan, current=current)
        return RemediationExecutionContext(
            self.plan,
            dispatch,
            self.config,
            self.config.descriptor(self.plan),
            row,
            self.config.store(),
        )

    def _receipt_path(self, dispatch, *, initial):
        suffix = "initial" if initial else "inspection"
        return self.receipts / (dispatch.attempt.removeprefix("sha256:") + "-" + suffix + ".json")

    def _retained_initial(self, dispatch):
        path = self._receipt_path(dispatch, initial=True)
        if not path.exists():
            return None
        value = read_json(path)
        if value["dispatch"] != dispatch.canonical_value() or value["plan"] != self.plan.identity:
            raise RemediationRefusal("retained mechanics receipt crossed exact dispatch")
        return ExecutorOutcome(**value["transport"])

    def _indeterminate(self, dispatch):
        state = self.journal.state(dispatch.attempt)
        if state is not None:
            return self.journal.reconcile(dispatch)
        return ExecutorOutcome(
            dispatch.attempt,
            dispatch.marker,
            json_digest(
                {
                    "schema": "marginalia.remediation-intent-gap/v1",
                    "dispatch": dispatch.canonical_value(),
                    "plan": self.plan.identity,
                }
            ),
            "indeterminate",
        )

    def _retain(self, context, result, *, initial):
        if not isinstance(result, RemediationMechanicsResult):
            raise RemediationRefusal("fixed handler must return the typed mechanics result")
        value = result.value()
        if result.outcome != "indeterminate":
            if result.facts.get("execution_terminal") is not True:
                raise RemediationRefusal("terminal mechanics lacks local execution closure")
            if (
                self.plan.action_kind == "agent"
                and result.facts.get("provider_executions_closed") is not True
            ):
                raise RemediationRefusal(
                    "terminal coding result lacks every provider execution closure"
                )
        if result.producer != context.action["descriptor"]["producer"]:
            raise RemediationRefusal("mechanics observed a different original producer")
        outcome = ExecutorOutcome(
            context.dispatch.attempt, context.dispatch.marker, result.receipt_digest, result.outcome
        )
        evidence = {
            "schema": "marginalia.remediation-executor-receipt/v1",
            "plan": self.plan.identity,
            "dispatch": context.dispatch.canonical_value(),
            "transport": outcome.to_dict(),
            "mechanics": value,
        }
        # Each observation is immutable. Later independent inspection adds
        # another content-addressed receipt rather than rewriting uncertainty.
        path = self.receipts / (json_digest(evidence).removeprefix("sha256:") + ".json")
        GovernedGeneration._write_exact(path, evidence)
        if initial:
            GovernedGeneration._write_exact(
                self._receipt_path(context.dispatch, initial=True), evidence
            )
        if result.outcome != "indeterminate":
            if self.journal.state(context.dispatch.attempt) is None:
                self.journal.reserve(context.dispatch)
            self.journal.finish(context.dispatch, outcome, evidence_ref=str(path))
        registry_result = {
            "outcome": {"success": "succeeded", "failure": "failed", "indeterminate": "uncertain"}[
                result.outcome
            ],
            "producer": result.producer,
            "receipt_digest": result.receipt_digest,
            "facts": result.facts,
        }
        if initial:
            # Physical facts survive lease loss even if stage acceptance is
            # fenced. A trusted independent controller must reconcile them.
            try:
                context.store.record_action_result(
                    self.plan.job_id,
                    context.owner_id,
                    self.plan.owner_generation,
                    self.plan.action_id,
                    registry_result,
                )
            except Exception as exc:
                # Receipt custody survives a fenced or unavailable registry.
                # The refusal is explicit; it never undoes observed mechanics.
                refusal = {
                    "schema": "marginalia.remediation-registry-acceptance-refused/v1",
                    "plan": self.plan.identity,
                    "dispatch": context.dispatch.canonical_value(),
                    "receipt": str(path),
                    "exception_type": type(exc).__name__,
                }
                GovernedGeneration._write_exact(
                    self.receipts / (json_digest(refusal)[7:] + ".json"), refusal
                )
        return outcome

    def execute(self, dispatch: DocketDispatch) -> ExecutorOutcome:
        self._validate_dispatch(dispatch)
        # A terminal replay reads the original exact transport receipt, without
        # requiring renewed effect authority or invoking a handler.
        self.config.validate_plan(self.plan, current=False)
        first = self._binding(dispatch, create=False) if self._has_binding() else None
        if first is False:
            state = self.journal.state(dispatch.attempt)
            if state in {AttemptState.SUCCESS, AttemptState.FAILURE, AttemptState.INDETERMINATE}:
                return self.journal.reconcile(dispatch)
            retained = self._retained_initial(dispatch)
            return retained or self._indeterminate(dispatch)
        context = self._context(dispatch, current=True)
        if not self._binding(dispatch, create=True):
            return self._retained_initial(dispatch) or self._indeterminate(dispatch)
        self.journal.reserve(dispatch)
        self.journal.begin(dispatch)
        # Recheck at the consequence boundary after the durable unique intent.
        context = self._context(dispatch, current=True)
        return self._retain(context, self.execute_action(context), initial=True)

    def _has_binding(self):
        with self.journal._connect() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM remediation_dispatch WHERE action_id=? OR work=?",
                    (self.plan.action_id, self.plan.identity),
                ).fetchone()
                is not None
            )

    def reconcile(self, dispatch: DocketDispatch) -> ExecutorOutcome:
        self._validate_dispatch(dispatch)
        context = self._context(dispatch, current=False)
        self._binding(dispatch, create=False)
        state = self.journal.state(dispatch.attempt)
        if state in {AttemptState.SUCCESS, AttemptState.FAILURE, AttemptState.INDETERMINATE}:
            return self.journal.reconcile(dispatch)
        return self._retain(context, self.inspect_action(context), initial=False)


def _installed_handlers(config):
    # This module name is shipped, fixed and outside candidate write authority.
    # No model, incident or runtime-config string selects import/handler code.
    from gov_webui import remediation_controller_handlers as handlers

    path = Path(handlers.__file__).resolve()
    digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != config.profile()["controller_digest"]:
        raise RemediationRefusal("fixed controller module differs from installed profile")
    if not callable(getattr(handlers, "execute_action", None)) or not callable(
        getattr(handlers, "inspect_action", None)
    ):
        raise RemediationRefusal("fixed controller has no installed closed handler interface")
    return handlers


def _fixed_executor(config):
    handlers = _installed_handlers(config)
    return RemediationExecutor(
        config, execute_action=handlers.execute_action, inspect_action=handlers.inspect_action
    )


def run(arguments: list[str], raw_dispatch: bytes | None = None):
    if len(arguments) != 2 or arguments[0] not in {"plan-id", "execute", "reconcile"}:
        raise RemediationRefusal("usage: remediation-executor plan-id|execute|reconcile CONFIG")
    operation, path = arguments
    config = RemediationRuntimeConfig.from_file(Path(path))
    if config.action_plan is None:
        raise RemediationRefusal("action executor requires its exact plan")
    plan = RemediationActionPlan.from_file(config.action_plan)
    config.validate_plan(plan, current=False)
    config.descriptor(plan)
    if operation == "plan-id":
        _installed_handlers(config)
        return plan.identity
    dispatch = parse_dispatch(
        raw_dispatch if raw_dispatch is not None else sys.stdin.buffer.read(MAX_JSON_BYTES + 1)
    )
    executor = _fixed_executor(config)
    return (
        executor.execute(dispatch) if operation == "execute" else executor.reconcile(dispatch)
    ).to_dict()


def main():
    try:
        result = run(sys.argv[1:])
        sys.stdout.buffer.write(
            (result.encode() if isinstance(result, str) else canonical(result)) + b"\n"
        )
        return 0
    except Exception as exc:
        sys.stderr.write(f"remediation executor refused: {type(exc).__name__}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
