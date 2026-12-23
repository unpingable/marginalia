# SPDX-License-Identifier: Apache-2.0
"""C1 executor's one installed handler module; no model command dispatch.

An operator profile binds paths and fixed runner descriptors. Incident and model
strings cannot become a profile, executable, source root or deployment selector.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from gov_webui.writer_placement import reject_captured_paths

from gov_webui.ag_provider_gateway import AgProviderGateway
from gov_webui.remediation_agent import CodingAgent
from gov_webui.remediation_controllers import (
    ControllerRefusal,
    DockerMechanics,
    SandboxProfile,
    TrustedSandbox,
    canonical,
    install,
    inspect_clean_commit,
    sha,
    storage_admission,
    tree_inventory,
    DeploymentController,
    install_bytes,
)
from gov_webui.remediation_executor_cli import RemediationMechanicsResult
from gov_webui.remediation_policy import RemediationPolicy, strict_json
from gov_webui.remediation_witness import canonical_reproducer, validate_witness
from gov_webui.remediation_target import TrustedTargetAdapter
from gov_webui.generation_executor import (
    ProviderDefinitiveFailure,
    ProviderRefusedBeforeSend,
    VerifiedProviderExecutionClosure,
)
from gov_webui.generation_store import GenerationStore


def _read_exact(path: Path, digest: str):
    if not path.is_absolute() or path.is_symlink():
        raise ControllerRefusal("installed descriptor path invalid")
    raw = path.read_bytes()
    if "sha256:" + sha(raw) != digest:
        raise ControllerRefusal("installed descriptor digest differs")
    return strict_json(raw, 2_000_000)


def _qualification_manifest(path: Path, digest: str, image: str) -> dict:
    """Fixed owner-installed manifest; never selected by candidate or model."""
    fields = {
        "schema",
        "accepted",
        "source_revision",
        "image_digest",
        "source_dependency_list",
        "protected_files",
        "suites",
        "pytest_plugins",
        "fixed_pytest_options",
        "approved_skips",
        "minimum_collected_tests",
    }
    try:
        value = _read_exact(path, digest)
        if (
            not isinstance(value, dict)
            or set(value) != fields
            or value["schema"] != "marginalia.remediation-frozen-python-suites/v1"
            or value["accepted"] is not True
            or not isinstance(value["source_revision"], str)
            or not re.fullmatch(r"[0-9a-f]{40}", value["source_revision"])
            or value["image_digest"] != image
            or type(value["minimum_collected_tests"]) is not int
            or value["minimum_collected_tests"] < 1
            or value["pytest_plugins"] != ["pytest_asyncio.plugin", "pytest_timeout"]
            or value["fixed_pytest_options"] != ["--timeout=60"]
            or not isinstance(value["suites"], dict)
            or set(value["suites"]) != {"baseline", "remediation"}
        ):
            raise ValueError("frozen manifest shape differs")

        def relative(path):
            return (
                isinstance(path, str)
                and bool(path)
                and not Path(path).is_absolute()
                and not any(part in {"", ".", ".."} for part in path.split("/"))
            )

        def bare_hash(digest):
            return isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)

        for key, fields in [
            ("source_dependency_list", {"path", "sha256"}),
            ("protected_files", {"path", "sha256", "mode"}),
        ]:
            entries = value[key]
            if not isinstance(entries, list) or not entries:
                raise ValueError("missing protected dependencies")
            paths = []
            for entry in entries:
                if (
                    not isinstance(entry, dict)
                    or set(entry) != fields
                    or not relative(entry["path"])
                    or not bare_hash(entry["sha256"])
                    or (
                        "mode" in fields
                        and (type(entry["mode"]) is not int or not 0 <= entry["mode"] <= 0o777)
                    )
                ):
                    raise ValueError("invalid protected dependency")
                paths.append(entry["path"])
            if len(paths) != len(set(paths)):
                raise ValueError("duplicate protected dependency")
        suite_paths = []
        for paths in value["suites"].values():
            if not isinstance(paths, list) or not paths:
                raise ValueError("empty frozen suite")
            if any(
                not relative(path) or not path.startswith("tests/test_") or not path.endswith(".py")
                for path in paths
            ):
                raise ValueError("invalid frozen suite path")
            suite_paths.extend(paths)
        if len(suite_paths) != len(set(suite_paths)):
            raise ValueError("duplicate frozen suite path")
        actual = [
            {key: entry[key] for key in ("path", "sha256", "mode")}
            for entry in tree_inventory(path.parent / "reference")
        ]
        if sorted(value["protected_files"], key=lambda entry: entry["path"]) != actual:
            raise ValueError("protected reference tree differs")
        dependencies = {entry["path"]: entry["sha256"] for entry in value["source_dependency_list"]}
        sources = {
            entry["path"]: entry["sha256"] for entry in actual if entry["path"].startswith("src/")
        }
        if dependencies != sources or not set(suite_paths) <= {entry["path"] for entry in actual}:
            raise ValueError("frozen suite dependency inventory differs")
        if not isinstance(value["approved_skips"], list):
            raise ValueError("invalid approved skips")
        for entry in value["approved_skips"]:
            if (
                not isinstance(entry, dict)
                or set(entry) != {"module", "reason_sha256"}
                or not relative(entry["module"])
                or not entry["module"].startswith("tests/")
                or not entry["module"].endswith(".py")
                or not bare_hash(entry["reason_sha256"])
            ):
                raise ValueError("invalid approved skip tuple")
        return value
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ControllerRefusal("frozen qualification manifest invalid") from exc


def _qualification_metadata(
    stderr: bytes,
    parsed: dict,
    frozen: dict,
    manifest_digest: str,
    input_digest: str,
    source_digest: str,
) -> bool:
    private = strict_json(stderr, 1_048_576)
    fields = {
        "schema",
        "manifest_sha256",
        "input_manifest_sha256",
        "source_inventory_sha256",
        "tests",
        "failures",
        "errors",
        "skips",
        "skip_inventory",
        "junit_sha256",
        "full_log_sha256",
        "junit_hex",
        "full_log_hex",
    }
    if (
        not isinstance(private, dict)
        or set(private) != fields
        or private["schema"] != "marginalia.remediation-private-qualification-receipt/v1"
    ):
        return False
    for key in {
        "manifest_sha256",
        "input_manifest_sha256",
        "source_inventory_sha256",
        "junit_sha256",
        "full_log_sha256",
    }:
        if not isinstance(private[key], str) or not re.fullmatch(r"[0-9a-f]{64}", private[key]):
            return False
    for name in ("junit", "full_log"):
        encoded = private[name + "_hex"]
        if (
            not isinstance(encoded, str)
            or len(encoded) > 200 * 1024 * 2
            or len(encoded) % 2
            or not re.fullmatch(r"[0-9a-f]*", encoded)
        ):
            return False
        if sha(bytes.fromhex(encoded)) != private[name + "_sha256"]:
            return False
    if (
        private["manifest_sha256"] != manifest_digest
        or private["input_manifest_sha256"] != input_digest
        or private["source_inventory_sha256"] != source_digest
    ):
        return False
    if any(
        type(private[key]) is not int or private[key] < 0
        for key in {"tests", "failures", "errors", "skips"}
    ):
        return False
    if (
        private["tests"] != parsed["case_count"]
        or private["tests"] < frozen["minimum_collected_tests"]
        or private["errors"] != 0
        or private["failures"] > private["tests"]
        or ((private["failures"] == 0) is not parsed["passed"])
    ):
        return False
    inventory = private["skip_inventory"]
    if not isinstance(inventory, list) or len(inventory) != private["skips"]:
        return False
    # Repeated approved tuples may describe distinct skipped test cases.
    return all(
        isinstance(entry, dict)
        and set(entry) == {"module", "reason_sha256"}
        and entry in frozen["approved_skips"]
        for entry in inventory
    )


class PipelineMechanics:
    def __init__(self, context):
        self.context = context
        d = context.descriptor
        if (
            set(d) != {"schema", "role", "producer", "profile_path", "profile_digest", "bindings"}
            or d["schema"] != "marginalia.remediation-mechanics-descriptor/v1"
            or d["role"] != context.plan.action_kind
            or d["producer"] != context.action["descriptor"]["producer"]
            or not isinstance(d["bindings"], dict)
        ):
            raise ControllerRefusal("mechanics descriptor differs from exact admitted action")
        expected = context.config.profile()["controller_digest"]
        if "sha256:" + sha(Path(__file__).read_bytes()) != expected:
            raise ControllerRefusal("executing controller code differs from installed profile")
        self.profile = _read_exact(Path(d["profile_path"]), d["profile_digest"])
        p = self.profile
        if (
            set(p)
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
            or p["schema"] != "marginalia.remediation-pipeline-profile/v1"
        ):
            raise ControllerRefusal("pipeline profile is not the fixed installed shape")
        self.policy = RemediationPolicy.load(Path(p["policy_path"]))
        if self.policy.digest != context.plan.policy_digest:
            raise ControllerRefusal("pipeline policy differs from authorized work")
        self.root = Path(p["jobs_root"]) / context.plan.job_id
        self.action_root = self.root / "mechanics" / context.plan.action_id
        self.candidate = self.root / "candidate"
        self.reference = Path(self.policy.data["reference"]["path"])
        self.baseline = Path(self.policy.data["repository"]["path"])
        self.runner = Path(p["runner_root"])
        reject_captured_paths(self.root, self.candidate, self.runner, self.reference, self.baseline)
        for path in (self.root, self.runner, self.reference, self.baseline):
            if not path.is_absolute() or path.is_symlink():
                raise ControllerRefusal("installed mechanics root is not admitted")
        if self.root.is_relative_to(self.baseline) or self.root.is_relative_to(self.reference):
            raise ControllerRefusal("candidate state overlaps trusted baseline/reference")
        self.docker = DockerMechanics()

    def _test(
        self, source: Path, witness: Path | None, suite_id: str, *, inspect_only: bool = False
    ) -> dict:
        if suite_id not in self.profile["suite_profiles"]:
            raise ControllerRefusal("suite identity not installed")
        allowed = {x["id"]: x for x in self.policy.data["suites"]}
        if suite_id not in allowed:
            raise ControllerRefusal("suite not operator admitted")
        descriptor = self.profile["suite_profiles"][suite_id]
        fields = {"profile", "runner_file"} | (
            {"manifest_sha256"} if suite_id == "qualification" else set()
        )
        if set(descriptor) != fields:
            raise ControllerRefusal("suite descriptor has unknown fields")
        profile = SandboxProfile(**descriptor["profile"])
        if profile.image != allowed[suite_id]["image_digest"]:
            raise ControllerRefusal("qualification image differs from policy")
        frozen = (
            _qualification_manifest(
                self.runner / "frozen-python-suites.json",
                descriptor["manifest_sha256"],
                profile.image,
            )
            if suite_id == "qualification"
            else None
        )
        runner_file = self.runner / descriptor["runner_file"]
        if sha(runner_file.read_bytes()) != allowed[suite_id]["runner_sha256"].removeprefix(
            "sha256:"
        ):
            raise ControllerRefusal("frozen qualification runner changed")
        raw = canonical_reproducer() if witness is None else witness.read_bytes()
        if suite_id != "qualification":
            validate_witness(raw)
        inventory = tree_inventory(source, limit=self.policy.data["budgets"]["max_source_bytes"])
        source_digest = sha(canonical(inventory))
        source_hash = sha((source / self.policy.data["repair"]["file"]).read_bytes())
        identity = sha(
            canonical(
                {
                    "action": self.context.plan.action_id,
                    "source": source_digest,
                    "witness": sha(raw),
                    "suite": suite_id,
                }
            )
        )
        sealed = self.root / "test-sources" / source_digest
        seal = sealed.parent / (source_digest + ".json")

        def unknown():
            return {
                "passed": False,
                "status": "indeterminate",
                "receipt_sha256": sha(
                    canonical({"test_identity": identity, "observation": "unestablished"})
                ),
                "source_sha256": source_hash,
                "case_count": 0,
                "diagnostic_code": "runner_failed",
            }

        if not seal.exists():
            if inspect_only:
                return unknown()
            if sealed.exists():
                raise ControllerRefusal("unsealed qualification source requires reconciliation")
            storage_admission(sum(entry["size"] for entry in inventory))
            sealed.mkdir(parents=True, mode=0o755)
            for entry in inventory:
                src, dst = source / entry["path"], sealed / entry["path"]
                dst.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
                fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(fd, "rb") as handle:
                    content = handle.read(self.policy.data["budgets"]["max_source_bytes"] + 1)
                if sha(content) != entry["sha256"]:
                    raise ControllerRefusal("qualification source changed while freezing")
                fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, entry["mode"])
                with os.fdopen(fd, "wb") as handle:
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
                dst.chmod(entry["mode"])
            if tree_inventory(source) != inventory or tree_inventory(sealed) != inventory:
                raise ControllerRefusal("qualification source snapshot differs")
            install(seal, {"inventory_digest": source_digest})
        if sha(canonical(tree_inventory(sealed))) != source_digest:
            raise ControllerRefusal("sealed qualification source changed")
        inputs = self.root / "test-inputs" / identity
        if inspect_only and not inputs.is_dir():
            return unknown()
        if not inspect_only:
            inputs.mkdir(parents=True, exist_ok=True, mode=0o755)
        vector = inputs / "witness.json"
        if vector.exists() and vector.read_bytes() != raw:
            raise ControllerRefusal("test input digest binding differs")
        if not vector.exists():
            if inspect_only:
                return unknown()
            install_bytes(vector, raw, mode=0o644)
        manifest = inputs / "manifest.json"
        expected_manifest = (
            canonical(
                {
                    "schema": "marginalia.remediation-runner-input/v1",
                    "kind": "qualification" if suite_id == "qualification" else "witness",
                    "witness_sha256": "sha256:" + sha(raw),
                }
            )
            + b"\n"
        )
        if inspect_only:
            if not manifest.exists() or manifest.read_bytes() != expected_manifest:
                return unknown()
        else:
            install_bytes(manifest, expected_manifest, mode=0o644)
        test = TrustedSandbox(self.root / "sandbox", profile, docker=self.docker)
        observed = (
            test.inspect(identity)
            if inspect_only
            else test.run(
                identity, candidate_root=sealed, runner_root=self.runner, input_root=inputs
            )
        )
        receipt = self.root / "sandbox" / identity / "result.json"
        output = self.root / "sandbox" / identity / "output.json"
        # Process exit is not a regression witness. Startup, import and timeout
        # failures remain operational uncertainty instead of "bug reproduced".
        if not receipt.exists() or not output.exists() or observed.get("timeout") is not False:
            return unknown()
        try:
            custody = strict_json(output.read_bytes(), 4_500_000)
            stdout = bytes.fromhex(custody["stdout_hex"])
            stderr = bytes.fromhex(custody["stderr_hex"])
            if (
                custody["truncated"] is not False
                or sha(stdout) != custody["stdout_sha256"]
                or sha(stderr) != custody["stderr_sha256"]
            ):
                return unknown()
            parsed = strict_json(stdout, 64_000)
            if suite_id != "qualification":
                if stderr:
                    return unknown()
                cases = validate_witness(raw)["cases"]
                if (
                    set(parsed) != {"schema", "witness_sha256", "passed", "cases"}
                    or parsed["schema"] != "marginalia.remediation-witness-result/v1"
                    or parsed["witness_sha256"] != sha(raw)
                    or type(parsed["passed"]) is not bool
                    or not isinstance(parsed["cases"], list)
                    or len(parsed["cases"]) != len(cases)
                ):
                    return unknown()
                for number, case in enumerate(parsed["cases"]):
                    if (
                        set(case) != {"case", "passed", "observed_outcome"}
                        or type(case["case"]) is not int
                        or case["case"] != number
                        or type(case["passed"]) is not bool
                        or not isinstance(case["observed_outcome"], str)
                    ):
                        return unknown()
                if parsed["passed"] != all(case["passed"] for case in parsed["cases"]):
                    return unknown()
                count = len(cases)
            else:
                if (
                    set(parsed) != {"schema", "passed", "case_count", "witness_sha256"}
                    or parsed["schema"] != "marginalia.remediation-qualification-result/v1"
                    or parsed["witness_sha256"] != sha(raw)
                    or type(parsed["passed"]) is not bool
                    or type(parsed["case_count"]) is not int
                    or parsed["case_count"] < 1
                ):
                    return unknown()
                if not _qualification_metadata(
                    stderr,
                    parsed,
                    frozen,
                    descriptor["manifest_sha256"].removeprefix("sha256:"),
                    sha(expected_manifest),
                    source_digest,
                ):
                    return unknown()
                count = parsed["case_count"]
            passed = parsed["passed"]
            if observed.get("exit_code") != (0 if passed else 1):
                return unknown()
        except (ValueError, KeyError, TypeError):
            return unknown()
        return {
            "passed": passed,
            "status": "passed" if passed else "failed",
            "receipt_sha256": sha(receipt.read_bytes())
            if receipt.exists()
            else sha(canonical(observed)),
            "source_sha256": source_hash,
            "case_count": count,
            "diagnostic_code": "witness_passed" if passed else "witness_failed",
        }

    def _chain(self, kind: str, binding_key: str | None = None):
        rows = [
            x
            for x in self.context.store.actions(self.context.plan.job_id)
            if x["kind"] == kind
            and x["state"] == "TERMINAL"
            and x["result"]["outcome"] == "succeeded"
        ]
        if len(rows) != 1:
            raise ControllerRefusal("stage lacks one exact trusted predecessor receipt")
        if binding_key is not None and rows[0]["result"][
            "receipt_digest"
        ] != self.context.descriptor["bindings"].get(binding_key):
            raise ControllerRefusal("stage predecessor receipt differs from authorized binding")
        return rows[0]["result"]["facts"]

    def reproduce(self):
        result = self._test(self.baseline, None, "reproducer")
        if result["status"] == "indeterminate":
            return "indeterminate", {"execution_terminal": False}
        reproduced = result["status"] == "failed"
        return "success", {
            "execution_terminal": True,
            "baseline_reproduced": reproduced,
            "classification": "REPRODUCED" if reproduced else "NOT_REPRODUCED",
            "fixed_reproducer_digest": "sha256:" + sha(canonical_reproducer()),
            "source_sha256": result["source_sha256"],
            "receipt_sha256": result["receipt_sha256"],
        }

    def agent(self):
        previous = self._chain("reproduce", "reproduction_receipt")
        if previous.get("baseline_reproduced") is not True:
            raise ControllerRefusal("repair lacks a reproduced existing invariant")
        if not self.candidate.exists():
            storage_admission(self.policy.data["budgets"]["max_source_bytes"])
            branch = "remediation/" + self.context.plan.job_id.removeprefix("remediation-")[:32]
            # Root controller creates the branch. There is no Git/shell tool.
            subprocess.run(
                [
                    "/usr/bin/git",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-C",
                    str(self.baseline),
                    "worktree",
                    "add",
                    "-b",
                    branch,
                    str(self.candidate),
                    self.policy.data["repository"]["baseline_revision"],
                ],
                check=True,
                timeout=30,
                capture_output=True,
                umask=0o022,
            )
        agent = self._coding_agent()
        result = agent.run(self.context.dispatch.attempt, self.context.dispatch.marker)
        install(self.action_root / "agent-result.json", result)
        if result.get("provider_executions_closed") is not True:
            return "indeterminate", {
                "execution_terminal": False,
                "provider_executions_closed": False,
            }
        if result.get("outcome") != "CANDIDATE_PROPOSED":
            return "failure", {
                "execution_terminal": True,
                "provider_executions_closed": True,
                "classification": "EXTERNAL_PROVIDER_FAILURE"
                if result.get("outcome") == "PROVIDER_EXTERNAL"
                else result.get("classification"),
                "human_review_required": result.get("classification") == "HUMAN_REVIEW_REQUIRED",
            }
        candidate = self.policy.verify_candidate(self.candidate, self.reference)
        witnesses = sorted((self.candidate / self.policy.data["witness_directory"]).glob("*.json"))
        if len(witnesses) != 1:
            raise ControllerRefusal("candidate lacks one new exact regression witness")
        baseline_test = self._test(self.baseline, witnesses[0], "witness")
        fixed_test = self._test(self.candidate, witnesses[0], "witness")
        if baseline_test["status"] != "failed" or not fixed_test["passed"]:
            raise ControllerRefusal(
                "candidate witness is not an independent baseline failure/fixed pass"
            )
        install(
            self.action_root / "agent-independent-tests.json",
            {
                "schema": "marginalia.remediation-independent-agent-tests/v1",
                "coding_result_digest": "sha256:" + sha(canonical(result)),
                "candidate_inventory_digest": candidate["inventory_digest"],
                "witness_digest": "sha256:" + sha(witnesses[0].read_bytes()),
                "witness_path": str(witnesses[0].relative_to(self.candidate)),
                "baseline_receipt_sha256": baseline_test["receipt_sha256"],
                "candidate_receipt_sha256": fixed_test["receipt_sha256"],
            },
        )
        return "success", {
            "execution_terminal": True,
            "provider_executions_closed": True,
            "new_regression_witness": True,
            "baseline_witness_failed": True,
            "witness_digest": "sha256:" + sha(witnesses[0].read_bytes()),
            "witness_path": str(witnesses[0].relative_to(self.candidate)),
            "candidate_inventory_digest": candidate["inventory_digest"],
        }

    def _coding_agent(self, *, inspect_only: bool = False):
        previous = self._chain("reproduce")
        agent_root = self.root / "coding-agent"
        if inspect_only and (not self.candidate.is_dir() or not agent_root.is_dir()):
            return None
        provider = self.profile["provider"]
        if set(provider) != {"providerctl", "providerctl_config", "model_config"}:
            raise ControllerRefusal("provider adapter shape changed")
        gateway = AgProviderGateway(
            *(Path(provider[k]) for k in ("providerctl", "providerctl_config", "model_config"))
        )
        envelope = json.loads(
            self.context.store.original_incident(
                self.context.store.snapshot(self.context.plan.job_id)["original_report_id"]
            )
        )
        owner_check = lambda: self.context.store.owner_active(
            self.context.plan.job_id, self.context.owner_id, self.context.plan.owner_generation
        )
        if not inspect_only:
            agent_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        agent = CodingAgent(
            self.policy,
            self.candidate,
            self.reference,
            agent_root,
            gateway,
            test_runner=lambda *, candidate_root, witness_path, suite_id: self._test(
                candidate_root, witness_path, suite_id
            ),
            owner_check=owner_check,
            incident_envelope=envelope,
            reproduction_receipt={
                "status": "failed",
                "source_sha256": previous["source_sha256"],
                "receipt_sha256": previous["receipt_sha256"],
                "invariant": "ordinary_complete_response_is_authored",
            },
        )
        return agent

    def local_execution_closed(self):
        from gov_webui.remediation_process import execution_closed

        path = self.action_root / "executor-process.json"
        if not path.is_file() or path.is_symlink():
            return False
        try:
            return (
                execution_closed(
                    strict_json(path.read_bytes(), 64_000),
                    self.context.plan.identity,
                    self.context.dispatch.canonical_value(),
                )
                is True
            )
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def closure_facts(self):
        """Reconcile original effects only; owner expiry never establishes death."""
        local = self.local_execution_closed()
        facts = {
            "local_execution_closed": local,
            "provider_executions_closed": False,
            "test_executions_closed": False,
        }
        if not local:
            return facts
        try:
            agent = self._coding_agent(inspect_only=True)
            if agent is None:
                return facts
            identity = CodingAgent._action_identity(
                self.policy.digest, self.context.dispatch.attempt, self.context.dispatch.marker
            )
            root = self.root / "coding-agent"
            admission = strict_json((root / "admission.json").read_bytes(), 64_000)
            if admission.get("action_identity") != identity:
                return facts
            closed = True
            turns = sorted(root.glob("turn-*.json"))
            if len(turns) > self.policy.data["budgets"]["max_model_calls"]:
                return facts
            for number, path in enumerate(turns, 1):
                turn = agent._load(path.name)
                if turn.get("action_identity") != identity or turn.get("number") != number:
                    return facts
                transaction = turn.get("transaction")
                if not isinstance(transaction, dict):
                    # Preparing owns custody too; absence of an ACK does not
                    # establish that the native call or reservation never ran.
                    closed = False
                    continue
                dispatch = transaction.get("dispatch")
                if not isinstance(dispatch, str) or not re.fullmatch(
                    r"sha256:[0-9a-f]{64}", dispatch
                ):
                    return facts
                try:
                    response = agent.gateway.fetch(
                        dispatch, selected_model=self.policy.data["model_route"]["model_alias"]
                    )
                    if (
                        not isinstance(response, dict)
                        or response.get("outcome") != "authored"
                        or response.get("receipt", {}).get("provider_dispatch") != dispatch
                    ):
                        closed = False
                except (ProviderDefinitiveFailure, ProviderRefusedBeforeSend):
                    pass
                except Exception as exc:
                    proof = getattr(exc, "execution_closure", None)
                    if not (
                        isinstance(proof, VerifiedProviderExecutionClosure)
                        and proof.provider_dispatch == dispatch
                        and GenerationStore._valid_available_closure(
                            dispatch, proof.exact_event_stream, proof.event_stream
                        )
                    ):
                        closed = False
            facts["provider_executions_closed"] = closed
            sandbox = self.root / "sandbox"
            test_closed = True
            for directory in sandbox.iterdir() if sandbox.is_dir() else ():
                if not directory.is_dir() or directory.is_symlink():
                    return facts
                intent_path = directory / "intent.json"
                if not intent_path.is_file():
                    test_closed = False
                    continue
                intent = strict_json(intent_path.read_bytes(), 64_000)
                profiles = [
                    SandboxProfile(**d["profile"])
                    for d in self.profile["suite_profiles"].values()
                    if canonical(d["profile"]) == canonical(intent.get("profile"))
                ]
                if len(profiles) != 1:
                    return facts
                observed = TrustedSandbox(sandbox, profiles[0], docker=self.docker).inspect(
                    directory.name
                )
                if observed.get("status") not in {"passed", "failed"}:
                    test_closed = False
            facts["test_executions_closed"] = test_closed
            return facts
        except (OSError, ValueError, KeyError, TypeError):
            return facts

    def inspect_coding_witness_receipts(self, held, candidate, witness_digest):
        """Original coding test trees differ from independent baseline trees."""
        try:
            evidence = held["witnesses"]
            if (
                held.get("candidate") != candidate
                or len(evidence) != 1
                or set(evidence[0])
                != {"witness_sha256", "baseline_receipt_sha256", "candidate_receipt_sha256"}
                or evidence[0]["witness_sha256"] != witness_digest.removeprefix("sha256:")
            ):
                return False
            suite = self.profile["suite_profiles"]["witness"]
            profile = SandboxProfile(**suite["profile"])
            if len(candidate["witnesses"]) != 1:
                return False
            relative = candidate["witnesses"][0]["path"]
            expected_sources = {
                "baseline_receipt_sha256": sha(
                    (self.baseline / self.policy.data["repair"]["file"]).read_bytes()
                ),
                "candidate_receipt_sha256": sha(
                    (self.candidate / self.policy.data["repair"]["file"]).read_bytes()
                ),
            }
            for key, expected in expected_sources.items():
                digest = evidence[0][key]
                if not re.fullmatch(r"[0-9a-f]{64}", digest):
                    return False
                paths = [
                    p
                    for p in (self.root / "sandbox").glob("*/result.json")
                    if sha(p.read_bytes()) == digest
                ]
                if len(paths) != 1:
                    return False
                directory = paths[0].parent
                observed = TrustedSandbox(
                    self.root / "sandbox", profile, docker=self.docker
                ).inspect(directory.name)
                if observed.get("status") != ("failed" if key.startswith("baseline") else "passed"):
                    return False
                intent = strict_json((directory / "intent.json").read_bytes(), 64_000)
                inputs, source = Path(intent["input_root"]), Path(intent["candidate_root"])
                if (
                    not inputs.is_relative_to(self.root / "test-inputs")
                    or not source.is_relative_to(self.root / "test-sources")
                    or "sha256:" + sha((inputs / "witness.json").read_bytes()) != witness_digest
                    or sha((source / self.policy.data["repair"]["file"]).read_bytes()) != expected
                    or "sha256:" + sha((source / relative).read_bytes()) != witness_digest
                ):
                    return False
                normalized = self._test(
                    source, inputs / "witness.json", "witness", inspect_only=True
                )
                if normalized["receipt_sha256"] != digest or normalized["status"] != (
                    "failed" if key.startswith("baseline") else "passed"
                ):
                    return False
            return True
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def _witness_identity(self):
        candidate = self.policy.verify_candidate(self.candidate, self.reference)
        if len(candidate["witnesses"]) != 1:
            raise ControllerRefusal("candidate witness set changed")
        witness = candidate["witnesses"][0]
        held = self._chain("agent")
        if witness["sha256"] != held.get("witness_digest") or witness["path"] != held.get(
            "witness_path"
        ):
            raise ControllerRefusal("sealed regression witness changed")
        return self.candidate / witness["path"], witness["sha256"]

    def qualify(self):
        before = self._chain("agent", "agent_receipt")
        candidate = self.policy.verify_candidate(self.candidate, self.reference)
        if candidate["inventory_digest"] != before["candidate_inventory_digest"]:
            raise ControllerRefusal("candidate changed after coding seal")
        self._witness_identity()
        result = self._test(self.candidate, None, "qualification")
        return (
            "indeterminate"
            if result["status"] == "indeterminate"
            else "success"
            if result["passed"]
            else "failure"
        ), {
            **before,
            "execution_terminal": result["status"] != "indeterminate",
            "regression_passed": True,
            "frozen_suites_passed": result["passed"],
            "qualification_receipt_digest": "sha256:" + result["receipt_sha256"],
        }

    def _git(self, *args):
        result = subprocess.run(
            [
                "/usr/bin/git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgSign=false",
                "-C",
                str(self.candidate),
                *args,
            ],
            capture_output=True,
            check=True,
            timeout=30,
            umask=0o022,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": "/nonexistent",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "Marginalia remediation",
                "GIT_AUTHOR_EMAIL": "remediation@localhost",
                "GIT_COMMITTER_NAME": "Marginalia remediation",
                "GIT_COMMITTER_EMAIL": "remediation@localhost",
            },
        )
        return result.stdout.decode().strip()

    def build(self):
        qualified = self._chain("qualify", "qualification_receipt")
        witness_path, witness_digest = self._witness_identity()
        candidate = self.policy.verify_candidate(self.candidate, self.reference)
        if (
            qualified.get("frozen_suites_passed") is not True
            or qualified.get("baseline_witness_failed") is not True
            or candidate["inventory_digest"] != qualified.get("candidate_inventory_digest")
        ):
            raise ControllerRefusal("build lacks unchanged independently qualified candidate")
        root = self.action_root
        commit_intent = root / "commit-intent.json"
        if not commit_intent.exists():
            if (
                self._git("rev-parse", "HEAD")
                != self.policy.data["repository"]["baseline_revision"]
            ):
                raise ControllerRefusal("repair branch has an unrecorded commit")
            install(
                commit_intent,
                {
                    "baseline_revision": self.policy.data["repository"]["baseline_revision"],
                    "candidate_inventory_digest": candidate["inventory_digest"],
                    "witness_digest": qualified["witness_digest"],
                },
            )
            witness_files = sorted(
                str(p.relative_to(self.candidate))
                for p in (self.candidate / self.policy.data["witness_directory"]).glob("*.json")
            )
            self._git("add", "--", self.policy.data["repair"]["file"], *witness_files)
            self._git("commit", "-m", "Repair " + self.context.plan.job_id)
        source = inspect_clean_commit(self.candidate)
        if self._git("rev-parse", "HEAD^") != self.policy.data["repository"]["baseline_revision"]:
            raise ControllerRefusal("repair commit parent differs from admitted baseline")
        if (
            self.policy.verify_candidate(self.candidate, self.reference)["inventory_digest"]
            != candidate["inventory_digest"]
        ):
            raise ControllerRefusal("repair source changed after qualification")
        install(root / "commit.json", source)
        tag = "marginalia:remediation-" + self.context.plan.action_id[:24]
        context_dir = root / "build-context"
        if (root / "build-intent.json").exists():
            # The exact first build's outcome needs observation, not another build.
            return self._inspect_build()
        storage_admission(self.policy.data["budgets"]["max_source_bytes"] + 100 * 1024**2)
        context_dir.mkdir(parents=True, mode=0o755)
        for name in ("pyproject.toml", "README.md", "AG_CONTRACT.md"):
            shutil.copyfile(self.candidate / name, context_dir / name)
        shutil.copytree(self.candidate / "src", context_dir / "src")
        target = self._target()
        companions = target.data["companions"]
        base = self.profile["build_parent_image"]
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", base):
            raise ControllerRefusal("build parent not an exact qualified artifact")
        # The candidate cannot provide Dockerfile, build command, base or labels.
        dockerfile = (
            "FROM " + base + "\nWORKDIR /app\nCOPY pyproject.toml README.md AG_CONTRACT.md ./\n"
            "COPY src/ src/\nRUN pip install --no-cache-dir --no-build-isolation --no-deps .\n"
            "LABEL org.opencontainers.image.revision=" + json.dumps(source["source_revision"]) + " "
            "marginalia.provider.source=" + json.dumps(companions["provider_source"]) + " "
            "marginalia.provider.binary.sha256="
            + json.dumps(companions["provider_binary_sha256"].removeprefix("sha256:"))
            + "\n"
            "ENV MARGINALIA_BUILD_SHA=" + source["source_revision"] + "\n"
        )
        (context_dir / "Dockerfile").write_text(dockerfile)
        install(
            root / "build-intent.json",
            {
                "source": source,
                "tag": tag,
                "base": base,
                "context_digest": "sha256:" + sha(canonical(tree_inventory(context_dir))),
                "candidate_inventory_digest": candidate["inventory_digest"],
                "witness_digest": witness_digest,
                "witness_path": str(witness_path.relative_to(self.candidate)),
            },
        )
        builder = DockerMechanics(configuration_root=root / "docker-cli")
        completed = builder.command(
            "build",
            "--network",
            "none",
            "--tag",
            tag,
            str(context_dir),
            timeout=min(600, self.policy.data["budgets"]["max_runtime_seconds"]),
            check=False,
        )
        install(
            root / "build-output.json",
            {
                "exit_code": completed.returncode,
                "stdout_sha256": sha(completed.stdout),
                "stderr_sha256": sha(completed.stderr),
                "stdout_hex": completed.stdout[:1048576].hex(),
                "stderr_hex": completed.stderr[:1048576].hex(),
            },
        )
        if completed.returncode:
            return "failure", {"execution_terminal": True, "build_passed": False}
        rows = strict_json(self.docker.command("image", "inspect", tag).stdout, 2_000_000)
        if not isinstance(rows, list) or len(rows) != 1:
            raise ControllerRefusal("completed build lacks one exact image")
        from gov_webui.remediation_image import QualifiedImageProof

        QualifiedImageProof(root / "image-proof").prove(
            self.context.plan.action_id,
            rows[0]["Id"],
            base,
            self.candidate / "src/gov_webui",
            self.policy.data["budgets"]["max_source_bytes"],
        )
        return self._inspect_build()

    def _inspect_build(self):
        intent = json.loads((self.action_root / "build-intent.json").read_bytes())
        source = inspect_clean_commit(self.candidate, intent["source"]["source_revision"])
        candidate = self.policy.verify_candidate(self.candidate, self.reference)
        witness_path, witness_digest = self._witness_identity()
        if intent.get("witness_digest") != witness_digest or intent.get("witness_path") != str(
            witness_path.relative_to(self.candidate)
        ):
            raise ControllerRefusal("built witness changed")
        if candidate["inventory_digest"] != intent["candidate_inventory_digest"]:
            raise ControllerRefusal("built source changed")
        result = self.docker.command("image", "inspect", intent["tag"], check=False)
        if result.returncode:
            return "indeterminate", {"execution_terminal": False}
        rows = json.loads(result.stdout)
        if len(rows) != 1:
            raise ControllerRefusal("build identity ambiguous")
        row = rows[0]
        image = row["Id"]
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise ControllerRefusal("built artifact identity invalid")
        if (
            row["Config"]["Labels"].get("org.opencontainers.image.revision")
            != source["source_revision"]
        ):
            raise ControllerRefusal("built artifact source label differs")
        base = json.loads(self.docker.command("image", "inspect", intent["base"]).stdout)[0]
        prefix = base["RootFS"]["Layers"]
        if row["RootFS"]["Layers"][: len(prefix)] != prefix:
            raise ControllerRefusal("build lost exact qualified predecessor layers")
        # Docker content identity plus the closed, frozen build context is the
        # build correspondence witness. A changed context never gains a receipt.
        if (
            "sha256:" + sha(canonical(tree_inventory(self.action_root / "build-context")))
            != intent["context_digest"]
        ):
            raise ControllerRefusal("build context changed after intent")
        from gov_webui.remediation_image import QualifiedImageProof

        proof = QualifiedImageProof(self.action_root / "image-proof").inspect(
            self.context.plan.action_id,
            image,
            intent["base"],
            self.candidate / "src/gov_webui",
            self.policy.data["budgets"]["max_source_bytes"],
        )
        if proof is None:
            return "indeterminate", {"execution_terminal": False}
        if (
            any(
                proof.get(k) is not True
                for k in (
                    "package_matches_source",
                    "native_companions_match_parent",
                    "containers_never_started",
                )
            )
            or proof["native_inventory"]["candidate"]["ag-providerd"]["sha256"]
            != self._target().data["companions"]["provider_binary_sha256"]
        ):
            raise ControllerRefusal("artifact source/native proof differs from admitted target")
        facts = {
            "execution_terminal": True,
            "candidate_inventory_digest": candidate["inventory_digest"],
            "source_revision": source["source_revision"],
            "image": image,
            "witness_digest": witness_digest,
            "witness_path": intent["witness_path"],
            "installed_artifact_proof_digest": "sha256:" + proof["receipt_sha256"],
            "qualification_receipt_digest": self._chain("qualify")["qualification_receipt_digest"],
        }
        install(self.action_root / "artifact.json", facts)
        return "success", facts

    def _target(self):
        if self.profile["target_profile_digest"] != self.policy.data["target"]["profile_sha256"]:
            raise ControllerRefusal("target profile differs from enrolled policy")
        target = TrustedTargetAdapter.from_profile(
            Path(self.profile["target_profile_path"]), self.profile["target_profile_digest"]
        )
        if target.data["id"] != self.policy.data["target"]["id"]:
            raise ControllerRefusal("target differs from enrolled policy")
        target.bind_candidate_source(
            self.candidate,
            jobs_root=self.profile["jobs_root"],
            job_id=self.context.plan.job_id,
        )
        if target.data.get("kind") == "household-compose":
            target.bind_execution_context(self.context)
        return target

    def _deployment_controller(self):
        target = self._target()
        return DeploymentController(
            self.root / "deployment-mechanics",
            inspect_target=target.inspect,
            deploy_artifact=target.deploy,
            verify_artifact=target.verify,
            rollback_artifact=target.rollback,
        )

    def deploy(self):
        built, qualified = (
            self._chain("build", "build_receipt"),
            self._chain("qualify", "qualification_receipt"),
        )
        if built["candidate_inventory_digest"] != qualified["candidate_inventory_digest"]:
            raise ControllerRefusal("build and qualification differ")
        target = self._target()
        target._rollback_proof()
        result = self._deployment_controller().deploy(
            self.context.plan.action_id,
            candidate_image=built["image"],
            source_revision=built["source_revision"],
            predecessor_image=self.policy.data["target"]["predecessor_image"],
            qualification={"passed": qualified["frozen_suites_passed"]},
            rollback={"verified": True},
        )
        if result["status"] != "DEPLOYED":
            return "indeterminate", {"execution_terminal": False}
        return "success", {
            **built,
            "target_id": target.data["id"],
            "predecessor_image": self.policy.data["target"]["predecessor_image"],
        }

    def verify(self):
        bindings = self.context.descriptor["bindings"]
        action = self.context.store.action(bindings["deployment_action_id"])
        if (
            action["job_id"] != self.context.plan.job_id
            or action["kind"] not in {"deploy", "rollback"}
            or action["state"] != "TERMINAL"
        ):
            raise ControllerRefusal("verification lacks exact terminal deployment")
        receipt_key = "rollback_receipt" if action["kind"] == "rollback" else "deployment_receipt"
        if action["result"]["receipt_digest"] != bindings.get(receipt_key):
            raise ControllerRefusal(
                "verification deployment receipt differs from authorized binding"
            )
        predecessor = action["result"]["facts"]
        image = predecessor.get("rollback_image", predecessor.get("image"))
        source = (
            self._target().data["predecessor"]["source_revision"]
            if action["kind"] == "rollback"
            else predecessor["source_revision"]
        )
        if (
            action["kind"] == "deploy"
            and action["result"]["outcome"] == "failed"
            and predecessor.get("deployment_completed") is False
        ):
            if predecessor.get("execution_terminal") is not True:
                raise ControllerRefusal("verification failed prefix has unproved original closure")
            from gov_webui.remediation_observer import _closed_stop_prefix

            target = self._target()
            prefix, digest = _closed_stop_prefix(
                target,
                image,
                source,
                action["action_id"],
                predecessor.get("closed_stop_prefix_digest"),
            )
            if predecessor.get("closed_stop_prefix") != prefix:
                raise ControllerRefusal("verification original stopped-prefix differs")
            verification = {
                "image": image,
                "source_revision": source,
                "target_id": target.data["id"],
                "execution_terminal": True,
                "verification_complete": True,
                "diagnostic_code": "original_closed_before_up",
                "identity_matches": False,
                "ready": False,
                "reproducer_passed": False,
                "unrelated_project_passed": False,
                "history_preserved": False,
                "input_preserved": False,
            }
            return "failure", {
                **predecessor,
                "execution_terminal": True,
                "image": image,
                "source_revision": source,
                "verification": verification,
                "target_id": target.data["id"],
                "deployment_action_id": action["action_id"],
            }
        result = self._deployment_controller().verify(
            self.context.plan.action_id, candidate_image=image, source_revision=source
        )
        if (
            result["status"] == "INDETERMINATE"
            or result.get("verification", {}).get("execution_terminal") is False
        ):
            return "indeterminate", {"execution_terminal": False}
        verification = result.get("verification", {})
        # A rollback verifies operational continuity, never claims the failed
        # candidate repair is present in its predecessor.
        keys = {
            "identity_matches",
            "ready",
            "unrelated_project_passed",
            "history_preserved",
            "input_preserved",
        }
        if action["kind"] != "rollback":
            keys.add("reproducer_passed")
        passed = all(verification.get(k) is True for k in keys)
        # Lower-level closure and finished verification are separate facts.
        # A closed partial verification permits rollback, never repair closure.
        if "verification_complete" in verification:
            passed = passed and verification["verification_complete"] is True
        return ("success" if passed else "failure"), {
            **predecessor,
            "execution_terminal": True,
            "image": image,
            "source_revision": source,
            "verification": verification,
            "target_id": self._target().data["id"],
            "deployment_action_id": action["action_id"],
        }

    def rollback(self):
        built = self._chain("build")
        failed = [
            a
            for a in self.context.store.actions(self.context.plan.job_id)
            if a["kind"] == "verify"
            and a["state"] == "TERMINAL"
            and a["result"]["outcome"] == "failed"
        ]
        if len(failed) != 1:
            raise ControllerRefusal("rollback lacks one exact failed candidate verification")
        bindings = self.context.descriptor["bindings"]
        failed_action = failed[0]
        if failed_action["result"]["receipt_digest"] != bindings.get(
            "failed_verification_receipt"
        ) or failed_action["result"]["facts"].get("deployment_action_id") != bindings.get(
            "deployment_action_id"
        ):
            raise ControllerRefusal("rollback failed verification binding differs")
        deployed = self.context.store.action(bindings["deployment_action_id"])
        if (
            deployed["job_id"] != self.context.plan.job_id
            or deployed["kind"] != "deploy"
            or deployed["state"] != "TERMINAL"
            or deployed["result"]["facts"].get("image") != built["image"]
        ):
            raise ControllerRefusal("rollback original deployment binding differs")
        if deployed["result"]["outcome"] == "failed":
            target = self._target()
            if target.data["kind"] != "household-compose":
                raise ControllerRefusal("failed original rollback is household-only")
            from gov_webui.remediation_observer import _closed_stop_prefix

            old = deployed["result"]["facts"]
            prefix, digest = _closed_stop_prefix(
                target,
                built["image"],
                built["source_revision"],
                deployed["action_id"],
                old.get("closed_stop_prefix_digest"),
            )
            if (
                old.get("execution_terminal") is not True
                or old.get("deployment_completed") is not False
                or old.get("closed_stop_prefix") != prefix
            ):
                raise ControllerRefusal("rollback original closed prefix differs")
            directory = self.root / "deployment-mechanics" / self.context.plan.action_id
            if (directory / "intent.json").exists():
                return "indeterminate", {"execution_terminal": False}
            predecessor_image = self.policy.data["target"]["predecessor_image"]
            install(
                directory / "intent.json",
                {"image": predecessor_image, "failed_image": built["image"]},
            )
            target.rollback(predecessor_image)
            if target.inspect() != {
                "image": predecessor_image,
                "source_revision": target.data["predecessor"]["source_revision"],
                "ready": True,
            }:
                return "indeterminate", {"execution_terminal": False}
            return "success", {
                **built,
                "execution_terminal": True,
                "target_id": target.data["id"],
                "rollback_image": predecessor_image,
                "rollback_verified": True,
            }
        result = self._deployment_controller().rollback(
            self.context.plan.action_id,
            candidate_image=built["image"],
            predecessor_image=self.policy.data["target"]["predecessor_image"],
            failed_verification={"status": "REPAIR_FAILED", "image": built["image"]},
        )
        if result["status"] != "DEPLOYMENT_FAILED_ROLLED_BACK":
            return "indeterminate", {"execution_terminal": False}
        return "success", {
            **built,
            "execution_terminal": True,
            "target_id": self._target().data["id"],
            "rollback_image": result["rollback_image"],
            "rollback_verified": True,
        }


def execute_action(context):
    mechanics = PipelineMechanics(context)
    terminal = mechanics.action_root / "result.json"
    if terminal.exists():
        value = json.loads(terminal.read_bytes())
        return RemediationMechanicsResult(**value)
    from gov_webui.remediation_process import capture_execution

    runtime_owner = None
    runtime_path = os.environ.get("MARGINALIA_REMEDIATION_RUNTIME_OWNER")
    if runtime_path is not None:
        from gov_webui.remediation_worker import _owned_file

        path = Path(runtime_path)
        if not path.is_absolute() or any(
            path.is_relative_to(root)
            for root in (mechanics.baseline, mechanics.reference, mechanics.candidate)
        ):
            raise ControllerRefusal("runtime ownership is not operator custody")
        runtime_owner = strict_json(_owned_file(path, 64_000), 64_000)
    identity = capture_execution(
        context.plan.identity, context.dispatch.canonical_value(), runtime_container=runtime_owner
    )
    install(mechanics.action_root / "executor-process.json", identity)
    handler = {
        "reproduce": mechanics.reproduce,
        "agent": mechanics.agent,
        "qualify": mechanics.qualify,
        "build": mechanics.build,
        "deploy": mechanics.deploy,
        "verify": mechanics.verify,
        "rollback": mechanics.rollback,
    }.get(context.plan.action_kind)
    if handler is None:
        raise ControllerRefusal("action handler not yet installed/qualified")
    outcome, facts = handler()
    receipt = {
        "plan": context.plan.identity,
        "dispatch": context.dispatch.canonical_value(),
        "outcome": outcome,
        "producer": context.descriptor["producer"],
        "facts": facts,
    }
    digest = install(mechanics.action_root / "observation.json", receipt)
    result = RemediationMechanicsResult(
        outcome, "sha256:" + digest, context.descriptor["producer"], facts
    )
    install(terminal, result.value())
    return result


def inspect_action(context):
    mechanics = PipelineMechanics(context)
    terminal = mechanics.action_root / "result.json"
    if terminal.exists():
        held = RemediationMechanicsResult(**json.loads(terminal.read_bytes()))
        if held.outcome != "indeterminate":
            return held
    from gov_webui.remediation_observer import inspect_pipeline

    outcome, facts = inspect_pipeline(mechanics)
    observation = {
        "plan": context.plan.identity,
        "dispatch": context.dispatch.canonical_value(),
        "outcome": outcome,
        "producer": context.descriptor["producer"],
        "facts": facts,
    }
    digest = sha(canonical(observation) + b"\n")
    install(mechanics.action_root / "inspections" / (digest + ".json"), observation)
    return RemediationMechanicsResult(
        outcome, "sha256:" + digest, context.descriptor["producer"], facts
    )
