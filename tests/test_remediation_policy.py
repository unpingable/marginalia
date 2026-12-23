import copy
import json
import os
import shutil

import pytest

from gov_webui.remediation_policy import (
    RemediationPolicy,
    RemediationPolicyError,
    canonical,
    content_digest,
    function_span,
    safe_projection,
)
from gov_webui.remediation_witness import canonical_reproducer


HASH = "a" * 64


@pytest.fixture
def policy_fixture(tmp_path):
    baseline = tmp_path / "baseline"
    reference = tmp_path / "reference"
    candidate = tmp_path / "candidate"
    for root in (baseline, reference, candidate):
        root.mkdir()
    ref = b"PREFIX = 'fixed'\n\ndef parse(value):\n    return value\n\nSUFFIX = 'fixed'\n"
    broken = ref.replace(b"return value", b"return None")
    for root, source in [(baseline, broken), (reference, ref), (candidate, ref)]:
        (root / "parser.py").write_bytes(source)
        (root / "parser.py").chmod(0o644)
        (root / "frozen.py").write_bytes(b"raise RuntimeError('never import candidate code')\n")
        (root / "frozen.py").chmod(0o644)
    witnesses = candidate / "tests/remediation_witness"
    witnesses.mkdir(parents=True)
    (witnesses / "case.json").write_bytes(canonical_reproducer())
    (witnesses / "case.json").chmod(0o644)
    d = {
        "schema": "marginalia.remediation-policy/v1",
        "policy_id": "operator-fixed",
        "repository": {
            "path": str(baseline),
            "baseline_revision": "b" * 40,
            "baseline_image": "sha256:" + HASH,
        },
        "reference": {"path": str(reference), "revision": "c" * 40},
        "source_inventory": [
            {"path": p.name, "sha256": content_digest(p.read_bytes()), "mode": "0644"}
            for p in sorted(baseline.iterdir())
        ],
        "public_files": ["parser.py"],
        "repair": {
            "file": "parser.py",
            "symbol": "parse",
            "reference_source_sha256": content_digest(ref),
            "reference_function_sha256": content_digest(function_span(ref, "parse")[2]),
        },
        "controllers": {
            k: HASH
            for k in ("agent", "reproduce", "qualify", "build", "deploy", "verify", "rollback")
        },
        "target": {
            "id": "isolated-fixture",
            "services": ["app", "worker"],
            "predecessor_image": "sha256:" + HASH,
            "profile_sha256": HASH,
        },
        "suites": [{"id": "frozen", "runner_sha256": HASH, "image_digest": "sha256:" + HASH}],
        "model_route": {
            "context_id": "remediation-only",
            "session_namespace": "incident-job",
            "model_alias": "glm",
            "provider_id": "openrouter",
            "model_id": "z-ai/glm-5.3",
            "endpoint_base_url": "https://openrouter.ai/api/v1",
        },
        "budgets": {
            k: v
            for k, v in zip(
                [
                    "max_attempts",
                    "max_actions",
                    "max_model_calls",
                    "max_tokens",
                    "max_runtime_seconds",
                    "max_incident_bytes",
                    "max_event_bytes",
                    "max_source_bytes",
                    "max_patch_bytes",
                    "max_witness_bytes",
                    "max_storage_bytes",
                    "lease_seconds",
                ],
                [3, 64, 8, 16000, 300, 64000, 64000, 100000, 10000, 16384, 2000000, 60],
                strict=True,
            )
        },
        "witness_directory": "tests/remediation_witness",
        "max_witness_files": 4,
    }
    return d, baseline, candidate, reference


def test_exact_known_restoration_and_closed_witness_without_import(policy_fixture):
    d, baseline, candidate, reference = policy_fixture
    policy = RemediationPolicy.from_bytes(canonical(d))
    assert policy.validate_current()["policy_digest"] == policy.digest
    result = policy.verify_candidate(candidate)
    assert result["reference_function_digest"] == d["repair"]["reference_function_sha256"]
    assert len(result["inventory"]) == 2 and len(result["witnesses"]) == 1
    view = policy.data
    view["target"]["id"] = "different"
    assert policy.data["target"]["id"] == "isolated-fixture"
    assert policy.digest == content_digest(canonical(d))
    # Reference/candidate code includes top-level raise and is never executed.
    assert (candidate / "frozen.py").exists()


