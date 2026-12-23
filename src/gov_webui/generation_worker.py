# SPDX-License-Identifier: Apache-2.0
"""Durable worker that composes ag-ng, Docket, and Marginalia's executor."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import signal
import secrets
import sqlite3
import subprocess
import time
import uuid
from contextlib import nullcontext, closing
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from gov_webui.ag_provider_gateway import AgProviderGateway
from gov_webui.worker_liveness import WorkerHeartbeat, WorkerOwnership
from gov_webui.writer_lock import WriterLock, writer_transaction, writer_scope, store_writer_lock
from gov_webui.durable_io import write_json_atomic
from gov_webui.native_writer import (
    NativeTransition,
    NativeHandoffError,
    clear_closed_intents,
    pending_native_intents,
)
from gov_webui.backup_store import CommandLogLockTimeout, command_log_capture_lock
from gov_webui.generation_boundaries import (
    OBSERVATION_BASIS_TYPE,
    OBSERVATION_RESOLVER_ID,
    STANDING_RESOLVER_ID,
    ag_digest,
    canonical,
    generation_scope,
    generation_subject,
)
from gov_webui.generation_executor import (
    EXECUTOR_PLAN_SCHEMA,
    EXECUTOR_WORK_SCHEMA,
    DocketDispatch,
    ExecutorAttemptStore,
    ExecutorPlan,
    GenerationExecutor,
)
from gov_webui.evidence_store import EncryptedEvidenceStore
from gov_webui.generation_store import (
    Dispatch,
    DispatchStatus,
    GenerationStore,
    LogicalRequest,
    LogicalStatus,
)
from gov_webui.state_layout import contexts_root as application_contexts_root
from gov_webui.state_layout import shared_root as application_shared_root


def _stop_command_group(process: subprocess.Popen) -> str | None:
    """Contain this command's session before reaping its leader.

    A timed-out ag-loopctl may leave Docket/executor children holding resources.
    Never signal the inherited worker group. Keep the leader unreaped through
    the final signal, so its numeric identity cannot be reused for another group.
    Descendants that deliberately create a separate session are outside this
    process-group boundary; the service supervisor retains its cgroup boundary.
    """
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    # Even if the leader exits and closes its output pipes immediately, a child
    # may ignore TERM. Do not infer group quiescence from leader exit or EOF.
    time.sleep(1.0)
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        process.communicate(timeout=1.0)
        return None
    except subprocess.TimeoutExpired:
        # A process outside the owned group may still hold an output pipe.
        # Close our readers and reap the leader without waiting on that process;
        # this is a containment limit, never proof that all execution stopped.
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()
        try:
            process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            return "output EOF and command leader exit were not observed within cleanup bounds"
        return "output EOF was not observed within cleanup bounds; process-group boundary applies"


class GenerationWorkerError(RuntimeError):
    """A durable worker transition could not be completed or classified."""


_RING_ED25519_PKCS8_PREFIX = bytes.fromhex("3051020101300506032b657004220420")
_RING_ED25519_PUBLIC_PREFIX = bytes.fromhex("812100")


def ring_ed25519_public_key(document: bytes) -> bytes:
    """Validate ring's fixed Ed25519 PKCS#8 v2 envelope and return its public key."""
    private_start = len(_RING_ED25519_PKCS8_PREFIX)
    private_end = private_start + 32
    public_start = private_end + len(_RING_ED25519_PUBLIC_PREFIX)
    if (
        len(document) != public_start + 32
        or not document.startswith(_RING_ED25519_PKCS8_PREFIX)
        or document[private_end:public_start] != _RING_ED25519_PUBLIC_PREFIX
    ):
        raise GenerationWorkerError("AG issuer key is not ring Ed25519 PKCS#8 v2")
    derived = (
        Ed25519PrivateKey.from_private_bytes(document[private_start:private_end])
        .public_key()
        .public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    )
    encoded = document[public_start:]
    if not secrets.compare_digest(derived, encoded):
        raise GenerationWorkerError("AG issuer key public component does not match its seed")
    return encoded


