# SPDX-License-Identifier: Apache-2.0
"""Operator-enrolled incident discovery and bounded, serialized supervision.

Reports are read-only evidence. This worker's separately installed configuration
selects policy, source, mechanics, target, executable paths and existing issuer.
There is no command or deployment selector in a report or HTTP request.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
import tempfile
import uuid
from pathlib import Path

from gov_webui.writer_placement import reject_captured_paths, conditional_writer
from gov_webui.writer_lock import WriterLock

from gov_webui.remediation_boundaries import (
    ACTION_KINDS,
    CONFIG_SCHEMA,
    PROFILE_SCHEMA,
    json_digest,
    policy_source_boundary,
    read_json,
)
from gov_webui.remediation_controllers import ControllerRefusal, install, install_bytes, sha
from gov_webui.remediation_driver import (
    RemediationActionDriver,
    PROFILE_SCHEMA as JOB_PROFILE_SCHEMA,
)
from gov_webui.remediation_policy import RemediationPolicy, RemediationPolicyError, strict_json
from gov_webui.remediation_store import RemediationConflict, RemediationLimit, RemediationStore
from gov_webui.remediation_workflow import RemediationWorkflow, operator_view


def _owned_file(path: Path, limit: int) -> bytes:
    if not path.is_absolute() or ".." in path.parts or path.is_symlink():
        raise ControllerRefusal("operator path is not an ordinary absolute path")
    directory = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in path.parts[1:-1]:
            successor = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory
            )
            os.close(directory)
            directory = successor
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory
        )
        with os.fdopen(fd, "rb") as handle:
            before = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_uid != os.getuid()
                or stat.S_IMODE(before.st_mode) not in {0o400, 0o600}
                or before.st_nlink != 1
                or before.st_size > limit
            ):
                raise ControllerRefusal("operator file owner/mode/size refused")
            raw = handle.read(limit + 1)
            after = os.fstat(handle.fileno())
        stable = lambda s: (
            s.st_dev,
            s.st_ino,
            s.st_size,
            s.st_mtime_ns,
            s.st_ctime_ns,
            s.st_mode,
            s.st_nlink,
        )
        current = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        if stable(before) != stable(after) or stable(current) != stable(before) or len(raw) > limit:
            raise ControllerRefusal("operator file changed while reading")
        return raw
    except OSError as exc:
        raise ControllerRefusal("operator/report pathname component refused") from exc
    finally:
        os.close(directory)


def _executable(path: Path, content: bytes):
    install_bytes(path, content, mode=0o700)


class RemediationWorker:
    def __init__(self, configuration: Path, *, writer_lock: WriterLock | None = None):
        self.writer_lock = writer_lock
        self.configuration = configuration
        raw = _owned_file(configuration, 65536)
        p = strict_json(raw, 65536)
        fields = {
            "schema",
            "policy_path",
            "policy_digest",
            "state_root",
            "registry",
            "pipeline_profile_path",
            "pipeline_profile_digest",
            "transport",
            "native_budget",
            "command_timeout_seconds",
            "reports",
            "max_reports_per_scan",
            "max_jobs_per_cycle",
            "poll_seconds",
        }
        if (
            not isinstance(p, dict)
            or not fields <= set(p) <= fields | {"trigger_mode", "canonical_source"}
            or p["schema"] != "marginalia.remediation-worker/v1"
        ):
            raise ControllerRefusal("worker configuration is not the installed closed shape")
        if p.get("trigger_mode", "user_invoked") not in {"operator_discovery", "user_invoked"}:
            raise ControllerRefusal("worker trigger mode invalid")
        self.user_invoked = p.get("trigger_mode", "user_invoked") == "user_invoked"
        self.user_requests = {}
        canonical = p.get("canonical_source")
        if canonical is not None and (
            not isinstance(canonical, dict)
            or set(canonical) != {"repository", "ref"}
            or not isinstance(canonical["repository"], str)
            or not Path(canonical["repository"]).is_absolute()
            or ".." in Path(canonical["repository"]).parts
            or "\x00" in canonical["repository"]
            or "\n" in canonical["repository"]
            or canonical["ref"] != "refs/heads/main"
        ):
            raise ControllerRefusal("canonical source is not operator enrolled")
        for key, maximum in (
            ("max_reports_per_scan", 1024),
            ("max_jobs_per_cycle", 64),
            ("poll_seconds", 300),
        ):
            if type(p[key]) is not int or not 1 <= p[key] <= maximum:
                raise ControllerRefusal("worker scan/runtime limit invalid")
        if (
            not isinstance(p["reports"], list)
            or len(p["reports"]) > 64
            or any(
                not isinstance(r, dict) or set(r) != {"path", "project_id"} for r in p["reports"]
            )
        ):
            raise ControllerRefusal("report roots are not individually enrolled")
        for r in p["reports"]:
            if (
                not Path(r["path"]).is_absolute()
                or ".." in Path(r["path"]).parts
                or not isinstance(r["project_id"], str)
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}", r["project_id"]) is None
            ):
                raise ControllerRefusal("report root/project identity invalid")
        if not isinstance(p["transport"], dict) or set(p["transport"]) != {
            "ag_loopctl",
            "docket",
            "issuer_key",
            "python",
        }:
            raise ControllerRefusal("worker transport not installed")
        for path in list(p["transport"].values()) + [
            p["state_root"],
            p["registry"],
            p["pipeline_profile_path"],
        ]:
            if (
                not isinstance(path, str)
                or not Path(path).is_absolute()
                or ".." in Path(path).parts
                or "\n" in path
                or "\x00" in path
            ):
                raise ControllerRefusal("worker authority path invalid")
        native = p["native_budget"]
        if (
            not isinstance(native, dict)
            or set(native) != {"retry_limit", "probe_limit", "escalation_limit"}
            or any(type(n) is not int or not 0 <= n <= 64 for n in native.values())
        ):
            raise ControllerRefusal("worker native budget invalid")
        self.data, self.configuration_digest = p, "sha256:" + sha(raw)
        self.policy = RemediationPolicy.load(Path(p["policy_path"]))
        if self.policy.digest != p["policy_digest"]:
            raise ControllerRefusal("worker policy differs from operator enrollment")
        self.root = Path(p["state_root"])
        for key in ("repository", "reference"):
            boundary = Path(self.policy.data[key]["path"]).resolve()
            if any(
                Path(p[k]).resolve().is_relative_to(boundary)
                for k in ("state_root", "registry", "policy_path", "pipeline_profile_path")
            ):
                raise ControllerRefusal("worker authority state overlaps candidate boundary")
        if type(p["command_timeout_seconds"]) is not int or not 1 <= p[
            "command_timeout_seconds"
        ] <= min(3600, self.policy.data["budgets"]["max_runtime_seconds"]):
            raise ControllerRefusal("worker command deadline invalid")
        reject_captured_paths(self.root, Path(p["registry"]))
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        budgets = self.policy.data["budgets"]
        self.store = RemediationStore(
            Path(p["registry"]),
            writer_lock=WriterLock(Path(p["registry"]).parent, create=True),
            **{
                k: budgets[k]
                for k in ("max_attempts", "max_actions", "max_incident_bytes", "max_event_bytes")
            },
        )
        self.driver = RemediationActionDriver(self.policy, self.store, self.root)
        self.workflow = RemediationWorkflow(
            self.policy,
            self.store,
            execute_authorized_action=self._execute,
            inspect_authorized_action=self.driver.inspect_authorized_action,
            inspect_current_target=self.driver.inspect_current_target,
        )
        self.owner = "remediation-owner-" + str(uuid.uuid4())

    def _publish(self, job_id: str, *, terminal: str = "OPEN", action: str | None = None):
        from datetime import datetime, timezone
        from gov_webui.remediation_intake import REPAIR_STATUS_SCHEMA

        for root, report, digest, request, request_digest in self.user_requests.get(job_id, []):
            output = root / "status"
            with conditional_writer(output, self.writer_lock):
                s = output.lstat()
                if (
                    not stat.S_ISDIR(s.st_mode)
                    or s.st_uid != os.getuid()
                    or stat.S_IMODE(s.st_mode) != 0o700
                ):
                    raise ControllerRefusal("repair status root is not operator provisioned")
                row = {
                    "schema": REPAIR_STATUS_SCHEMA,
                    "incident_id": report["incident_id"],
                    "project_id": report["project_id"],
                    "report_sha256": digest,
                    "request_sha256": request_digest,
                    "terminal": terminal,
                    "action": action,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
                # This file is a replaceable read projection, never an immutable
                # mechanics receipt. Originals and initiation evidence stay intact.
                fd, temporary = tempfile.mkstemp(prefix=".repair-status-", dir=output)
                try:
                    with os.fdopen(fd, "w") as handle:
                        json.dump(row, handle, sort_keys=True)
                        handle.write("\n")
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temporary, output / ("repair-" + report["incident_id"] + ".json"))
                    dfd = os.open(output, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        os.fsync(dfd)
                    finally:
                        os.close(dfd)
                finally:
                    Path(temporary).unlink(missing_ok=True)

    def _execute(self, kind, bindings, job_id, owner, generation):
        if self.user_invoked and kind == "deploy":
            self._prepare_source_reconciliation(job_id)
        self._publish(job_id, action=kind)
        return self.driver.execute_authorized_action(kind, bindings, job_id, owner, generation)

    def _prepare_source_reconciliation(self, job_id: str):
        """Record the source relationship before any deployment effect.

        Only local Git reads and a bounded review patch: never fetch, merge,
        cherry-pick, push or create a PR. Existing candidate custody is retained.
        """
        if any(e["kind"] == "source_reconciliation_prepared" for e in self.store.events(job_id)):
            return
        actions = self.store.actions(job_id)
        builds = [
            a
            for a in actions
            if a["kind"] == "build"
            and a["state"] == "TERMINAL"
            and a["result"]["outcome"] == "succeeded"
        ]
        qualified = [
            a
            for a in actions
            if a["kind"] == "qualify"
            and a["state"] == "TERMINAL"
            and a["result"]["outcome"] == "succeeded"
        ]
        if not builds or not qualified:
            raise ControllerRefusal("source reconciliation lacks qualified build")
        build, qualification = builds[-1], qualified[-1]
        source = build["result"]["facts"]["source_revision"]
        root = self.root / "jobs" / job_id
        candidate = root / "candidate"
        preparation = root / "canonical-integration-candidate.json"
        try:
            previous = strict_json(_owned_file(preparation, 64000), 64000)
        except ControllerRefusal:
            if preparation.exists():
                raise
        else:
            # Durable publication may precede its event acknowledgment. Recover
            # the original snapshot, even if canonical main has moved since.
            if previous.get("classification") == "upstream_candidate":
                patch = previous["review_patch"]
                path = root / "canonical-integration.patch"
                if (
                    patch["path"] != str(path)
                    or "sha256:"
                    + sha(
                        _owned_file(
                            path,
                            self.policy.data["budgets"]["max_patch_bytes"]
                            + self.policy.data["budgets"]["max_witness_bytes"]
                            + 65536,
                        )
                    )
                    != patch["sha256"]
                ):
                    raise ControllerRefusal("retained canonical review patch differs")
            self.store.record_source_reconciliation(job_id, previous)
            return
        from datetime import datetime, timezone

        data = {
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "classification": "local_exception",
            "reason": "canonical_source_not_enrolled",
            "deployed_source": source,
            "canonical_head": None,
            "canonical_ref": "refs/heads/main",
            "candidate_repository": str(candidate),
            "candidate_branch": None,
            "incident_id": self.store.snapshot(job_id)["original_report_id"],
            "build_receipt": build["result_digest"],
            "qualification_receipt": qualification["result_digest"],
            "witness_digest": qualification["result"]["facts"].get("witness_digest"),
            "candidate_inventory_digest": qualification["result"]["facts"][
                "candidate_inventory_digest"
            ],
            "review_patch": None,
            "automatic_promotion": False,
        }

        def git(repository, *args):
            return (
                subprocess.check_output(
                    [
                        "/usr/bin/git",
                        "--no-optional-locks",
                        "-c",
                        "core.hooksPath=/dev/null",
                        "-c",
                        "core.fsmonitor=false",
                        "-C",
                        str(repository),
                        *args,
                    ],
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
                .decode()
                .strip()
            )

        canonical = self.data.get("canonical_source")
        if canonical is not None:
            data["canonical_repository"] = canonical["repository"]
            try:
                head = git(
                    canonical["repository"], "rev-parse", "--verify", canonical["ref"] + "^{commit}"
                )
                if not re.fullmatch(r"[0-9a-f]{40}", head):
                    raise ControllerRefusal("canonical ref identity invalid")
                data["canonical_head"] = head
                candidate_tree = git(candidate, "rev-parse", "--verify", source + "^{tree}")
                canonical_tree = git(canonical["repository"], "rev-parse", head + "^{tree}")
                data.update(candidate_tree=candidate_tree, canonical_tree=canonical_tree)
                data["candidate_branch"] = git(
                    candidate, "symbolic-ref", "--quiet", "--short", "HEAD"
                )
                if git(candidate, "rev-parse", "HEAD") != source:
                    raise ControllerRefusal("retained repair branch differs from built source")
                if candidate_tree == canonical_tree:
                    data.update(
                        classification="already_canonical", reason="source_tree_matches_canonical"
                    )
                else:
                    patch = subprocess.check_output(
                        [
                            "/usr/bin/git",
                            "--no-optional-locks",
                            "-c",
                            "core.hooksPath=/dev/null",
                            "-c",
                            "core.fsmonitor=false",
                            "-C",
                            str(candidate),
                            "format-patch",
                            "-1",
                            "--stdout",
                            "--no-signature",
                            "--no-ext-diff",
                            "--no-textconv",
                            source,
                        ],
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                    )
                    if (
                        len(patch)
                        > self.policy.data["budgets"]["max_patch_bytes"]
                        + self.policy.data["budgets"]["max_witness_bytes"]
                        + 65536
                    ):
                        raise ControllerRefusal("canonical review patch exceeds bound")
                    path = root / "canonical-integration.patch"
                    install_bytes(path, patch)
                    data.update(
                        classification="upstream_candidate",
                        reason="qualified_repair_differs_from_canonical",
                        review_patch={"path": str(path), "sha256": "sha256:" + sha(patch)},
                    )
            except (OSError, subprocess.SubprocessError, UnicodeError, ControllerRefusal):
                data.update(
                    classification="local_exception",
                    reason="canonical_comparison_or_candidate_custody_unavailable",
                )
        install(preparation, data)
        self.store.record_source_reconciliation(job_id, data)

    def _current(self):
        if "sha256:" + sha(_owned_file(self.configuration, 65536)) != self.configuration_digest:
            raise ControllerRefusal("worker enrollment changed")

    def enroll(self, job: dict):
        self._current()
        p = self.data
        pipeline_path = Path(p["pipeline_profile_path"])
        raw = _owned_file(pipeline_path, 65536)
        if "sha256:" + sha(raw) != p["pipeline_profile_digest"]:
            raise ControllerRefusal("operator pipeline profile changed")
        pipeline = strict_json(raw, 65536)
        if (
            not isinstance(pipeline, dict)
            or set(pipeline)
            != {
                "schema",
                "policy_path",
                "jobs_root",
                "runner_root",
                "suite_profiles",
                "provider",
                "build_parent_image",
                "target_profile_path",
                "target_profile_digest",
            }
            or pipeline["schema"] != "marginalia.remediation-pipeline-profile/v1"
        ):
            raise ControllerRefusal("pipeline not an installed closed profile")
        if (
            pipeline["policy_path"] != p["policy_path"]
            or pipeline["jobs_root"] != str(self.root / "jobs")
            or pipeline["target_profile_digest"] != self.policy.data["target"]["profile_sha256"]
        ):
            raise ControllerRefusal("pipeline differs from enrolled worker namespace")
        job_id = job["job_id"]
        if re.fullmatch(r"remediation-[0-9a-f]{64}", job_id) is None:
            raise ControllerRefusal("registry job identity invalid")
        root = self.root / "jobs" / job_id
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        limits, source_boundary = (
            json_digest(self.policy.data["budgets"]),
            policy_source_boundary(self.policy),
        )
        controller_digests = set(self.policy.data["controllers"].values())
        if len(controller_digests) != 1:
            raise ControllerRefusal("worker requires one fixed installed controller module")
        profile = {
            "schema": PROFILE_SCHEMA,
            "controller_digest": next(iter(controller_digests)),
            "allowed_action_kinds": sorted(ACTION_KINDS),
            "target_profile_digest": pipeline["target_profile_digest"],
            "source_boundary_digest": source_boundary,
            "limits_digest": limits,
        }
        install(root / "executor-profile.json", profile)
        admission = {
            "schema": "marginalia.remediation-operator-admission/v1",
            "job_id": job_id,
            "incident_digest": job["incident_digest"],
            "policy_digest": self.policy.digest,
            "worker_configuration_digest": self.configuration_digest,
        }
        install(root / "admission.json", admission)
        runtime_path = root / "runtime-config.json"
        runtime = {
            "schema": CONFIG_SCHEMA,
            "registry": str(self.store.path),
            "policy": p["policy_path"],
            "policy_digest": self.policy.digest,
            "job_id": job_id,
            "admission_digest": json_digest(admission),
            "source_boundary_digest": source_boundary,
            "target_profile_digest": pipeline["target_profile_digest"],
            "executor_profile": str(root / "executor-profile.json"),
            "executor_profile_digest": json_digest(profile),
            "limits_digest": limits,
            "descriptors_root": str(root / "descriptors"),
            "executor_journal": str(root / "executor-attempts.sqlite"),
            "action_plan": None,
        }
        install(runtime_path, runtime)
        wrappers = {}
        for role, function in (
            ("observation_resolver", "observation_main"),
            ("standing_resolver", "standing_main"),
            ("docket_standing_resolver", "docket_standing_main"),
            ("executor", "main"),
        ):
            module = "remediation_executor_cli" if role == "executor" else "remediation_boundaries"
            # All interpolated identities/paths came from operator config and
            # fixed hash namespaces; no incident text enters Python source.
            content = (
                "#!" + p["transport"]["python"] + "\nimport os\n"
                "os.environ['MARGINALIA_REMEDIATION_CONFIG']=" + repr(str(runtime_path)) + "\n"
                "from gov_webui."
                + module
                + " import "
                + function
                + "\nraise SystemExit("
                + function
                + "())\n"
            ).encode()
            path = root / role
            _executable(path, content)
            wrappers[role] = str(path)
        transport = {
            k: p["transport"][k] for k in ("ag_loopctl", "docket", "issuer_key")
        } | wrappers
        hashes = {
            k: "sha256:" + sha(Path(path).read_bytes())
            for k, path in transport.items()
            if k != "issuer_key"
        }
        install(
            root / "operator-job-profile.json",
            {
                "schema": JOB_PROFILE_SCHEMA,
                "job_id": job_id,
                "runtime_config": str(runtime_path),
                "runtime_config_digest": json_digest(runtime),
                "transport": transport,
                "transport_sha256": hashes,
                "command_timeout_seconds": p["command_timeout_seconds"],
                "native_budget": p["native_budget"],
                "pipeline_profile_path": p["pipeline_profile_path"],
                "pipeline_profile_digest": p["pipeline_profile_digest"],
            },
        )

    def discover(self):
        self._current()
        self.user_requests = {}
        count, scanned = 0, 0
        for enrolled in self.data["reports"]:
            directory = Path(enrolled["path"])
            if directory.is_symlink():
                raise ControllerRefusal("report directory changed to a link")
            if not directory.exists():
                continue
            with os.scandir(directory) as entries:
                paths = []
                for entry in entries:
                    scanned += 1
                    if scanned > self.data["max_reports_per_scan"]:
                        raise ControllerRefusal(
                            "enrolled report directory exceeds scan budget; operator review required"
                        )
                    if entry.name.startswith("incident-") and entry.name.endswith(".json"):
                        paths.append(directory / entry.name)
            for path in sorted(paths):
                report_id = path.stem
                if self.user_invoked:
                    from gov_webui.remediation_intake import read_report, read_repair_request

                    try:
                        report, digest = read_report(path, enrolled["project_id"])
                        request, request_digest = read_repair_request(
                            directory.parent, report, digest
                        )
                        # Requests and report files have the same installed owner boundary.
                        owned = _owned_file(directory.parent / "repair-requests" / path.name, 64000)
                        if sha(owned) != request_digest:
                            raise ControllerRefusal("repair request changed during admission")
                    except (OSError, ValueError, TypeError, KeyError, ControllerRefusal):
                        continue
                    if request["disposition"] != "REQUESTED":
                        continue
                    raw = _owned_file(path, self.policy.data["budgets"]["max_incident_bytes"])
                    if sha(raw) != digest:
                        raise ControllerRefusal("report changed during request admission")
                    job = self.workflow.submit(report_id, raw)
                    self.store.record_user_request(
                        job["job_id"], request, "sha256:" + request_digest
                    )
                    self.user_requests.setdefault(job["job_id"], []).append(
                        (directory.parent, report, digest, request, request_digest)
                    )
                    count += 1
                    continue
                try:
                    self.store.original_incident(report_id)
                    continue
                except RemediationConflict:
                    pass
                raw = _owned_file(path, self.policy.data["budgets"]["max_incident_bytes"])
                envelope = strict_json(raw, self.policy.data["budgets"]["max_incident_bytes"])
                if (
                    envelope.get("incident_id") != report_id
                    or envelope.get("project_id") != enrolled["project_id"]
                ):
                    raise ControllerRefusal("report identity differs from enrolled project")
                job = self.workflow.submit(report_id, raw)
                self.enroll(job)
                count += 1
        return count

    def cycle(self):
        fd = os.open(
            self.root / ".worker.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
        )
        try:
            observed = os.fstat(fd)
            if (
                not stat.S_ISREG(observed.st_mode)
                or observed.st_nlink != 1
                or observed.st_uid != os.getuid()
            ):
                raise ControllerRefusal("worker exclusion file identity invalid")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ControllerRefusal(
                    "another enrolled worker owns local runtime allocation"
                ) from exc
            try:
                result = self._cycle()
                for row in result["results"]:
                    self._publish(row["job_id"], terminal=row["status"])
                return result
            except Exception:
                for job_id in self.user_requests:
                    self._publish(job_id, terminal="RECONCILIATION_REQUIRED")
                raise
        finally:
            os.close(fd)

    def _cycle(self):
        discovered = self.discover()
        results = []
        jobs = self.store.jobs()
        owed = {
            job["job_id"]: any(a["state"] != "TERMINAL" for a in self.store.actions(job["job_id"]))
            for job in jobs
        }
        for job in sorted(jobs, key=lambda j: not owed[j["job_id"]]):
            if self.user_invoked and job["job_id"] not in self.user_requests:
                # Loss of consent evidence never abandons physical recovery or
                # grants execution. Inspect owed producers; do not start a successor.
                for action in self.store.actions(job["job_id"]):
                    if action["state"] != "TERMINAL":
                        observed = self.driver.inspect_authorized_action(action)
                        if observed is not None and observed.get("outcome") != "uncertain":
                            self.store.reconcile_action(
                                action["action_id"],
                                "reconcile-" + sha(json.dumps(observed, sort_keys=True).encode()),
                                observed,
                            )
                if owed[job["job_id"]]:
                    results.append(
                        {
                            "job_id": job["job_id"],
                            "status": "RECONCILIATION_REQUIRED",
                            "human_review_required": True,
                        }
                    )
                    break
                continue
            if job["status"] != "OPEN":
                self._publish(job["job_id"], terminal=job["status"])
            if job["status"] != "OPEN" or len(results) >= self.data["max_jobs_per_cycle"]:
                continue
            # Another live owner is left alone. Unsettled effects are inspected
            # only once its owner has gone, never executed on lease expiry.
            if (
                job["owner_id"] not in {None, self.owner}
                and job["lease_until"] > self.store.clock()
            ):
                if owed[job["job_id"]]:
                    break
                continue
            if (
                not owed[job["job_id"]]
                and job["attempts"] >= self.store.max_attempts
                and job["lease_until"] <= self.store.clock()
            ):
                try:
                    reviewed = self.store.require_budget_review(job["job_id"], self.owner)
                except RemediationConflict:
                    results.append(
                        {
                            "job_id": job["job_id"],
                            "status": "RECONCILIATION_REQUIRED",
                            "human_review_required": True,
                            "diagnostic_code": "budget_exhausted_custody_retained",
                        }
                    )
                    break
                results.append(
                    {
                        "job_id": job["job_id"],
                        "status": reviewed["status"],
                        "human_review_required": True,
                    }
                )
                continue
            envelope = strict_json(self.store.original_incident(job["original_report_id"]), 64000)
            capture = envelope.get("capture_deployment", {})
            eligible = (
                capture.get("build_sha") == self.policy.data["repository"]["baseline_revision"]
            )
            if self.user_invoked and eligible and not owed[job["job_id"]]:
                try:
                    self.policy.validate_current(require_material_change=True)
                except RemediationPolicyError:
                    eligible = False
            if not eligible and not owed[job["job_id"]]:
                claimed = self.store.claim(
                    job["job_id"], self.owner, self.policy.data["budgets"]["lease_seconds"]
                )
                self.store.append_stage(
                    job["job_id"],
                    self.owner,
                    claimed["owner_generation"],
                    "source_identity_refused",
                    {"expected_source": self.policy.data["repository"]["baseline_revision"]},
                )
                self.store.close_job(
                    job["job_id"], self.owner, claimed["owner_generation"], "HUMAN_REVIEW_REQUIRED"
                )
                results.append({"job_id": job["job_id"], "status": "HUMAN_REVIEW_REQUIRED"})
                self._publish(job["job_id"], terminal="HUMAN_REVIEW_REQUIRED")
                continue
            self.enroll(job)
            if self.user_invoked and any(
                a["kind"] == "build"
                and a["state"] == "TERMINAL"
                and a["result"]["outcome"] == "succeeded"
                for a in self.store.actions(job["job_id"])
            ):
                self._prepare_source_reconciliation(job["job_id"])
            try:
                result = self.workflow.run(job["job_id"], self.owner)
            except RemediationLimit:
                # No budget reset, replacement execution or expired-lease
                # inference. A held effect/slot keeps explicit review custody.
                try:
                    reviewed = self.store.require_budget_review(job["job_id"], self.owner)
                except RemediationConflict:
                    results.append(
                        {
                            "job_id": job["job_id"],
                            "status": "RECONCILIATION_REQUIRED",
                            "human_review_required": True,
                            "diagnostic_code": "budget_exhausted_custody_retained",
                        }
                    )
                    break
                results.append(
                    {
                        "job_id": job["job_id"],
                        "status": reviewed["status"],
                        "human_review_required": True,
                    }
                )
                continue
            results.append(result.__dict__)
            self._publish(job["job_id"], terminal=result.status)
            if result.status == "RECONCILIATION_REQUIRED":
                break  # An old producer may still consume the shared envelope.
        return {
            "schema": "marginalia.remediation-cycle/v1",
            "new_reports": discovered,
            "results": results,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "operation",
        choices=("once", "serve", "status", "intake-once", "intake-serve", "intake-status"),
    )
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    if args.operation.startswith("intake-"):
        from gov_webui.remediation_intake import RemediationIntake

        intake = RemediationIntake(args.config)
        previous = None
        while True:
            result = intake.cycle(inspect_only=args.operation == "intake-status")
            if result != previous:
                print(json.dumps(result, sort_keys=True), flush=True)
                previous = result
            if args.operation != "intake-serve":
                return 0
            time.sleep(intake.data["poll_seconds"])
    worker = RemediationWorker(
        args.config,
        writer_lock=WriterLock(Path(os.environ.get("MARGINALIA_DATA_ROOT", "/data")), create=True),
    )
    if args.operation == "status":
        print(json.dumps(operator_view(worker.store), sort_keys=True))
        return 0
    while True:
        print(json.dumps(worker.cycle(), sort_keys=True), flush=True)
        if args.operation == "once":
            return 0
        time.sleep(worker.data["poll_seconds"])


if __name__ == "__main__":
    raise SystemExit(main())