@pytest.mark.parametrize(
    "variant",
    [
        "outside_function",
        "different_function",
        "protected_file",
        "mode",
        "new_source",
        "no_witness",
        "witness_python",
        "witness_unknown_field",
        "symlink",
        "hardlink",
        "directory_symlink",
        "baseline_changed",
        "reference_changed",
    ],
)
def test_candidate_negative_boundary_cases(policy_fixture, variant, tmp_path):
    d, baseline, candidate, reference = policy_fixture
    policy = RemediationPolicy.from_bytes(canonical(d))
    if variant == "outside_function":
        p = candidate / "parser.py"
        p.write_bytes(p.read_bytes().replace(b"PREFIX = 'fixed'", b"PREFIX = 'changed'"))
    elif variant == "different_function":
        p = candidate / "parser.py"
        p.write_bytes(p.read_bytes().replace(b"return value", b"return str(value)"))
    elif variant == "protected_file":
        (candidate / "frozen.py").write_text("# weakened frozen file\n")
    elif variant == "mode":
        (candidate / "parser.py").chmod(0o755)
    elif variant == "new_source":
        (candidate / "new.py").write_text("pass\n")
    elif variant == "no_witness":
        (candidate / "tests/remediation_witness/case.json").unlink()
    elif variant == "witness_python":
        (candidate / "tests/remediation_witness/new.py").write_text("pass\n")
    elif variant == "witness_unknown_field":
        p = candidate / "tests/remediation_witness/case.json"
        v = json.loads(p.read_bytes())
        v["command"] = "arbitrary"
        p.write_bytes(canonical(v))
    elif variant == "symlink":
        p = candidate / "parser.py"
        p.unlink()
        p.symlink_to(reference / "parser.py")
    elif variant == "hardlink":
        os.link(candidate / "parser.py", tmp_path / "second-name.py")
    elif variant == "directory_symlink":
        (candidate / "other").symlink_to(reference, target_is_directory=True)
    elif variant == "baseline_changed":
        (baseline / "parser.py").write_bytes((reference / "parser.py").read_bytes())
    elif variant == "reference_changed":
        (reference / "parser.py").write_text("def parse(x):\n    return x\n")
    with pytest.raises(RemediationPolicyError):
        policy.verify_candidate(candidate)


def test_policy_installation_is_separate_owner_only_and_not_candidate_selected(
    policy_fixture, tmp_path
):
    d, baseline, candidate, reference = policy_fixture
    path = tmp_path / "installed-policy.json"
    path.write_bytes(canonical(d))
    path.chmod(0o600)
    policy = RemediationPolicy.load(path, candidate_root=candidate)
    assert RemediationPolicy.from_file(path).digest == policy.digest
    (candidate / "policy.json").write_bytes(canonical(d))
    (candidate / "policy.json").chmod(0o600)
    with pytest.raises(RemediationPolicyError):
        RemediationPolicy.load(candidate / "policy.json", candidate_root=candidate)
    path.chmod(0o644)
    with pytest.raises(RemediationPolicyError):
        RemediationPolicy.load(path)
    path.chmod(0o600)
    with pytest.raises(RemediationPolicyError):
        RemediationPolicy.load(path, expected_owner=os.getuid() + 1)
    link = tmp_path / "policy-link.json"
    link.symlink_to(path)
    with pytest.raises((RemediationPolicyError, OSError)):
        RemediationPolicy.load(link)


@pytest.mark.parametrize(
    "mutation",
    [
        "unknown",
        "bool_budget",
        "traversal",
        "duplicate_inventory",
        "unadmitted_public",
        "URL_query",
        "URL_bool",
        "missing_target",
        "duplicate_suite",
        "bad_reference",
        "witness_frozen",
    ],
)
def test_closed_policy_shape_types_and_identities(policy_fixture, mutation):
    d, *_ = policy_fixture
    v = copy.deepcopy(d)
    if mutation == "unknown":
        v["incident_selected_command"] = "anything"
    elif mutation == "bool_budget":
        v["budgets"]["max_attempts"] = True
    elif mutation == "traversal":
        v["source_inventory"][0]["path"] = "../other.py"
    elif mutation == "duplicate_inventory":
        v["source_inventory"].append(v["source_inventory"][0])
    elif mutation == "unadmitted_public":
        v["public_files"].append("private.txt")
    elif mutation == "URL_query":
        v["model_route"]["endpoint_base_url"] += "?credential=private"
    elif mutation == "URL_bool":
        v["model_route"]["endpoint_base_url"] = True
    elif mutation == "missing_target":
        del v["target"]["profile_sha256"]
    elif mutation == "duplicate_suite":
        v["suites"].append(v["suites"][0])
    elif mutation == "bad_reference":
        v["reference"]["revision"] = "main"
    elif mutation == "witness_frozen":
        v["witness_directory"] = "parser.py"
    with pytest.raises(RemediationPolicyError):
        RemediationPolicy.from_bytes(canonical(v))