@dataclass(frozen=True)
class WorkerConfig:
    contexts_root: Path
    ag_loopctl: Path
    docket: Path
    observation_resolver: Path
    standing_resolver: Path
    docket_standing_resolver: Path
    executor: Path
    issuer_key: Path
    evidence_keyring: Path
    providerctl: Path = Path("/usr/local/bin/ag-providerctl")
    providerctl_config: Path = Path("/etc/marginalia/providerctl.toml")
    model_config: Path = Path("/etc/marginalia/providers.json")
    data_root: Path | None = None
    retention_days: int = 30
    poll_seconds: float = 2.0
    max_concurrent_sessions: int = 4
    reconcile_base_seconds: float = 5.0
    reconcile_max_seconds: float = 300.0
    command_timeout_seconds: float = 300.0
    command_log_retention: int = 100
    readiness_interval_seconds: float = 30.0
    readiness_path: Path = Path("/data/.marginalia/shared/provider-readiness.json")

    @classmethod
    def from_environment(cls) -> WorkerConfig:
        def absolute(name: str, default: str) -> Path:
            result = Path(os.environ.get(name, default))
            if not result.is_absolute():
                raise GenerationWorkerError(f"{name} must be absolute")
            return result

        retention = int(os.environ.get("MARGINALIA_EVIDENCE_RETENTION_DAYS", "30"))
        poll = float(os.environ.get("MARGINALIA_GENERATION_POLL_SECONDS", "2"))
        if not 1 <= retention <= 3650 or not 0.1 <= poll <= 300:
            raise GenerationWorkerError("invalid retention or worker poll interval")
        concurrent_sessions = int(
            os.environ.get("MARGINALIA_GENERATION_MAX_CONCURRENT_SESSIONS", "4")
        )
        if not 1 <= concurrent_sessions <= 4:
            raise GenerationWorkerError("generation concurrency must be between 1 and 4")
        reconcile_base = float(os.environ.get("MARGINALIA_GENERATION_RECONCILE_BASE_SECONDS", "5"))
        reconcile_max = float(os.environ.get("MARGINALIA_GENERATION_RECONCILE_MAX_SECONDS", "300"))
        command_timeout = float(
            os.environ.get("MARGINALIA_GENERATION_COMMAND_TIMEOUT_SECONDS", "300")
        )
        command_log_retention = int(
            os.environ.get("MARGINALIA_GENERATION_COMMAND_LOG_RETENTION", "100")
        )
        readiness_interval = float(
            os.environ.get("MARGINALIA_PROVIDER_READINESS_INTERVAL_SECONDS", "30")
        )
        if (
            not 0.1 <= reconcile_base <= 3600
            or not reconcile_base <= reconcile_max <= 86400
            or not 1 <= command_timeout <= 3600
            or not 1 <= command_log_retention <= 100000
            or not 1 <= readiness_interval <= 3600
        ):
            raise GenerationWorkerError(
                "invalid reconcile backoff, command bound, or readiness interval"
            )
        data_root = Path(os.environ.get("MARGINALIA_DATA_ROOT", "/data"))
        return cls(
            data_root=data_root,
            contexts_root=absolute(
                "MARGINALIA_CONTEXTS_DIR",
                str(application_contexts_root(data_root)),
            ),
            ag_loopctl=absolute("MARGINALIA_AG_LOOPCTL", "/usr/local/bin/ag-loopctl"),
            docket=absolute("MARGINALIA_DOCKET", "/usr/local/bin/docket"),
            observation_resolver=absolute(
                "MARGINALIA_OBSERVATION_RESOLVER", "/usr/local/bin/marginalia-observation-resolver"
            ),
            standing_resolver=absolute(
                "MARGINALIA_STANDING_RESOLVER", "/usr/local/bin/marginalia-standing-resolver"
            ),
            docket_standing_resolver=absolute(
                "MARGINALIA_DOCKET_STANDING_RESOLVER",
                "/usr/local/bin/marginalia-docket-standing-resolver",
            ),
            executor=absolute(
                "MARGINALIA_GENERATION_EXECUTOR",
                "/usr/local/bin/marginalia-generation-executor",
            ),
            providerctl=absolute("MARGINALIA_AG_PROVIDERCTL", "/usr/local/bin/ag-providerctl"),
            providerctl_config=absolute(
                "MARGINALIA_AG_PROVIDERCTL_CONFIG", "/etc/marginalia/providerctl.toml"
            ),
            model_config=absolute("MARGINALIA_MODEL_CONFIG", "/etc/marginalia/providers.json"),
            issuer_key=absolute(
                "MARGINALIA_AG_ISSUER_KEY_FILE", "/run/secrets/marginalia-ag-issuer.pk8"
            ),
            evidence_keyring=absolute(
                "MARGINALIA_EVIDENCE_KEY_FILE", "/run/secrets/marginalia-evidence-keys.json"
            ),
            retention_days=retention,
            poll_seconds=poll,
            max_concurrent_sessions=concurrent_sessions,
            reconcile_base_seconds=reconcile_base,
            reconcile_max_seconds=reconcile_max,
            command_timeout_seconds=command_timeout,
            command_log_retention=command_log_retention,
            readiness_interval_seconds=readiness_interval,
            readiness_path=absolute(
                "MARGINALIA_PROVIDER_READINESS_FILE",
                str(application_shared_root(data_root) / "provider-readiness.json"),
            ),
        )


def _writer_lock(config: WorkerConfig) -> WriterLock:
    parent = config.contexts_root.parent
    root = config.data_root or (parent.parent if parent.name == ".marginalia" else parent)
    return WriterLock(root, create=True)


