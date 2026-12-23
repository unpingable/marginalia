"""Operational container failures cannot establish a source regression."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from gov_webui import remediation_controller_handlers as h
from gov_webui.remediation_controllers import (
    ControllerRefusal,
    SandboxProfile,
    canonical,
    install,
    sha,
    tree_inventory,
)
from gov_webui.remediation_witness import canonical_reproducer


@pytest.fixture
def runner(tmp_path, monkeypatch):
    mechanics = object.__new__(h.PipelineMechanics)
    mechanics.root = tmp_path / "job"
    mechanics.context = SimpleNamespace(plan=SimpleNamespace(action_id="a" * 64))
    mechanics.runner = tmp_path / "runner"
    mechanics.runner.mkdir()
    (mechanics.runner / "check.py").write_text("trusted = True\n")
    source = tmp_path / "source"
    source.mkdir()
    (source / "code.py").write_text('def parse(): return "authored"\n')
    profile = SandboxProfile(
        "witness", "sha256:" + "b" * 64, ("/usr/local/bin/python", "/runner/check.py")
    )
    mechanics.profile = {
        "suite_profiles": {"witness": {"profile": profile.__dict__, "runner_file": "check.py"}}
    }
    mechanics.policy = SimpleNamespace(
        data={
            "suites": [
                {
                    "id": "witness",
                    "image_digest": profile.image,
                    "runner_sha256": "sha256:" + sha((mechanics.runner / "check.py").read_bytes()),
                }
            ],
            "budgets": {"max_source_bytes": 1024 * 1024},
            "repair": {"file": "code.py"},
        }
    )
    mechanics.docker = None
    state = {
        "exit_code": 1,
        "stdout": {
            "schema": "marginalia.remediation-witness-result/v1",
            "witness_sha256": sha(canonical_reproducer()),
            "passed": False,
            "cases": [{"case": 0, "passed": False, "observed_outcome": "ProviderOutcomeUnknown"}],
        },
        "calls": [],
    }

    class Sandbox:
        def __init__(self, root, profile, docker):
            self.root = root

        def run(self, identity, **mounts):
            state["calls"].append(("run", identity))
            manifest = json.loads((mounts["input_root"] / "manifest.json").read_bytes())
            assert manifest["witness_sha256"] == "sha256:" + sha(canonical_reproducer())
            value = {
                "exit_code": state["exit_code"],
                "timeout": False,
                "passed": state["exit_code"] == 0,
            }
            install(self.root / identity / "result.json", value)
            stdout = state.get("stdout_raw", canonical(state["stdout"]) + b"\n")
            stderr = state.get("stderr_raw", b"")
            if "private" in state and "stderr_raw" not in state:
                stderr = canonical(state["private"]) + b"\n"
            install(
                self.root / identity / "output.json",
                {
                    "stdout_hex": stdout.hex(),
                    "stderr_hex": stderr.hex(),
                    "stdout_sha256": sha(stdout),
                    "stderr_sha256": sha(stderr),
                    "truncated": False,
                },
            )
            return value

        def inspect(self, identity):
            state["calls"].append(("inspect", identity))
            return json.loads((self.root / identity / "result.json").read_bytes())

    monkeypatch.setattr(h, "TrustedSandbox", Sandbox)
    monkeypatch.setattr(h, "storage_admission", lambda *a: {})
    return mechanics, source, state


def test_concrete_case_mismatch_is_a_regression_witness(runner):
    mechanics, source, state = runner
    result = mechanics._test(source, None, "witness")
    assert result["status"] == "failed" and result["diagnostic_code"] == "witness_failed"
    assert result["case_count"] == 1


def test_import_failure_exit_two_is_not_a_source_regression(runner):
    mechanics, source, state = runner
    state.update(
        exit_code=2,
        stdout={
            "schema": "marginalia.remediation-runner-error/v1",
            "code": "runner_failed",
            "stage": "import",
            "execution_terminal": True,
        },
    )
    result = mechanics._test(source, None, "witness")
    assert result["status"] == "indeterminate" and result["case_count"] == 0


@pytest.mark.parametrize(
    "mutation", ["digest", "case_count", "case_index", "pass_conflict", "exit_conflict"]
)
def test_alternate_receipt_cannot_establish_witness(runner, mutation):
    mechanics, source, state = runner
    if mutation == "digest":
        state["stdout"]["witness_sha256"] = "c" * 64
    if mutation == "case_count":
        state["stdout"]["cases"] = []
    if mutation == "case_index":
        state["stdout"]["cases"][0]["case"] = 1
    if mutation == "pass_conflict":
        state["stdout"]["passed"] = True
    if mutation == "exit_conflict":
        state["exit_code"] = 0
    assert mechanics._test(source, None, "witness")["status"] == "indeterminate"


def test_pure_missing_test_inspection_does_not_create_state(runner):
    mechanics, source, state = runner
    assert not mechanics.root.exists()
    assert mechanics._test(source, None, "witness", inspect_only=True)["status"] == "indeterminate"
    assert not mechanics.root.exists() and state["calls"] == []


def test_pure_inspection_recovers_original_exact_structured_receipt(runner):
    mechanics, source, state = runner
    original = mechanics._test(source, None, "witness")
    replay = mechanics._test(source, None, "witness", inspect_only=True)
    assert original == replay and [kind for kind, _ in state["calls"]] == ["run", "inspect"]


def qualification(runner):
    """Local metadata substitution, not an actual protected-suite execution."""
    mechanics, source, state = runner
    witness = canonical_reproducer()
    profile = mechanics.profile["suite_profiles"]["witness"]["profile"]
    protected = mechanics.runner / "reference"
    protected.mkdir()
    files = {
        "src/code.py": (source / "code.py").read_bytes(),
        "tests/test_known.py": b"def test_known(): assert True\n",
        "tests/test_remediation.py": b"def test_remediation(): assert True\n",
    }
    for relative, content in files.items():
        path = protected / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(0o644)
    skips = [
        {"module": "tests/test_generation_companion_processes.py", "reason_sha256": "c" * 64},
        {
            "module": "tests/test_provider_credential_refusal_companion_processes.py",
            "reason_sha256": "d" * 64,
        },
        {"module": "tests/test_provider_policy_companion_processes.py", "reason_sha256": "e" * 64},
    ]
    manifest = {
        "schema": "marginalia.remediation-frozen-python-suites/v1",
        "accepted": True,
        "source_revision": "f" * 40,
        "image_digest": profile["image"],
        "source_dependency_list": [
            {"path": "src/code.py", "sha256": sha((source / "code.py").read_bytes())}
        ],
        "protected_files": [
            {"path": path, "sha256": sha(content), "mode": 0o644} for path, content in files.items()
        ],
        "suites": {
            "baseline": ["tests/test_known.py"],
            "remediation": ["tests/test_remediation.py"],
        },
        "pytest_plugins": ["pytest_asyncio.plugin", "pytest_timeout"],
        "fixed_pytest_options": ["--timeout=60"],
        "approved_skips": skips,
        "minimum_collected_tests": 4,
    }
    path = mechanics.runner / "frozen-python-suites.json"
    path.write_bytes(canonical(manifest) + b"\n")
    mechanics.profile["suite_profiles"]["qualification"] = {
        "profile": profile,
        "runner_file": "check.py",
        "manifest_sha256": "sha256:" + sha(path.read_bytes()),
    }
    mechanics.policy.data["suites"].append(
        {**mechanics.policy.data["suites"][0], "id": "qualification"}
    )
    request = (
        canonical(
            {
                "schema": "marginalia.remediation-runner-input/v1",
                "kind": "qualification",
                "witness_sha256": "sha256:" + sha(witness),
            }
        )
        + b"\n"
    )
    state.update(
        exit_code=0,
        stdout={
            "schema": "marginalia.remediation-qualification-result/v1",
            "passed": True,
            "case_count": 7,
            "witness_sha256": sha(witness),
        },
        private={
            "schema": "marginalia.remediation-private-qualification-receipt/v1",
            "manifest_sha256": sha(path.read_bytes()),
            "input_manifest_sha256": sha(request),
            "source_inventory_sha256": sha(canonical(tree_inventory(source))),
            "tests": 7,
            "failures": 0,
            "errors": 0,
            "skips": 3,
            "skip_inventory": skips,
            "junit_sha256": sha(b'<testsuite tests="7"/>'),
            "full_log_sha256": sha(b"7 passed\n"),
            "junit_hex": b'<testsuite tests="7"/>'.hex(),
            "full_log_hex": b"7 passed\n".hex(),
        },
    )
    return mechanics, source, state, path


def test_valid_private_qualification_metadata_is_accepted_without_model_disclosure(runner):
    mechanics, source, state, _ = qualification(runner)
    result = mechanics._test(source, None, "qualification")
    assert result["status"] == "passed" and result["case_count"] == 7
    assert set(result) == {
        "passed",
        "status",
        "receipt_sha256",
        "source_sha256",
        "case_count",
        "diagnostic_code",
    }
    assert set(state["stdout"]) == {"schema", "passed", "case_count", "witness_sha256"}
    assert "private" not in result and "skip_inventory" not in result


def test_private_concrete_test_failure_is_not_an_operational_error(runner):
    mechanics, source, state, _ = qualification(runner)
    state["stdout"]["passed"] = False
    state["private"]["failures"] = 2
    state["exit_code"] = 1
    result = mechanics._test(source, None, "qualification")
    assert result["status"] == "failed" and result["case_count"] == 7


def test_duplicate_approved_skip_pairs_may_describe_distinct_tests(runner):
    mechanics, source, state, _ = qualification(runner)
    state["private"]["skip_inventory"].append(dict(state["private"]["skip_inventory"][0]))
    state["private"]["skips"] += 1
    # Manifest permits the pair; repeated typed skips do not become new authority.
    assert mechanics._test(source, None, "qualification")["status"] == "passed"


@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize(
    "mutation",
    [
        "missing",
        "invalid_json",
        "array",
        "extra",
        "duplicate_key",
        "extra_json",
        "manifest_digest",
        "input_digest",
        "source_digest",
        "junit_digest",
        "log_digest",
        "boolean_count",
        "floating_count",
        "negative_count",
        "count_mismatch",
        "too_few",
        "errors",
        "skip_count",
        "unapproved_skip",
        "skip_shape",
        "failures_conflict",
        "junit_hex",
        "log_hex",
        "artifact_hash",
        "oversized_junit",
        "oversized_log",
        "hex_whitespace",
    ],
)
def test_alternate_private_metadata_refuses_qualification(runner, exit_code, mutation):
    mechanics, source, state, _ = qualification(runner)
    state["exit_code"] = exit_code
    state["stdout"]["passed"] = exit_code == 0
    state["private"]["failures"] = 0 if exit_code == 0 else 1
    private = state["private"]
    if mutation == "missing":
        state["stderr_raw"] = b""
    if mutation == "invalid_json":
        state["stderr_raw"] = b"{"
    if mutation == "array":
        state["stderr_raw"] = b"[]\n"
    if mutation == "extra":
        private["test_prose"] = "fixture-private-text"
    if mutation == "duplicate_key":
        state["stderr_raw"] = canonical(private)[:-1] + b',"tests":7}\n'
    if mutation == "extra_json":
        state["stderr_raw"] = canonical(private) + b"\n{}\n"
    if mutation == "manifest_digest":
        private["manifest_sha256"] = "9" * 64
    if mutation == "input_digest":
        private["input_manifest_sha256"] = "9" * 64
    if mutation == "source_digest":
        private["source_inventory_sha256"] = "9" * 64
    if mutation == "junit_digest":
        private["junit_sha256"] = "not-a-digest"
    if mutation == "log_digest":
        private["full_log_sha256"] = "sha256:" + "2" * 64
    if mutation == "boolean_count":
        private["tests"] = True
    if mutation == "floating_count":
        private["tests"] = 7.0
    if mutation == "negative_count":
        private["skips"] = -1
    if mutation == "count_mismatch":
        private["tests"] = 8
    if mutation == "too_few":
        private["tests"] = state["stdout"]["case_count"] = 3
    if mutation == "errors":
        private["errors"] = 1
    if mutation == "skip_count":
        private["skips"] = 0
    if mutation == "unapproved_skip":
        private["skip_inventory"][0] = {"module": "tests/other.py", "reason_sha256": "c" * 64}
    if mutation == "skip_shape":
        private["skip_inventory"][0]["reason"] = "fixture-prose"
    if mutation == "failures_conflict":
        private["failures"] = 1 if exit_code == 0 else 0
    if mutation == "junit_hex":
        private["junit_hex"] = "not-hex"
    if mutation == "log_hex":
        private["full_log_hex"] = "f"
    if mutation == "artifact_hash":
        private["junit_sha256"] = "9" * 64
    if mutation == "oversized_junit":
        raw = b"x" * (200 * 1024 + 1)
        private["junit_hex"], private["junit_sha256"] = raw.hex(), sha(raw)
    if mutation == "oversized_log":
        raw = b"x" * (200 * 1024 + 1)
        private["full_log_hex"], private["full_log_sha256"] = raw.hex(), sha(raw)
    if mutation == "hex_whitespace":
        private["junit_hex"] = "20 " + private["junit_hex"]
    result = mechanics._test(source, None, "qualification")
    assert result["status"] == "indeterminate" and result["case_count"] == 0


def test_early_operational_failure_needs_no_pytest_metadata(runner):
    mechanics, source, state, _ = qualification(runner)
    state.pop("private")
    state.update(
        exit_code=2,
        stdout={
            "schema": "marginalia.remediation-runner-error/v1",
            "code": "frozen_suite_or_runner_failure",
            "stage": "input",
            "execution_terminal": True,
        },
    )
    result = mechanics._test(source, None, "qualification")
    assert result["status"] == "indeterminate" and result["case_count"] == 0


def test_witness_still_refuses_any_private_stderr(runner):
    mechanics, source, state = runner
    state["stderr_raw"] = b'{"schema":"fixture-private"}\n'
    assert mechanics._test(source, None, "witness")["status"] == "indeterminate"


def test_qualification_metadata_reopen_is_exact_and_read_only(runner):
    mechanics, source, state, _ = qualification(runner)
    original = mechanics._test(source, None, "qualification")
    recovered = mechanics._test(source, None, "qualification", inspect_only=True)
    assert original["status"] == "passed" and original == recovered
    assert [kind for kind, _ in state["calls"]] == ["run", "inspect"]


@pytest.mark.parametrize(
    "mutation", ["pin", "accepted", "revision", "image", "minimum", "unknown_field"]
)
def test_operator_frozen_manifest_must_remain_exact_and_valid(runner, mutation):
    mechanics, source, state, path = qualification(runner)
    if mutation == "pin":
        mechanics.profile["suite_profiles"]["qualification"]["manifest_sha256"] = (
            "sha256:" + "9" * 64
        )
    else:
        manifest = json.loads(path.read_bytes())
        if mutation == "accepted":
            manifest["accepted"] = False
        if mutation == "revision":
            manifest["source_revision"] = "retired-reference"
        if mutation == "image":
            manifest["image_digest"] = "sha256:" + "9" * 64
        if mutation == "minimum":
            manifest["minimum_collected_tests"] = True
        if mutation == "unknown_field":
            manifest["extra"] = "unknown"
        path.write_bytes(canonical(manifest) + b"\n")
        mechanics.profile["suite_profiles"]["qualification"]["manifest_sha256"] = "sha256:" + sha(
            path.read_bytes()
        )
    with pytest.raises(ControllerRefusal):
        mechanics._test(source, None, "qualification")


@pytest.mark.parametrize(
    "mutation",
    [
        "unlisted_helper",
        "mode",
        "omitted_source",
        "changed_dependency",
        "extra_dependency",
        "unprotected_suite",
        "reference_link",
        "reference_hardlink",
    ],
)
def test_full_protected_reference_and_dependencies_are_bound(runner, mutation):
    mechanics, source, state, path = qualification(runner)
    reference = mechanics.runner / "reference"
    manifest = json.loads(path.read_bytes())
    if mutation == "unlisted_helper":
        (reference / "tests/import_helper.py").write_text("helper = True\n")
    if mutation == "mode":
        (reference / "tests/test_known.py").chmod(0o755)
    if mutation == "omitted_source":
        manifest["source_dependency_list"] = [{"path": "src/absent.py", "sha256": "c" * 64}]
    if mutation == "changed_dependency":
        manifest["source_dependency_list"][0]["sha256"] = "c" * 64
    if mutation == "extra_dependency":
        manifest["source_dependency_list"].append({"path": "src/absent.py", "sha256": "c" * 64})
    if mutation == "unprotected_suite":
        manifest["suites"]["baseline"] = ["tests/test_absent.py"]
    if mutation == "reference_link":
        (reference / "tests/import_helper.py").symlink_to(reference / "tests/test_known.py")
    if mutation == "reference_hardlink":
        import os

        os.link(reference / "tests/test_known.py", reference / "tests/import_helper.py")
    path.write_bytes(canonical(manifest) + b"\n")
    mechanics.profile["suite_profiles"]["qualification"]["manifest_sha256"] = "sha256:" + sha(
        path.read_bytes()
    )
    with pytest.raises(ControllerRefusal):
        mechanics._test(source, None, "qualification")
    assert state["calls"] == []  # Refuse before any sandbox effect.


@pytest.mark.parametrize("mutation", ["unlisted_pyc", "cached_link"])
def test_unlisted_bytecode_cache_cannot_change_protected_reference(runner, mutation):
    mechanics, source, state, _ = qualification(runner)
    reference = mechanics.runner / "reference"
    cache = reference / "src/__pycache__"
    cache.mkdir()
    if mutation == "unlisted_pyc":
        (cache / "code.pyc").write_bytes(b"unbound compilation cache")
    if mutation == "cached_link":
        (cache / "link.pyc").symlink_to(reference / "src/code.py")
    with pytest.raises(ControllerRefusal):
        mechanics._test(source, None, "qualification")
    assert state["calls"] == []


def test_private_full_artifacts_survive_in_retained_output_custody(runner):
    mechanics, source, state, _ = qualification(runner)
    result = mechanics._test(source, None, "qualification")
    assert result["status"] == "passed"
    identity = state["calls"][0][1]
    retained = json.loads((mechanics.root / "sandbox" / identity / "output.json").read_bytes())
    private = json.loads(bytes.fromhex(retained["stderr_hex"]))
    assert bytes.fromhex(private["junit_hex"]) == b'<testsuite tests="7"/>'
    assert bytes.fromhex(private["full_log_hex"]) == b"7 passed\n"
    assert "junit_hex" not in result and "full_log_hex" not in result