def test_duplicate_keys_nonfinite_and_multiple_JSON_refuse(policy_fixture):
    d, *_ = policy_fixture
    raw = canonical(d)
    for invalid in (b'{"schema":1,"schema":2}', raw + raw, b'{"value":NaN}'):
        with pytest.raises(RemediationPolicyError):
            RemediationPolicy.from_bytes(invalid)


def test_safe_projection_retains_exposed_metadata_without_narrative_or_guessing():
    raw = {
        "incident_id": "incident-1",
        "project_id": "project-1",
        "testimony": {"text": "private note"},
        "envelope_sha256": HASH,
        "source": {
            "occurrence_id": "gen-1",
            "session_id": "session-1",
            "created_at": "2026-10-04T07:00:00+00:00",
            "status": "UNKNOWN",
            "expected_revision": 2,
            "messages": ["private story"],
            "error": "private raw error",
            "provider_diagnostics": {
                "configured_provider_id": "openrouter",
                "configured_model_id": "z-ai/glm-5.3",
                "configured_model_alias": "glm",
                "endpoint_base_url": "https://openrouter.ai/api/v1",
                "observed_at": "2026-10-04T07:00:01Z",
                "http_status": 429,
                "provider_error_id": "err-1",
                "provider_request_ids": {
                    "x-request-id": "req-1",
                    "authorization": "private credential",
                },
                "raw_body": "private response",
                "protocol": "openai-compatible",
            },
        },
    }
    projected = safe_projection(raw)
    text = canonical(projected)
    assert b"private" not in text
    assert projected["provider_diagnostics"]["http_status"] == 429
    assert projected["provider_diagnostics"]["provider_request_ids"] == {"x-request-id": "req-1"}
    assert projected["provider_diagnostics"]["observed_at"] == "2026-10-04T07:00:01Z"
    raw["source"]["provider_diagnostics"] = {
        "http_status": True,
        "endpoint_base_url": "https://u:p@example/a?key=x",
    }
    projected = safe_projection(raw)
    assert projected["provider_diagnostics"]["http_status"] is None
    assert projected["provider_diagnostics"]["endpoint_base_url"] is None
    assert projected["provider_diagnostics"]["configured_model_id"] is None
    assert projected["provider_diagnostics"]["provider_error_id"] is None


def test_decorated_unicode_qualified_function_span_is_nonexecuting():
    raw = 'PREFIX="é"\nclass C:\n    @decorator\n    def parse(self, x):\n        return x\nSUFFIX=1\n'.encode()
    start, end, selected = function_span(raw, "C.parse")
    assert selected == b"    @decorator\n    def parse(self, x):\n        return x\n"
    assert raw[:start].endswith(b"class C:\n") and raw[end:] == b"SUFFIX=1\n"
    with pytest.raises(RemediationPolicyError):
        function_span(b"def parse(x): pass\ndef parse(x): pass\n", "parse")


def test_safe_projection_omits_recognized_credential_marker_without_mutating_evidence():
    # Synthetic marker only: neither a credential nor an assertion that all
    # opaque identifiers can be classified from their spelling.
    marker = "sk-unit-fixture-not-a-credential-000000000000"
    raw = {
        "incident_id": "incident-1",
        "project_id": "project-1",
        "source": {
            "occurrence_id": "gen-1",
            "session_id": "session-1",
            "provider_diagnostics": {
                "provider_error_id": marker,
                "provider_error_request_id": marker,
                "provider_response_id": marker,
                "provider_request_ids": {
                    "x-request-id": marker,
                    "x-openrouter-request-id": "request-normal-1",
                },
            },
        },
    }
    original = canonical(raw)
    diagnostics = safe_projection(raw)["provider_diagnostics"]
    assert canonical(raw) == original
    assert diagnostics["provider_error_id"] is None
    assert diagnostics["provider_error_request_id"] is None
    assert diagnostics["provider_response_id"] is None
    assert diagnostics["provider_request_ids"]["x-request-id"] is None
    assert diagnostics["provider_request_ids"]["x-openrouter-request-id"] == "request-normal-1"