class GovernedGeneration:
    """One logical request's persisted ag-ng/Docket transition driver."""

    writer_path_attributes = ("root", "context_root")

    native_writer_protocol = True

    def __init__(
        self,
        config: WorkerConfig,
        store: GenerationStore,
        request: LogicalRequest,
        dispatch: Dispatch,
    ) -> None:
        self.config = config
        self.writer_lock = store.writer_lock or _writer_lock(config)
        self.store = store
        self.request = request
        self.context_root = store.path.parent.parent
        self.dispatch = dispatch
        self.root = (
            store.path.parent / "governed-generations" / request.id / "dispatches" / dispatch.id
        )
        self.config_dir = self.root / "config"
        self.state_dir = self.root / "state"
        self.logs_dir = self.root / "commands"
        self.database = self.state_dir / "campaign.sqlite"
        self.runtime_profile = self.config_dir / "runtime-profile.json"
        self.executor_plan_path = self.config_dir / "executor-plan.json"
        self.dispatch_started = self.state_dir / "dispatch-command-started"
        self._sequence = self._last_command_sequence()

    @writer_transaction
    def prepare(self) -> None:
        for directory in (self.root, self.config_dir, self.state_dir, self.logs_dir):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(directory, 0o700)
        docket_state = self.context_root / "marginalia" / "docket-state"
        docket_state.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(docket_state, 0o700)
        self._require_deployment_files()
        subject = generation_subject(self.request)
        scope = generation_scope(self.request)
        plan = ExecutorPlan(
            attempt_store=self.context_root / "marginalia" / "executor-attempts.sqlite",
            generation_store=self.store.path,
            evidence_root=self.context_root / "marginalia" / "generation-evidence",
            evidence_keyring=self.config.evidence_keyring,
            evidence_retention_days=self.config.retention_days,
            marginalia_dispatch_id=self.dispatch.id,
            request_digest=self.dispatch.request_digest,
            subject=subject,
            scope=scope,
            providerctl=self.config.providerctl,
            providerctl_config=self.config.providerctl_config,
            model_config=self.config.model_config,
            schema=EXECUTOR_PLAN_SCHEMA,
        )
        self._write_exact(self.executor_plan_path, plan.canonical_value())
        basis = {
            "schema": "ag.governed-loop.typed-observation-basis/v1",
            "basis_type": OBSERVATION_BASIS_TYPE,
            "basis_identity": self.request.request_digest,
        }
        catalog_path = self.config_dir / "catalog.json"
        self._write_exact(
            catalog_path,
            {
                "schema": "ag.governed-loop.exact-work-catalog/v2",
                "entries": {
                    EXECUTOR_WORK_SCHEMA: {
                        "work_schema": EXECUTOR_WORK_SCHEMA,
                        "subject": subject,
                        "scope": scope,
                        "observation_basis": {"kind": "typed_basis", "requirement": basis},
                    }
                },
            },
        )
        trust_path = self.config_dir / "docket-trust.json"
        self._write_exact(trust_path, self._trust_config())
        enrollment_path = self.config_dir / "runtime-profile-enrollment.json"
        self._write_exact(
            enrollment_path,
            {
                "schema": "ag.governed-loop.runtime-profile-enrollment/v1",
                "profile_label": f"marginalia-generation-{self.request.id}",
                "observation_resolver": str(self.config.observation_resolver),
                "observation_resolver_id": OBSERVATION_RESOLVER_ID,
                "standing_resolver": str(self.config.standing_resolver),
                "standing_resolver_id": STANDING_RESOLVER_ID,
                "max_standing_ttl_ms": 30_000,
                "exact_work_catalog": str(catalog_path),
                "controlling_review": None,
                "docket": {
                    "schema": "ag.governed-loop.docket-root-enrollment/v1",
                    "docket_program": str(self.config.docket),
                    "state_directory": str(docket_state),
                    "trust_config": str(trust_path),
                    "standing_resolver": str(self.config.docket_standing_resolver),
                    "executor_adapter": str(self.config.executor),
                    "issuer_principal": "marginalia-generation-worker",
                    "issuer_key_id": "marginalia-ag-issuer-v1",
                    "issuer_key": str(self.config.issuer_key),
                },
                "human_verifier": None,
            },
        )
        campaign = ag_digest("marginalia.generation-campaign/v1", self.request.id)
        genesis_path = self.config_dir / "genesis.json"
        self._write_exact(
            genesis_path,
            {
                "campaign": campaign,
                "occurrence": str(uuid.uuid5(uuid.NAMESPACE_URL, self.request.request_digest)),
                "program": ag_digest("marginalia.generation-program/v1", "one-provider-response"),
                "expected_ag_work": plan.identity,
                "residuals": [],
                "budget": {
                    "retry_limit": len(self.request.fallback_policy),
                    "retries_used": 0,
                    "probe_limit": 3,
                    "probes_used": 0,
                    "escalation_limit": 1,
                    "escalations_used": 0,
                },
            },
        )
        proposal_path = self.config_dir / "proposal.json"
        self._write_exact(
            proposal_path,
            {
                "observation": self.request.request_digest,
                "proposal": {
                    "schema": "ag.governed-loop.exact-work-proposal/v1",
                    "campaign": campaign,
                    "subject": subject,
                    "scope": scope,
                    "work_schema": EXECUTOR_WORK_SCHEMA,
                    "work": plan.identity,
                    "repair": None,
                },
                "class": "initial",
            },
        )
        if not self.runtime_profile.exists():
            self._run(
                "seal-runtime-profile",
                "--enrollment",
                str(enrollment_path),
                "--output",
                str(self.runtime_profile),
            )
        else:
            self._run("verify-runtime-profile", "--runtime-profile", str(self.runtime_profile))
        if not self.database.exists():
            self._run(
                "init",
                "--database",
                str(self.database),
                "--genesis",
                str(genesis_path),
                "--runtime-profile",
                str(self.runtime_profile),
            )

    def drive(self) -> str:
        """Advance existing durable state; never infer repeat safety from restart."""
        while True:
            inspection = self._run("inspect", "--database", str(self.database))
            counter = self._program_counter(inspection)
            if counter == "observation_required":
                self._run(
                    "record-proposal",
                    "--database",
                    str(self.database),
                    "--input",
                    str(self.config_dir / "proposal.json"),
                    "--observation-resolver",
                    str(self.config.observation_resolver),
                    "--expected-observation-resolver-id",
                    OBSERVATION_RESOLVER_ID,
                )
            elif counter == "proposal_recorded":
                self._run("require-standing", "--database", str(self.database))
            elif counter in {"standing_required", "admissible_pending_authorization"}:
                operation = "decide" if counter == "standing_required" else "authorize"
                self._run(operation, "--database", str(self.database), *self._gate_arguments())
            elif counter == "authorization_consumed":
                operation = "recover" if self.dispatch_started.exists() else "dispatch"
                if operation == "dispatch":
                    self._mark_dispatch_started()
                self._run(operation, "--database", str(self.database), *self._docket_arguments())
            elif counter == "dispatched":
                self._run("poll", "--database", str(self.database), *self._docket_arguments())
            elif counter == "reconciliation_required":
                self._run("recover", "--database", str(self.database), *self._docket_arguments())
                return counter
            elif counter in {"settled_observation_required", "halted", "completed"}:
                self._clear_native_intents()
                return counter
            else:
                raise GenerationWorkerError(f"unsupported ag-ng program counter: {counter}")

    def _gate_arguments(self) -> tuple[str, ...]:
        return (
            "--catalog",
            str(self.config_dir / "catalog.json"),
            "--observation-resolver",
            str(self.config.observation_resolver),
            "--expected-observation-resolver-id",
            OBSERVATION_RESOLVER_ID,
            "--standing-resolver",
            str(self.config.standing_resolver),
            "--expected-standing-resolver-id",
            STANDING_RESOLVER_ID,
            "--max-standing-ttl-ms",
            "30000",
        )

    def _docket_arguments(self) -> tuple[str, ...]:
        return (
            "--docket",
            str(self.config.docket),
            "--docket-state",
            str(self.context_root / "marginalia" / "docket-state"),
            "--docket-trust",
            str(self.config_dir / "docket-trust.json"),
            "--docket-standing-resolver",
            str(self.config.docket_standing_resolver),
            "--executor",
            str(self.config.executor),
            "--executor-config",
            str(self.executor_plan_path),
            "--issuer-principal",
            "marginalia-generation-worker",
            "--issuer-key-id",
            "marginalia-ag-issuer-v1",
            "--issuer-key",
            str(self.config.issuer_key),
        )

    def _run(self, *arguments: str) -> dict[str, Any]:
        self._sequence += 1
        command = [str(self.config.ag_loopctl), *arguments]
        transition = None
        if not self.native_writer_protocol:
            # The remediation subclass reuses transport only. Its separately
            # blocked writer/authority contract belongs to Task 5D.
            completed = self._capture_native_process(command)
        elif arguments[0] in {"dispatch", "poll", "recover"}:
            store_writer_lock(self)
            plan = ExecutorPlan.from_file(self.executor_plan_path)
            with NativeTransition(
                self.writer_lock,
                project_id=self.request.project_id,
                request_id=self.request.id,
                dispatch_id=self.dispatch.id,
                request_digest=plan.request_digest,
                plan_id=plan.identity,
                operation=arguments[0],
                timeout_seconds=self.config.command_timeout_seconds,
            ) as transition:
                completed = self._capture_native_process(
                    command, environment=transition.environment(), transition=transition
                )
                transition.command_finished(returncode=completed.returncode)
        else:
            with writer_scope(self):
                completed = self._capture_native_process(command)
        prefix = self.logs_dir / f"{self._sequence:04d}-{arguments[0]}"
        transcript_ref = prefix.with_suffix(".stderr")
        with self._local_publication():
            try:
                # Capture and retention share only this bounded local namespace.
                # Provider/AG subprocess work above never runs under the log lock.
                with command_log_capture_lock(self.logs_dir, exclusive=True):
                    if completed.returncode == 0 and self._matches_previous_triple(
                        arguments[0], completed.stdout, completed.stderr
                    ):
                        # Identical observations need only one retained transcript.
                        pass
                    else:
                        self._write_bytes(prefix.with_suffix(".stdout"), completed.stdout)
                        self._write_bytes(prefix.with_suffix(".stderr"), completed.stderr)
                        self._write_exact(
                            prefix.with_suffix(".command.json"),
                            {"argv": command, "returncode": completed.returncode},
                        )
                        self._prune_command_logs()
            except CommandLogLockTimeout:
                # A slow observer must not undo completed governance work or lose
                # its unique observation. Keep exact bytes in existing checkpoint
                # custody, deduplicated by content, and consume the actual result.
                observation = {
                    "schema": "marginalia.command-observation/v1",
                    "argv": command,
                    "returncode": completed.returncode,
                    "stdout_base64": base64.b64encode(completed.stdout).decode("ascii"),
                    "stderr_base64": base64.b64encode(completed.stderr).decode("ascii"),
                    "disposition": "command_log_capture_contended",
                }
                directory = self.state_dir / "command-observations"
                directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                identity = hashlib.sha256(canonical(observation)).hexdigest()
                transcript_ref = directory / (identity + ".json")
                self._write_exact(transcript_ref, observation)
        if transition is not None and not transition.safe:
            raise NativeHandoffError("native command did not complete its handoffs")
        if completed.returncode != 0:
            raise GenerationWorkerError(f"ag-loopctl {arguments[0]} refused; see {transcript_ref}")
        try:
            return json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise GenerationWorkerError(f"ag-loopctl {arguments[0]} returned invalid JSON") from exc

    def _capture_native_process(self, command, *, environment=None, transition=None):
        environment = dict(os.environ if environment is None else environment)
        if self.native_writer_protocol:
            environment["MARGINALIA_DATA_ROOT"] = str(self.writer_lock.path.parent.parent)
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env=environment,
        )
        if transition is not None:
            transition.set_process(process.pid)
        try:
            stdout, stderr = process.communicate(timeout=self.config.command_timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            try:
                cleanup_note = _stop_command_group(process)
            except Exception as cleanup_exc:
                cleanup_note = f"command cleanup did not complete ({type(cleanup_exc).__name__})"
            suffix = f"; {cleanup_note}" if cleanup_note else ""
            raise GenerationWorkerError(
                f"ag-loopctl {command[1]} exceeded its "
                f"{self.config.command_timeout_seconds:g}-second command bound{suffix}"
            ) from exc
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)

    def _clear_native_intents(self):
        # Exact fresh reads run under shared ownership, after all native processes
        # finish; old released/crashed intents are never cleared on exit alone.
        if not self.executor_plan_path.exists():
            return
        plan = ExecutorPlan.from_file(self.executor_plan_path)
        root = self.writer_lock.path.parent.parent
        interrupted = any(
            item.get("request_id") == self.request.id
            and item.get("dispatch_id") == self.dispatch.id
            and item.get("phase") != "local_finished"
            for item in pending_native_intents(root)
        )
        if interrupted:
            # Terminal state after a crash still requires the existing exact
            # recovery operation before the separate fresh closure inspection.
            self._run("recover", "--database", str(self.database), *self._docket_arguments())
        clear_closed_intents(
            self.writer_lock,
            project_id=self.request.project_id,
            request_id=self.request.id,
            dispatch_id=self.dispatch.id,
            plan_id=plan.identity,
            recovered=interrupted,
            prove_closed=lambda: self._native_closure(plan),
        )

    def _native_closure(self, plan):
        inspection = self._run("inspect", "--database", str(self.database))
        if self._program_counter(inspection) != "settled_observation_required":
            return False
        try:
            settled = inspection["current"]["state"]["settled_observation_required"]
            custody = settled["dispatch"]["custody"]
            settlement = settled["settlement"]
            observed = subprocess.run(
                [
                    str(self.config.docket),
                    "governed-loop",
                    "inspect",
                    "--state",
                    str(self.context_root / "marginalia" / "docket-state"),
                    "--issuance",
                    custody["issuance"],
                ],
                capture_output=True,
                timeout=self.config.command_timeout_seconds,
                check=True,
            )
            record = json.loads(observed.stdout)["record"]
            if not (
                record["status"] == "settled"
                and record["custody"] == custody
                and record["settlement"] == settlement
                and record["executor_plan"] == plan.identity
                and record["issuance"]["subject"] == plan.subject
                and record["issuance"]["scope"] == plan.scope
            ):
                return False
            with closing(
                sqlite3.connect(plan.attempt_store.resolve().as_uri() + "?mode=ro", uri=True)
            ) as connection:
                row = connection.execute(
                    "SELECT marker,state,outcome_json FROM executor_attempt WHERE attempt=?",
                    (custody["attempt"],),
                ).fetchone()
            outcome = json.loads(row[2]) if row else {}
            return bool(
                row
                and row[0] == custody["executor_marker"]
                and isinstance(outcome, dict)
                and row[1] in {"success", "failure"}
                and row[1] == outcome.get("outcome") == settlement["outcome"]
                and outcome.get("attempt") == custody["attempt"] == settlement["attempt"]
                and outcome.get("marker")
                == custody["executor_marker"]
                == settlement["executor_marker"]
                and custody["issuance"] == settlement["issuance"]
                and outcome.get("receipt") == settlement["receipt"]
            )
        except (
            KeyError,
            TypeError,
            ValueError,
            OSError,
            sqlite3.Error,
            subprocess.SubprocessError,
        ):
            return False

    def _command_log_triples(self) -> dict[int, list[Path]]:
        """All retained command-log triples keyed by sequence, in one scan.

        A reconcile hot-loop can leave hundreds of thousands of files behind,
        so every consumer must share this single pass: re-globbing per
        sequence is quadratic in the backlog size and never finishes.
        """
        triples: dict[int, list[Path]] = {}
        for path in self.logs_dir.glob("*-*"):
            prefix = path.name.partition("-")[0]
            if prefix.isdecimal():
                triples.setdefault(int(prefix), []).append(path)
        return triples

    def _matches_previous_triple(self, operation: str, stdout: bytes, stderr: bytes) -> bool:
        """Whether the newest retained triple already holds this exact result."""
        triples = self._command_log_triples()
        retained = [sequence for sequence in triples if sequence < self._sequence]
        if not retained:
            return False
        command_jsons = [
            path for path in triples[max(retained)] if path.name.endswith(".command.json")
        ]
        if len(command_jsons) != 1:
            return False
        stem = command_jsons[0].name[: -len(".command.json")]
        if stem.partition("-")[2] != operation:
            return False
        return (self.logs_dir / f"{stem}.stdout").read_bytes() == stdout and (
            self.logs_dir / f"{stem}.stderr"
        ).read_bytes() == stderr

    def _prune_command_logs(self) -> None:
        """Retain at most the newest configured triples for this dispatch."""
        triples = self._command_log_triples()
        excess = len(triples) - self.config.command_log_retention
        if excess <= 0:
            return
        for sequence in sorted(triples)[:excess]:
            for path in triples[sequence]:
                path.unlink()

    def _last_command_sequence(self) -> int:
        sequences = []
        for path in self.logs_dir.glob("*-*.command.json"):
            prefix, separator, _ = path.name.partition("-")
            if separator and prefix.isdecimal():
                sequences.append(int(prefix))
        return max(sequences, default=0)

    @staticmethod
    def _program_counter(inspection: dict[str, Any]) -> str:
        state = inspection.get("current", {}).get("state")
        if not isinstance(state, dict) or len(state) != 1:
            raise GenerationWorkerError("ag-loopctl inspection has no exact program counter")
        return next(iter(state))

    def _trust_config(self) -> dict[str, Any]:
        try:
            public = ring_ed25519_public_key(self.config.issuer_key.read_bytes())
        except Exception as exc:
            raise GenerationWorkerError(f"cannot load AG issuer key: {exc}") from exc
        return {
            "issuers": [
                {
                    "issuer_principal": "marginalia-generation-worker",
                    "key_id": "marginalia-ag-issuer-v1",
                    "public_key": base64.urlsafe_b64encode(public).rstrip(b"=").decode("ascii"),
                }
            ]
        }

    def _require_deployment_files(self) -> None:
        for path in (
            self.config.ag_loopctl,
            self.config.docket,
            self.config.observation_resolver,
            self.config.standing_resolver,
            self.config.docket_standing_resolver,
            self.config.executor,
            self.config.providerctl,
            self.config.providerctl_config,
            self.config.model_config,
            self.config.issuer_key,
            self.config.evidence_keyring,
        ):
            if not path.is_file():
                raise GenerationWorkerError(f"required deployment file is missing: {path}")

    def _local_publication(self):
        # Remediation inherits transport only; its captured-root protocol stays
        # explicitly blocked for Task 5D, as it was before generation injection.
        return writer_scope(self) if self.native_writer_protocol else nullcontext()

    def _mark_dispatch_started(self) -> None:
        with self._local_publication():
            if self.dispatch_started.exists():
                return
            self._write_bytes(self.dispatch_started, b"dispatch command entered\n")

    @staticmethod
    def _write_exact(path: Path, value: Any) -> None:
        GovernedGeneration._write_bytes(path, canonical(value) + b"\n")

    @staticmethod
    def _write_bytes(path: Path, content: bytes) -> None:
        if path.exists():
            if path.read_bytes() != content:
                raise GenerationWorkerError(f"immutable checkpoint differs: {path}")
            return
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
        try:
            os.write(descriptor, content)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def _reconcile_deferred(request: LogicalRequest) -> bool:
    """Whether an unknown request must wait out its persisted reconcile backoff."""
    if request.next_reconcile_at is None:
        return False
    try:
        deferred_until = datetime.fromisoformat(request.next_reconcile_at)
    except ValueError:
        return False
    return deferred_until > datetime.now(timezone.utc)


