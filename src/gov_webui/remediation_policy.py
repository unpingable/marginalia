# SPDX-License-Identifier: Apache-2.0
"""Operator-selected restoration policy and content-free incident projection.

These checks admit one exact known restoration, not arbitrary repair semantics.
The caller is a trusted controller; model output cannot install this policy.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit


class RemediationPolicyError(ValueError):
    pass


def canonical(value: Any) -> bytes:
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise RemediationPolicyError("invalid canonical JSON") from exc


def content_digest(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def strict_json(raw: bytes, maximum: int = 64_000) -> Any:
    if not isinstance(raw, bytes) or len(raw) > maximum:
        raise RemediationPolicyError("JSON exceeds bound")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise RemediationPolicyError("duplicate JSON key")
            result[key] = value
        return result

    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(
                RemediationPolicyError("nonfinite JSON")
            ),
        )
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise RemediationPolicyError("invalid JSON") from exc
    return value


def _fields(value: Any, names: set[str]) -> None:
    if not isinstance(value, dict) or set(value) != names:
        raise RemediationPolicyError("missing or unknown fields")


_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,199}\Z")
_HASH = re.compile(r"(?:sha256:)?[0-9a-f]{64}\Z")
_REV = re.compile(r"[0-9a-f]{40}\Z")


def identity(value: Any) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise RemediationPolicyError("invalid identity")
    return value


def _hash(value: Any) -> str:
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise RemediationPolicyError("invalid SHA256 identity")
    return value


def _relative(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 4096
        or "\\" in value
        or "\x00" in value
    ):
        raise RemediationPolicyError("invalid source path")
    p = PurePosixPath(value)
    if p.is_absolute() or str(p) != value or any(x in (".", "..", ".git") for x in p.parts):
        raise RemediationPolicyError("invalid source path")
    return value


def _number(value: Any, maximum: int = 2**53) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise RemediationPolicyError("invalid positive integer bound")
    return value


def _read(root: Path, relative: str, maximum: int) -> tuple[bytes, str]:
    """Descriptor-relative no-follow reads; never import candidate code."""
    parts = PurePosixPath(_relative(relative)).parts
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
        try:
            before = os.fstat(file_fd)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > maximum:
                raise RemediationPolicyError("source is not a bounded single-link regular file")
            chunks = []
            total = 0
            while True:
                chunk = os.read(file_fd, min(65536, maximum + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > maximum:
                    raise RemediationPolicyError("source exceeds byte bound")
                chunks.append(chunk)
            after = os.fstat(file_fd)
            if (
                before.st_dev,
                before.st_ino,
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
            ) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise RemediationPolicyError("source changed during capture")
            path_stat = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
            if (path_stat.st_dev, path_stat.st_ino) != (after.st_dev, after.st_ino):
                raise RemediationPolicyError("source pathname was replaced")
            return b"".join(chunks), f"{stat.S_IMODE(after.st_mode):04o}"
        finally:
            os.close(file_fd)
    except OSError as exc:
        raise RemediationPolicyError("source capture refused") from exc
    finally:
        os.close(fd)


def function_span(raw: bytes, symbol: str) -> tuple[int, int, bytes]:
    """Full physical function lines, including decorators; syntax parsing only."""
    try:
        tree = ast.parse(raw.decode("utf-8"))
        body = tree.body
        parts = symbol.split(".")
        for index, part in enumerate(parts):
            found = [
                n
                for n in body
                if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                and n.name == part
            ]
            if len(found) != 1:
                raise RemediationPolicyError("enrolled symbol missing or ambiguous")
            node = found[0]
            if index < len(parts) - 1:
                if not isinstance(node, ast.ClassDef):
                    raise RemediationPolicyError("only qualified class functions admitted")
                body = node.body
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            raise RemediationPolicyError("enrolled symbol is not a function")
        start_line = min([node.lineno] + [d.lineno for d in node.decorator_list])
        lines = raw.splitlines(keepends=True)
        start = sum(map(len, lines[: start_line - 1]))
        end = sum(map(len, lines[: node.end_lineno]))
        return start, end, raw[start:end]
    except (SyntaxError, UnicodeError) as exc:
        raise RemediationPolicyError("source syntax invalid") from exc


@dataclass(frozen=True)
class RemediationPolicy:
    # .data returns a copy: callers cannot mutate the installed policy in memory.
    _encoded: bytes
    digest: str

    @property
    def data(self) -> dict:
        return json.loads(self._encoded)

    @classmethod
    def from_bytes(cls, raw: bytes) -> RemediationPolicy:
        d = strict_json(raw, 2_000_000)
        _fields(
            d,
            {
                "schema",
                "policy_id",
                "repository",
                "reference",
                "source_inventory",
                "public_files",
                "repair",
                "controllers",
                "target",
                "suites",
                "model_route",
                "budgets",
                "witness_directory",
                "max_witness_files",
            },
        )
        if d["schema"] != "marginalia.remediation-policy/v1":
            raise RemediationPolicyError("unknown policy schema")
        identity(d["policy_id"])
        for name in ("repository", "reference"):
            _fields(
                d[name],
                {"path", "baseline_revision", "baseline_image"}
                if name == "repository"
                else {"path", "revision"},
            )
            path = d[name]["path"]
            if not isinstance(path, str) or not Path(path).is_absolute() or "\x00" in path:
                raise RemediationPolicyError("operator root must be absolute")
            revision = d[name]["baseline_revision" if name == "repository" else "revision"]
            if not isinstance(revision, str) or not _REV.fullmatch(revision):
                raise RemediationPolicyError("invalid source revision")
        if not d["repository"]["baseline_image"].startswith("sha256:"):
            raise RemediationPolicyError("image requires exact OCI digest")
        _hash(d["repository"]["baseline_image"])
        inventory = d["source_inventory"]
        if not isinstance(inventory, list) or not 1 <= len(inventory) <= 4096:
            raise RemediationPolicyError("invalid source inventory")
        paths = set()
        for entry in inventory:
            _fields(entry, {"path", "sha256", "mode"})
            path = _relative(entry["path"])
            if path in paths or entry["mode"] not in ("0644", "0755"):
                raise RemediationPolicyError("duplicate source or unsupported mode")
            paths.add(path)
            _hash(entry["sha256"])
        public = d["public_files"]
        if (
            not isinstance(public, list)
            or any(not isinstance(x, str) for x in public)
            or len(public) != len(set(public))
            or not set(public) <= paths
        ):
            raise RemediationPolicyError("public files must be enrolled source IDs")
        _fields(
            d["repair"], {"file", "symbol", "reference_source_sha256", "reference_function_sha256"}
        )
        if d["repair"]["file"] not in paths or not d["repair"]["file"].endswith(".py"):
            raise RemediationPolicyError("repair source not enrolled")
        if not isinstance(d["repair"]["symbol"], str) or not re.fullmatch(
            r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", d["repair"]["symbol"], flags=re.ASCII
        ):
            raise RemediationPolicyError("invalid enrolled function")
        _hash(d["repair"]["reference_source_sha256"])
        _hash(d["repair"]["reference_function_sha256"])
        kinds = {"agent", "reproduce", "qualify", "build", "deploy", "verify", "rollback"}
        _fields(d["controllers"], kinds)
        for value in d["controllers"].values():
            _hash(value)
        _fields(d["target"], {"id", "services", "predecessor_image", "profile_sha256"})
        identity(d["target"]["id"])
        services = d["target"]["services"]
        if (
            not isinstance(services, list)
            or not services
            or any(not isinstance(x, str) for x in services)
            or len(services) != len(set(services))
        ):
            raise RemediationPolicyError("invalid fixed service set")
        for value in services:
            identity(value)
        _hash(d["target"]["predecessor_image"])
        _hash(d["target"]["profile_sha256"])
        suites = d["suites"]
        if not isinstance(suites, list) or not suites:
            raise RemediationPolicyError("qualification suites required")
        suite_ids = set()
        for suite in suites:
            _fields(suite, {"id", "runner_sha256", "image_digest"})
            identity(suite["id"])
            if suite["id"] in suite_ids:
                raise RemediationPolicyError("duplicate suite")
            suite_ids.add(suite["id"])
            _hash(suite["runner_sha256"])
            _hash(suite["image_digest"])
        _fields(
            d["model_route"],
            {
                "context_id",
                "session_namespace",
                "model_alias",
                "provider_id",
                "model_id",
                "endpoint_base_url",
            },
        )
        for key, value in d["model_route"].items():
            if key != "endpoint_base_url":
                identity(value)
        if not isinstance(d["model_route"]["endpoint_base_url"], str):
            raise RemediationPolicyError("fixed endpoint must be text")
        try:
            url = urlsplit(d["model_route"]["endpoint_base_url"])
            hostname = url.hostname
        except ValueError as exc:
            raise RemediationPolicyError("invalid fixed endpoint") from exc
        if (
            url.scheme not in ("http", "https")
            or not hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise RemediationPolicyError("fixed model endpoint must not contain private URL fields")
        _fields(
            d["budgets"],
            {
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
            },
        )
        for value in d["budgets"].values():
            _number(value)
        _number(d["budgets"]["max_incident_bytes"], 64_000)
        _number(d["budgets"]["max_event_bytes"], 64_000)
        _relative(d["witness_directory"])
        if any(
            x == d["witness_directory"] or x.startswith(d["witness_directory"] + "/") for x in paths
        ):
            raise RemediationPolicyError("witness directory overlaps frozen inventory")
        _number(d["max_witness_files"], 64)
        encoded = canonical(d)
        return cls(encoded, content_digest(encoded))

    @classmethod
    def load(
        cls, path: Path, candidate_root: Path | None = None, *, expected_owner: int | None = None
    ) -> RemediationPolicy:
        path = Path(path)
        if candidate_root is not None and path.resolve().is_relative_to(
            Path(candidate_root).resolve()
        ):
            raise RemediationPolicyError("policy cannot be installed inside candidate root")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            before = os.fstat(fd)
            owner = os.getuid() if expected_owner is None else expected_owner
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_nlink != 1
                or before.st_uid != owner
                or stat.S_IMODE(before.st_mode) not in (0o400, 0o600)
                or before.st_size > 2_000_000
            ):
                raise RemediationPolicyError("policy ownership/mode/type refused")
            raw = b""
            while len(raw) <= 2_000_000:
                part = os.read(fd, 65536)
                if not part:
                    break
                raw += part
            after = os.fstat(fd)
            fields = (
                "st_dev",
                "st_ino",
                "st_size",
                "st_uid",
                "st_gid",
                "st_mode",
                "st_nlink",
                "st_mtime_ns",
                "st_ctime_ns",
            )
            if any(getattr(before, key) != getattr(after, key) for key in fields) or (
                os.stat(path, follow_symlinks=False).st_ino != after.st_ino
            ):
                raise RemediationPolicyError("policy changed during capture")
            return cls.from_bytes(raw)
        except OSError as exc:
            raise RemediationPolicyError("policy capture refused") from exc
        finally:
            os.close(fd)

    def verify_candidate(self, candidate_root: Path, reference_root: Path | None = None) -> dict:
        d = self.data
        baseline = Path(d["repository"]["path"])
        reference = Path(reference_root or d["reference"]["path"])
        candidate = Path(candidate_root)
        maximum = d["budgets"]["max_source_bytes"]
        repair = d["repair"]
        before = {}
        after = {}
        total = 0
        for entry in d["source_inventory"]:
            path = entry["path"]
            original, mode = _read(baseline, path, maximum)
            altered, newmode = _read(candidate, path, maximum)
            total += len(original) + len(altered)
            if (
                total > 2 * maximum
                or content_digest(original).removeprefix("sha256:")
                != entry["sha256"].removeprefix("sha256:")
                or mode != entry["mode"]
                or newmode != mode
            ):
                raise RemediationPolicyError("source baseline/mode/bound mismatch")
            before[path], after[path] = original, altered
            if path != repair["file"] and original != altered:
                raise RemediationPolicyError("protected source changed")
        reference_bytes, _ = _read(reference, repair["file"], maximum)
        if content_digest(reference_bytes).removeprefix("sha256:") != repair[
            "reference_source_sha256"
        ].removeprefix("sha256:"):
            raise RemediationPolicyError("qualified reference source mismatch")
        _, _, ref_function = function_span(reference_bytes, repair["symbol"])
        if content_digest(ref_function).removeprefix("sha256:") != repair[
            "reference_function_sha256"
        ].removeprefix("sha256:"):
            raise RemediationPolicyError("qualified reference function mismatch")
        start, end, original_function = function_span(before[repair["file"]], repair["symbol"])
        restored = before[repair["file"]][:start] + ref_function + before[repair["file"]][end:]
        if after[repair["file"]] != restored or original_function == ref_function:
            raise RemediationPolicyError(
                "candidate is not the exact nontrivial enrolled restoration"
            )
        inventory = []
        witnesses = []
        witness_total = 0
        expected = set(before)
        for root, directories, files in os.walk(candidate, followlinks=False):
            relroot = Path(root).relative_to(candidate)
            if relroot == Path(".") and ".git" in directories:
                directories.remove(".git")  # Controller owns Git custody separately.
            for dirname in directories:
                if (Path(root) / dirname).is_symlink():
                    raise RemediationPolicyError("source directory symlink refused")
            for filename in files:
                path = (relroot / filename).as_posix()
                if path == ".git":
                    continue  # Fixed trusted worktree metadata, never an agent tool.
                raw, mode = _read(candidate, path, maximum)
                if path in expected:
                    if raw != after[path]:
                        raise RemediationPolicyError("candidate changed during verification")
                    inventory.append({"path": path, "sha256": content_digest(raw), "mode": mode})
                    continue
                if (
                    not path.startswith(d["witness_directory"] + "/")
                    or not path.endswith(".json")
                    or mode != "0644"
                ):
                    raise RemediationPolicyError("unadmitted candidate file")
                witness_total += len(raw)
                if (
                    witness_total > d["budgets"]["max_witness_bytes"]
                    or len(witnesses) >= d["max_witness_files"]
                ):
                    raise RemediationPolicyError("witness bound exceeded")
                # This validator belongs to the trusted installed controller;
                # it parses JSON only. Its evaluate() is sandbox-only and is
                # deliberately never called by policy verification.
                from gov_webui.remediation_witness import validate_witness

                try:
                    validate_witness(raw)
                except (ValueError, RecursionError) as exc:
                    raise RemediationPolicyError("invalid closed parser witness") from exc
                witnesses.append({"path": path, "sha256": content_digest(raw), "mode": mode})
        if {x["path"] for x in inventory} != expected or not witnesses:
            raise RemediationPolicyError("complete candidate inventory and new witness required")
        inventory.sort(key=lambda x: x["path"])
        witnesses.sort(key=lambda x: x["path"])
        return {
            "policy_digest": self.digest,
            "inventory": inventory,
            "witnesses": witnesses,
            "inventory_digest": content_digest(canonical(inventory)),
            "witnesses_digest": content_digest(canonical(witnesses)),
            "repair_file": repair["file"],
            "repair_symbol": repair["symbol"],
            "reference_function_digest": content_digest(ref_function),
        }

    @classmethod
    def from_file(
        cls, path: Path, candidate_root: Path | None = None, *, expected_owner: int | None = None
    ) -> RemediationPolicy:
        return cls.load(path, candidate_root, expected_owner=expected_owner)

    def validate_current(self, *, require_material_change: bool = False) -> dict:
        """Capture pinned local source/reference identity; never inspect live effects."""
        d = self.data
        total = 0
        original_function = None
        for entry in d["source_inventory"]:
            raw, mode = _read(
                Path(d["repository"]["path"]), entry["path"], d["budgets"]["max_source_bytes"]
            )
            total += len(raw)
            if (
                total > d["budgets"]["max_source_bytes"]
                or content_digest(raw).removeprefix("sha256:")
                != entry["sha256"].removeprefix("sha256:")
                or mode != entry["mode"]
            ):
                raise RemediationPolicyError("pinned baseline source changed")
            if entry["path"] == d["repair"]["file"]:
                _, _, original_function = function_span(raw, d["repair"]["symbol"])
        repair = d["repair"]
        raw, _ = _read(
            Path(d["reference"]["path"]), repair["file"], d["budgets"]["max_source_bytes"]
        )
        _, _, function = function_span(raw, repair["symbol"])
        if content_digest(raw).removeprefix("sha256:") != repair[
            "reference_source_sha256"
        ].removeprefix("sha256:") or content_digest(function).removeprefix("sha256:") != repair[
            "reference_function_sha256"
        ].removeprefix("sha256:"):
            raise RemediationPolicyError("qualified reference changed")
        if require_material_change and original_function == function:
            raise RemediationPolicyError("nothing eligible to restore")
        return {
            "policy_digest": self.digest,
            "baseline_revision": d["repository"]["baseline_revision"],
            "reference_revision": d["reference"]["revision"],
            "inventory_digest": content_digest(canonical(d["source_inventory"])),
        }

    def safe_projection(self, envelope: dict) -> dict:
        return safe_projection(envelope)


def safe_projection(envelope: dict) -> dict:
    """Only typed, bounded metadata; missing values stay null, never guessed."""
    if not isinstance(envelope, dict):
        raise RemediationPolicyError("incident must be an object")
    source = envelope.get("source") if isinstance(envelope.get("source"), dict) else {}

    def id_or_null(value):
        # Preserve the private report exactly; this separate agent projection
        # omits a recognized API credential marker. Opaque IDs otherwise remain
        # typed metadata, with no claim that their spelling proves secrecy.
        return (
            value
            if (
                isinstance(value, str)
                and _ID.fullmatch(value)
                and not value.lower().startswith("sk-")
            )
            else None
        )

    def hash_or_null(value):
        return value if isinstance(value, str) and _HASH.fullmatch(value) else None

    def time_or_null(value):
        if not isinstance(value, str) or len(value) > 40:
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return (
                value
                if parsed.utcoffset() is not None and parsed.utcoffset().total_seconds() == 0
                else None
            )
        except ValueError:
            return None

    p = source.get("provider_diagnostics")
    p = p if isinstance(p, dict) else {}
    diagnostics = {
        key: id_or_null(p.get(key))
        for key in (
            "configured_provider_id",
            "configured_model_id",
            "configured_model_alias",
            "protocol",
            "provider_error_id",
            "provider_error_request_id",
            "provider_response_id",
        )
    }
    diagnostics.update(
        {key: hash_or_null(p.get(key)) for key in ("provider_dispatch", "provider_event_digest")}
    )
    diagnostics["observed_at"] = time_or_null(p.get("observed_at"))
    status = p.get("http_status")
    diagnostics["http_status"] = status if type(status) is int and 0 <= status <= 65535 else None
    code = p.get("upstream_error_code")
    diagnostics["upstream_error_code"] = code if type(code) is int else id_or_null(code)
    ids = p.get("provider_request_ids")
    headers = {
        "x-request-id",
        "request-id",
        "openai-request-id",
        "x-openrouter-request-id",
        "x-amzn-requestid",
        "cf-ray",
        "x-correlation-id",
    }
    diagnostics["provider_request_ids"] = (
        {k: id_or_null(v) for k, v in ids.items() if k in headers} if isinstance(ids, dict) else {}
    )
    endpoint = p.get("endpoint_base_url")
    try:
        u = urlsplit(endpoint) if isinstance(endpoint, str) and len(endpoint) <= 300 else None
        diagnostics["endpoint_base_url"] = (
            endpoint
            if u
            and u.scheme in ("http", "https")
            and u.hostname
            and not (u.username or u.password or u.query or u.fragment)
            else None
        )
    except ValueError:
        diagnostics["endpoint_base_url"] = None
    revision = source.get("expected_revision")
    return {
        "schema": "marginalia.remediation-projection/v1",
        "incident_id": id_or_null(envelope.get("incident_id")),
        "envelope_sha256": hash_or_null(envelope.get("envelope_sha256")),
        "project_id": id_or_null(envelope.get("project_id")),
        "occurrence_id": id_or_null(source.get("occurrence_id")),
        "session_id": id_or_null(source.get("session_id")),
        "created_at": time_or_null(source.get("created_at")),
        "expected_revision": revision if type(revision) is int and revision >= 0 else None,
        "status": source.get("status")
        if source.get("status") in ("failed", "unknown", "FAILED", "UNKNOWN")
        else None,
        "source_fingerprints": {
            k: hash_or_null(source.get(k))
            for k in ("canon_fingerprint", "guidance_fingerprint", "request_digest")
        },
        "provider_diagnostics": diagnostics,
        "authority": {
            "evidence_only": True,
            "policy_selected_by_incident": False,
            "household_content_disclosed": False,
        },
    }