def _update_reconcile_backoff(
    config: WorkerConfig, store: GenerationStore, request_id: str
) -> None:
    """Back an unresolved unknown off exponentially; clear bookkeeping on exit."""
    refreshed = store.get_request(request_id)
    if refreshed is None:
        return
    if refreshed.status is LogicalStatus.UNKNOWN:
        if store.execution_closure(request_id) is not None:
            return
        # The exponent is clamped so a long-lived request cannot overflow the
        # float multiplication; 2**20 already exceeds any permitted cap.
        delay = min(
            config.reconcile_base_seconds * 2.0 ** min(refreshed.reconcile_attempts, 20),
            config.reconcile_max_seconds,
        )
        next_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
        store.schedule_reconciliation(
            request_id,
            next_reconcile_at=next_at.isoformat(),
            reconcile_attempts=refreshed.reconcile_attempts + 1,
        )
    elif refreshed.next_reconcile_at is not None or refreshed.reconcile_attempts:
        store.clear_reconciliation_backoff(request_id)


def process_one(config: WorkerConfig, store: GenerationStore, request: LogicalRequest) -> str:
    if store.execution_closure(request.id) is not None:
        return _seal_closed_attempt(config, store, request)
    dispatches = store.list_dispatches(request.id)
    if not dispatches:
        dispatch = store.reserve_dispatch(request.id)
    else:
        dispatch = dispatches[-1]
        if any(item.status is not DispatchStatus.FAILED for item in dispatches[:-1]):
            raise GenerationWorkerError("fallback history contains a non-failed prior dispatch")
    governed = GovernedGeneration(config, store, request, dispatch)
    governed.prepare()
    try:
        state = governed.drive()
        if state == "reconciliation_required":
            durable = store.get_dispatch(dispatch.id)
            if durable is not None and durable.status in {
                DispatchStatus.RESERVED,
                DispatchStatus.EXECUTING,
            }:
                store.mark_unknown(
                    dispatch.id,
                    "provider execution remains indeterminate after reconciliation",
                )
        return state
    except Exception as exc:
        durable = store.get_dispatch(dispatch.id)
        if durable is not None and durable.status in {
            DispatchStatus.RESERVED,
            DispatchStatus.EXECUTING,
        }:
            store.mark_unknown(dispatch.id, str(exc))
        raise


def _closed_attempts(store: GenerationStore, request: LogicalRequest) -> list[DocketDispatch]:
    closure = store.execution_closure(request.id)
    if closure is None:
        return []
    return ExecutorAttemptStore.unsealed_provider_dispatches(
        store.path.parent / "executor-attempts.sqlite", closure["provider_dispatch"]
    )


def _seal_closed_attempt(
    config: WorkerConfig, store: GenerationStore, request: LogicalRequest
) -> str:
    attempts = _closed_attempts(store, request)
    if not attempts:
        return "local_execution_already_closed"
    dispatches = store.list_dispatches(request.id)
    if not dispatches:
        raise GenerationWorkerError("closed request has no exact dispatch")
    dispatch = dispatches[-1]
    plan_path = (
        store.path.parent
        / "governed-generations"
        / request.id
        / "dispatches"
        / dispatch.id
        / "config"
        / "executor-plan.json"
    )
    plan = ExecutorPlan.from_file(plan_path)
    if (
        plan.attempt_store.resolve() != (store.path.parent / "executor-attempts.sqlite").resolve()
        or plan.generation_store.resolve() != store.path.resolve()
        or plan.evidence_root.resolve() != (store.path.parent / "generation-evidence").resolve()
        or plan.evidence_keyring.resolve() != config.evidence_keyring.resolve()
        or plan.marginalia_dispatch_id != dispatch.id
        or dispatch.logical_request_id != request.id
        or plan.request_digest != dispatch.request_digest
        or plan.subject != generation_subject(request)
        or plan.scope != generation_scope(request)
    ):
        raise GenerationWorkerError("closed execution plan differs from exact request custody")

    def no_mechanics(*_args, **_kwargs):
        raise GenerationWorkerError("closed execution bookkeeping cannot invoke mechanics")

    executor = GenerationExecutor(
        plan, provider=no_mechanics, evidence_writer=no_mechanics, writer_lock=_writer_lock(config)
    )
    executor.seal_closed_execution(attempts[0])
    return "local_execution_sealed"


def _request_eligible(store: GenerationStore, request: LogicalRequest) -> bool:
    if request.status not in {
        LogicalStatus.QUEUED,
        LogicalStatus.DISPATCHING,
        LogicalStatus.UNKNOWN,
        LogicalStatus.FAILED,
    }:
        return False
    if request.status is LogicalStatus.QUEUED and not store.dispatch_enabled(request.project_id):
        return False
    if request.status is LogicalStatus.UNKNOWN:
        # Closed delivery can owe only local attempt bookkeeping after a crash
        # between project proof and journal seal. Never re-enter governor work.
        if store.execution_closure(request.id) is not None:
            return bool(_closed_attempts(store, request))
        if _reconcile_deferred(request):
            return False
    if request.status is LogicalStatus.FAILED and (
        len(store.list_dispatches(request.id)) >= 1 + len(request.fallback_policy)
        or not store.dispatch_enabled(request.project_id)
    ):
        return False
    return True


def _eligible_requests(store: GenerationStore) -> list[LogicalRequest]:
    return [
        request
        for request in store.list_requests(
            (
                LogicalStatus.QUEUED,
                LogicalStatus.DISPATCHING,
                LogicalStatus.UNKNOWN,
                LogicalStatus.FAILED,
            )
        )
        if _request_eligible(store, request)
    ]


def _session_owner_path(store: GenerationStore, request: LogicalRequest) -> Path:
    identity = hashlib.sha256(canonical([request.project_id, request.session_id])).hexdigest()
    return store.path.parent / "generation-worker-locks" / f"{identity}.lock"


def _drive_request(
    config: WorkerConfig, store: GenerationStore, request: LogicalRequest
) -> dict[str, str]:
    # This is a dedicated worker ownership lock, never the project's canon lock.
    # Keep it through command cleanup and durable backoff; a second process must
    # not rewrite the same occurrence config/logs while this process drives it.
    path = _session_owner_path(store, request)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as owner:
        try:
            fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"request_id": request.id, "state": "owned_elsewhere"}
        try:
            # Admission may have preceded another owner's completion. Recheck
            # durable status before reserving fallback or preparing any command.
            refreshed = store.get_request(request.id)
            if refreshed is None or not _request_eligible(store, refreshed):
                return {"request_id": request.id, "state": "not_ready"}
            return _drive_owned_request(config, store, refreshed)
        finally:
            fcntl.flock(owner.fileno(), fcntl.LOCK_UN)


def _drive_owned_request(
    config: WorkerConfig, store: GenerationStore, request: LogicalRequest
) -> dict[str, str]:
    if request.status is LogicalStatus.FAILED:
        try:
            store.reserve_fallback(request.id)
            refreshed = store.get_request(request.id)
            assert refreshed is not None
            request = refreshed
        except Exception as exc:
            return {"request_id": request.id, "state": "fallback_error", "error": str(exc)}
    try:
        state = process_one(config, store, request)
        result = {"request_id": request.id, "state": state}
    except Exception as exc:
        result = {"request_id": request.id, "state": "error", "error": str(exc)}
    # Inspect the resulting durable status, including the first transition to
    # UNKNOWN. The caller's pre-drive snapshot cannot decide whether to defer.
    _update_reconcile_backoff(config, store, request.id)
    return result


def _purge_evidence(config: WorkerConfig, path: Path) -> list[dict[str, str]]:
    try:
        evidence = EncryptedEvidenceStore(
            path.parent / "generation-evidence",
            config.evidence_keyring,
            retention_days=config.retention_days,
            writer_lock=_writer_lock(config),
        )
        return [
            {"evidence_id": item, "state": "evidence_purged"} for item in evidence.purge_expired()
        ]
    except Exception as exc:
        return [{"state": "evidence_purge_error", "error": str(exc)}]


def run_once(config: WorkerConfig) -> list[dict[str, str]]:
    """Synchronously drain one snapshot, for one-shot callers and qualification."""
    results = []
    for path in sorted(config.contexts_root.glob("*/marginalia/generation.sqlite")):
        store = GenerationStore(path, writer_lock=_writer_lock(config))
        for request in _eligible_requests(store):
            results.append(_drive_request(config, store, request))
        results.extend(_purge_evidence(config, path))
    return results


class GenerationScheduler:
    """Own at most four independent sessions while continuing to discover work.

    Only the polling thread admits/releases ownership. A key stays occupied
    until its future completes durable transition and reconciliation bookkeeping.
    There is no unbounded executor queue and no concurrent drive of one session.
    Restart reconstructs work from durable custody, never from these futures.
    """

    def __init__(self, config: WorkerConfig):
        if not 1 <= config.max_concurrent_sessions <= 4:
            raise GenerationWorkerError("generation concurrency must be between 1 and 4")
        self.config = config
        self._pool = ThreadPoolExecutor(
            max_workers=config.max_concurrent_sessions, thread_name_prefix="generation"
        )
        self._active: dict[tuple[Path, str, str], tuple[str, Future]] = {}
        self._last_admitted_path: Path | None = None
        self._maintenance_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="evidence")
        self._maintenance_future: Future | None = None
        self._inspection_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="custody")
        self._inspections: dict[Path, Future] = {}
        self._stores: dict[Path, GenerationStore] = {}
        self._ready: dict[Path, tuple[GenerationStore, list[LogicalRequest]]] = {}
        self._seen_paths: set[Path] = set()
        self._last_inspected_path: Path | None = None

    @property
    def active_count(self) -> int:
        return len(self._active)

    def close(self) -> None:
        self._pool.shutdown(wait=True)
        self._maintenance_pool.shutdown(wait=True)
        self._inspection_pool.shutdown(wait=True)

    def _inspect_store(
        self, path: Path, store: GenerationStore | None
    ) -> tuple[GenerationStore, list[LogicalRequest]]:
        if store is None:
            store = GenerationStore(path, writer_lock=_writer_lock(self.config))
        return store, _eligible_requests(store)

    def _purge_batch(self, paths: list[Path]) -> list[dict[str, str]]:
        return [result for path in paths for result in _purge_evidence(self.config, path)]

    def poll(self) -> list[dict[str, str]]:
        results = []
        if self._maintenance_future is not None and self._maintenance_future.done():
            try:
                results.extend(self._maintenance_future.result())
            except Exception as exc:
                results.append({"state": "evidence_purge_error", "error": str(exc)})
            self._maintenance_future = None
        for key, (request_id, future) in list(self._active.items()):
            if not future.done():
                continue
            try:
                results.append(future.result())
            except Exception as exc:
                results.append({"request_id": request_id, "state": "error", "error": str(exc)})
            del self._active[key]

        for path, future in list(self._inspections.items()):
            if not future.done():
                continue
            try:
                store, requests = future.result()
                self._stores[path] = store
                self._ready[path] = (store, requests)
            except Exception as exc:
                self._ready.pop(path, None)
                results.append(
                    {
                        "state": "store_inspection_error",
                        "context_id": path.parent.parent.name,
                        "error": str(exc),
                    }
                )
            del self._inspections[path]

        paths = sorted(self.config.contexts_root.glob("*/marginalia/generation.sqlite"))
        inspection_order = list(paths)
        if self._last_inspected_path in inspection_order:
            pivot = inspection_order.index(self._last_inspected_path) + 1
            inspection_order = inspection_order[pivot:] + inspection_order[:pivot]
        # Newly discovered projects precede the existing census. Failed stores
        # count as seen, so repeated failures cannot monopolize every scan slot.
        inspection_order = [path for path in inspection_order if path not in self._seen_paths] + [
            path for path in inspection_order if path in self._seen_paths
        ]
        for path in inspection_order:
            if len(self._inspections) >= 4:
                break
            if path in self._inspections:
                continue
            self._inspections[path] = self._inspection_pool.submit(
                self._inspect_store, path, self._stores.get(path)
            )
            self._seen_paths.add(path)
            self._last_inspected_path = path
        if self._last_admitted_path in paths:
            pivot = paths.index(self._last_admitted_path) + 1
            paths = paths[pivot:] + paths[:pivot]
        candidates = [
            (path, self._ready[path][0], self._ready[path][1])
            for path in paths
            if path in self._ready
        ]
        # One admission per database per round prevents a large first project
        # from consuming every slot ahead of other projects. Rotate the first
        # database after the last admission to avoid starvation between polls.
        while self.active_count < self.config.max_concurrent_sessions:
            admitted = False
            for path, store, requests in candidates:
                if self.active_count >= self.config.max_concurrent_sessions:
                    break
                while requests:
                    request = requests.pop(0)
                    key = (path, request.project_id, request.session_id)
                    if key in self._active:
                        continue
                    future = self._pool.submit(_drive_request, self.config, store, request)
                    self._active[key] = (request.id, future)
                    self._last_admitted_path = path
                    admitted = True
                    break
            if not admitted:
                break
        # Expiry scans and their audit-writer lock have a separate single owner.
        # A slow filesystem/audit writer must not stop generation discovery or
        # settlement. Preserve exact purge/error semantics without overlap or
        # an unbounded maintenance queue.
        if paths and self._maintenance_future is None:
            self._maintenance_future = self._maintenance_pool.submit(self._purge_batch, paths)
        return results


def refresh_provider_readiness(config: WorkerConfig) -> dict[str, Any]:
    """Project providerd's content-free endpoint readiness where web can read it.

    The web process deliberately holds no provider credentials, so the worker
    publishes the daemon's readiness verdicts — statuses only, never values or
    paths — into the shared application volume. The write is atomic; a failed
    refresh leaves the previous projection in place.
    """
    gateway = AgProviderGateway(
        config.providerctl,
        config.providerctl_config,
        config.model_config,
    )
    endpoints = gateway.endpoint_readiness()
    document = {
        "schema": "marginalia.provider-readiness/v1",
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
        "endpoints": endpoints,
    }
    with _writer_lock(config).shared():
        path = config.readiness_path
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(path, document)
    return {"state": "provider_readiness_refreshed", "endpoints": len(endpoints)}


def main() -> int:
    config = WorkerConfig.from_environment()
    parent = config.contexts_root.parent
    data_root = config.data_root or (parent.parent if parent.name == ".marginalia" else parent)
    with WorkerOwnership(data_root) as acquired:
        if not acquired:
            print(json.dumps({"event": "generation_worker_inactive"}), flush=True)
            return 0
        print(json.dumps({"event": "generation_worker_started"}), flush=True)
        scheduler = GenerationScheduler(config)
        heartbeat = WorkerHeartbeat(data_root)
        heartbeat.publish(1)
        sequence = 1
        # Readiness has its own single bounded command owner. Its providerctl call
        # must not stop generation settlement or discovery in the polling thread.
        readiness_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="readiness")
        readiness_future: Future | None = None
        readiness_refreshed_at = float("-inf")
        try:
            while True:
                if readiness_future is not None and readiness_future.done():
                    try:
                        readiness = readiness_future.result()
                    except Exception as exc:
                        readiness = {"state": "provider_readiness_error", "error": str(exc)}
                    print(
                        json.dumps({"event": "generation_worker_result", **readiness}), flush=True
                    )
                    readiness_future = None
                if (
                    readiness_future is None
                    and time.monotonic() - readiness_refreshed_at
                    >= config.readiness_interval_seconds
                ):
                    readiness_refreshed_at = time.monotonic()
                    readiness_future = readiness_pool.submit(refresh_provider_readiness, config)
                for result in scheduler.poll():
                    print(json.dumps({"event": "generation_worker_result", **result}), flush=True)
                sequence += 1
                heartbeat.publish(sequence)
                time.sleep(config.poll_seconds)
        finally:
            scheduler.close()
            readiness_pool.shutdown(wait=True)
