# SPDX-License-Identifier: Apache-2.0
"""Report intake without repair policy, provider access, or execution authority.

The installed service mounts only enrolled reports (read-only), its configuration
(read-only), and separate status directories (writable). It does not import the
repair driver or create native jobs. Status is a projection, never admission.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "marginalia.remediation-intake/v1"
STATUS_SCHEMA = "marginalia.incident-intake-status/v1"
REPAIR_STATUS_SCHEMA = "marginalia.incident-repair-status/v1"
DISABLED_MESSAGE = "Your report has been saved for review. Automatic repair is not enabled."
ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,159}$")


def read_bounded(path: Path, limit: int = 64_000, *, owner_mode: int | None = None) -> bytes:
    """Read an ordinary bounded file without following pathname substitutions."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("invalid intake path")
    directory = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        if owner_mode is not None:
            flags |= os.O_NOATIME
        fd = os.open(path.name, flags, dir_fd=directory)
        try:
            with os.fdopen(fd, "rb", closefd=False) as handle:
                before = os.fstat(handle.fileno())
                if (
                    not stat.S_ISREG(before.st_mode)
                    or before.st_size > limit
                    or before.st_nlink != 1
                ):
                    raise ValueError("invalid intake file")
                if owner_mode is not None and (
                    before.st_uid != os.getuid() or stat.S_IMODE(before.st_mode) != owner_mode
                ):
                    raise ValueError("intake file ownership or mode differs")
                raw = handle.read(limit + 1)
                after = os.fstat(handle.fileno())
            current = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            identity = lambda s: (
                s.st_dev,
                s.st_ino,
                s.st_mode,
                s.st_uid,
                s.st_nlink,
                s.st_size,
                s.st_mtime_ns,
                s.st_ctime_ns,
            )
            if (
                len(raw) > limit
                or identity(before) != identity(after)
                or identity(before) != identity(current)
            ):
                raise ValueError("intake file changed during read")
            return raw
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def read_report(path: Path, project_id: str) -> tuple[dict, str]:
    raw = read_bounded(path)
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("invalid report")
    expected = value.get("envelope_sha256")
    original = {k: v for k, v in value.items() if k != "envelope_sha256"}
    encoded = json.dumps(
        original, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    source = value.get("source", {})
    if (
        value.get("schema") != "marginalia.incident/v1"
        or value.get("project_id") != project_id
        or value.get("incident_id") != path.stem
        or not re.fullmatch(r"incident-[0-9a-f]{32}", path.stem)
        or expected != hashlib.sha256(encoded).hexdigest()
        or not isinstance(source, dict)
        or any(
            not isinstance(source.get(k), str) or not ID.fullmatch(source[k])
            for k in ("session_id", "occurrence_id")
        )
    ):
        raise ValueError("report identity or hash differs")
    return value, hashlib.sha256(raw).hexdigest()


def public_state(terminal: str | None, action: str | None = None) -> str:
    """Human labels: only verified repair is Fixed; rollback is not repair."""
    if terminal == "REPAIRED_AND_VERIFIED":
        return "fixed"
    if terminal == "NOT_REPRODUCED":
        return "couldnt_reproduce"
    if terminal not in (None, "OPEN", "ACTIVE"):
        return "needs_review"
    if action == "verify":
        return "verifying"
    if action == "rollback":
        return "needs_review"
    if action in {"agent", "qualify", "build", "deploy"}:
        return "repairing"
    if action == "reproduce":
        return "investigating"
    return "reported"


def read_repair_request(root: Path, report: dict, digest: str) -> tuple[dict, str]:
    raw = read_bounded(root / "repair-requests" / (report["incident_id"] + ".json"))
    value = json.loads(raw)
    expected = {
        "schema",
        "incident_id",
        "project_id",
        "session_id",
        "occurrence_id",
        "report_sha256",
        "initiator",
        "requested_at",
        "disposition",
    }
    if (
        not isinstance(value, dict)
        or set(value) != expected
        or value["schema"] != "marginalia.incident-repair-request/v1"
        or value["incident_id"] != report["incident_id"]
        or value["project_id"] != report["project_id"]
        or value["report_sha256"] != digest
        or value["session_id"] != report["source"]["session_id"]
        or value["occurrence_id"] != report["source"]["occurrence_id"]
        or value["initiator"]
        != {"kind": "household_session", "id": value["session_id"], "channel": "household_ui"}
        or value["disposition"] not in {"REQUESTED", "NEEDS_REVIEW_NOT_ENROLLED"}
    ):
        raise ValueError("repair request differs from immutable incident")
    datetime.fromisoformat(value["requested_at"])
    return value, hashlib.sha256(raw).hexdigest()


def repair_status(root: Path, report: dict, digest: str) -> dict | None:
    """Only a saved explicit request can have a repair progress projection."""
    try:
        request, request_digest = read_repair_request(root, report, digest)
    except FileNotFoundError:
        return None
    result = {
        "incident_id": report["incident_id"],
        "status": "needs_review",
        "updated_at": request["requested_at"],
        "repair_requested": True,
        "message": "Your repair request is saved. A governed repair is not enrolled for this incident.",
    }
    if request["disposition"] != "REQUESTED":
        return result
    result.update(
        status="reported", message="Your repair request is saved and awaiting a governed attempt."
    )
    try:
        row = json.loads(
            read_bounded(root / "status" / ("repair-" + report["incident_id"] + ".json"))
        )
    except FileNotFoundError:
        return result
    terminals = {
        "OPEN",
        "REPAIRED_AND_VERIFIED",
        "REPAIR_FAILED",
        "DEPLOYMENT_FAILED_ROLLED_BACK",
        "NOT_REPRODUCED",
        "EXTERNAL_FAILURE",
        "EXPECTED_BEHAVIOR",
        "HUMAN_REVIEW_REQUIRED",
        "INDETERMINATE",
        "RECONCILIATION_REQUIRED",
    }
    if (
        not isinstance(row, dict)
        or set(row)
        != {
            "schema",
            "incident_id",
            "project_id",
            "report_sha256",
            "request_sha256",
            "terminal",
            "action",
            "updated_at",
        }
        or row["schema"] != REPAIR_STATUS_SCHEMA
        or row["incident_id"] != report["incident_id"]
        or row["project_id"] != report["project_id"]
        or row["report_sha256"] != digest
        or row["request_sha256"] != request_digest
        or row["terminal"] not in terminals
        or row["action"]
        not in {None, "reproduce", "agent", "qualify", "build", "deploy", "verify", "rollback"}
    ):
        raise ValueError("repair status differs")
    datetime.fromisoformat(row["updated_at"])
    label = public_state(row["terminal"], row["action"])
    messages = {
        "reported": "Your repair request is saved and awaiting a governed attempt.",
        "investigating": "Your reported failure is being investigated.",
        "repairing": "A repair is being prepared and checked.",
        "verifying": "The repair is being verified.",
        "fixed": "The repair was verified.",
        "couldnt_reproduce": "The reported failure could not be reproduced.",
        "needs_review": "The repair attempt needs review. Your report is saved.",
    }
    result.update(status=label, updated_at=row["updated_at"], message=messages[label])
    return result


def report_status(root: Path, project_id: str, session_id: str, occurrence_id: str) -> dict:
    """Read-only public projection. Never opens the remediation database."""
    for value in (project_id, session_id, occurrence_id):
        if not isinstance(value, str) or not ID.fullmatch(value):
            raise ValueError("invalid report identity")
    reports = root / "reports"
    matches = []
    if reports.exists():
        for index, path in enumerate(reports.iterdir()):
            if index >= 1024:
                raise ValueError("report lookup requires operator review")
            if not re.fullmatch(r"incident-[0-9a-f]{32}\.json", path.name):
                continue
            report, digest = read_report(path, project_id)
            source = report["source"]
            if source["session_id"] == session_id and source["occurrence_id"] == occurrence_id:
                matches.append((report, digest))
    if not matches:
        return {"incident_id": None, "status": None, "updated_at": None, "message": ""}
    report, digest = min(
        matches,
        key=lambda item: (
            not (root / "repair-requests" / (item[0]["incident_id"] + ".json")).exists(),
            item[0]["created_at"],
            item[0]["incident_id"],
        ),
    )
    result = {
        "incident_id": report["incident_id"],
        "status": "reported",
        "updated_at": report["created_at"],
        "message": "Your report has been saved.",
    }
    try:
        repair = repair_status(root, report, digest)
        if repair is not None:
            return repair
    except (OSError, ValueError, TypeError, KeyError):
        return {
            **result,
            "status": "needs_review",
            "repair_requested": True,
            "message": "Your report is saved. The repair request needs review.",
        }
    try:
        projection = json.loads(read_bounded(root / "status" / (report["incident_id"] + ".json")))
        expected = {
            "schema",
            "incident_id",
            "project_id",
            "report_sha256",
            "status",
            "reason",
            "updated_at",
        }
        if (
            set(projection) != expected
            or projection["schema"] != STATUS_SCHEMA
            or projection["incident_id"] != report["incident_id"]
            or projection["project_id"] != project_id
            or projection["report_sha256"] != digest
            or projection["status"] != "needs_review"
            or projection["reason"] != "automatic_repair_disabled"
            or not isinstance(projection["updated_at"], str)
        ):
            raise ValueError("intake status differs")
        datetime.fromisoformat(projection["updated_at"])
        result.update(
            status="needs_review", updated_at=projection["updated_at"], message=DISABLED_MESSAGE
        )
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, KeyError):
        result["message"] = "Your report is saved. Its latest status is unavailable."
    return result


from gov_webui.writer_placement import reject_captured_paths
from gov_webui.writer_lock import WriterLockRequired
from gov_webui.provisioning_custody import OutputCustody, OwnedEntry
from gov_webui.remediation_controllers import (
    ControllerRefusal,
    _fact_metadata_matches,
    _fact_signature,
    _check_fact_stage,
    _publish_fact,
)


class _StatusCustody(OutputCustody):
    """Existing provisioned directories only; no mkdir or mode repair."""

    def check(self):
        super().check()
        if self.directory in self._fds:
            metadata = os.fstat(self._fds[self.directory])
            if metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
                raise WriterLockRequired("status directory ownership or mode differs")

    def _directory(self, path):
        if path not in self._fds:
            self.check()
            if path == path.parent:
                descriptor = os.open(
                    path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
                )
            else:
                parent = self._directory(path.parent)
                self.check()
                descriptor = os.open(
                    path.name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
                    dir_fd=parent,
                )
            self._fds[path] = descriptor
        self.check()
        return self._fds[path]


def _validate_status(row, expected):
    if (
        not isinstance(row, dict)
        or {k: v for k, v in row.items() if k != "updated_at"} != expected
        or not isinstance(row.get("updated_at"), str)
    ):
        raise ValueError("existing intake status differs")
    datetime.fromisoformat(row["updated_at"])
    return row


def _existing_status(custody, path, parent, expected):
    custody.check()
    try:
        observed = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not _fact_metadata_matches(observed, 0o600, 1) or observed.st_size > 64_000:
        raise ValueError("invalid existing intake status")
    descriptor = os.open(
        path.name,
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOATIME,
        dir_fd=parent,
    )
    try:
        opened = os.fstat(descriptor)
        if _fact_signature(observed) != _fact_signature(opened):
            raise WriterLockRequired("status identity changed during open")
        raw = os.pread(descriptor, 64_001, 0)
        if len(raw) != opened.st_size:
            raise WriterLockRequired("status changed during read")
        row = _validate_status(json.loads(raw), expected)
        owned = OwnedEntry(custody._identity(opened), descriptor)
        custody._verify_entry(parent, path.name, owned)
        custody.check()
        os.fsync(descriptor)
        os.fsync(parent)
        custody.check()
        custody._verify_entry(parent, path.name, owned)
        current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if (
            _fact_signature(opened) != _fact_signature(os.fstat(descriptor))
            or _fact_signature(opened) != _fact_signature(current)
            or os.pread(descriptor, 64_001, 0) != raw
        ):
            raise WriterLockRequired("status changed during inspection")
        return row
    finally:
        os.close(descriptor)


def _publish_status(path, expected):
    """Immutable status in an existing external root, including exact retries."""
    reject_captured_paths(path.parent, path)
    with _StatusCustody(path.parent, (path,)) as custody:
        path, parent = custody._parent(path)
        row = _existing_status(custody, path, parent, expected)
        if row is not None:
            return row
        row = {**expected, "updated_at": datetime.now(timezone.utc).isoformat()}
        content = (json.dumps(row, sort_keys=True) + "\n").encode()
        custody.check()
        descriptor = os.open(".", os.O_RDWR | os.O_TMPFILE | os.O_CLOEXEC, 0o600, dir_fd=parent)
        try:
            owned = custody._retain(descriptor)
            with os.fdopen(descriptor, "wb", closefd=False) as handle:
                custody.check()
                os.fchmod(descriptor, 0o600)
                handle.write(content)
                handle.flush()
                os.fsync(descriptor)
            custody.check()
            try:
                _publish_fact(custody, path, parent, owned, content, 0o600)
            except FileExistsError:
                winner = _existing_status(custody, path, parent, expected)
                if winner is not None:
                    return winner
                raise
            os.fsync(parent)
            custody.check()
            custody._verify_entry(parent, path.name, owned)
            _check_fact_stage(custody, owned, content, 0o600, 1)
        finally:
            os.close(descriptor)
    return row


class RemediationIntake:
    def __init__(self, configuration: Path):
        self.configuration = configuration
        self.raw = read_bounded(configuration)
        mode = configuration.stat()
        if mode.st_uid != os.getuid() or stat.S_IMODE(mode.st_mode) not in (0o400, 0o600):
            raise ValueError("intake configuration ownership or mode differs")
        self.data = json.loads(self.raw)
        if (
            not isinstance(self.data, dict)
            or set(self.data) != {"schema", "reports", "poll_seconds", "max_reports_per_scan"}
            or self.data["schema"] != SCHEMA
        ):
            raise ValueError("invalid intake-only configuration")
        for key, upper in (("poll_seconds", 300), ("max_reports_per_scan", 1024)):
            if type(self.data[key]) is not int or not 1 <= self.data[key] <= upper:
                raise ValueError("invalid intake bound")
        roots = self.data["reports"]
        if not isinstance(roots, list) or not 1 <= len(roots) <= 64:
            raise ValueError("invalid enrolled reports")
        projects, paths = set(), []
        for root in roots:
            if not isinstance(root, dict) or set(root) != {"project_id", "path", "status_path"}:
                raise ValueError("invalid report root")
            if (
                not isinstance(root["project_id"], str)
                or not ID.fullmatch(root["project_id"])
                or root["project_id"] in projects
            ):
                raise ValueError("duplicate or invalid project")
            projects.add(root["project_id"])
            for key in ("path", "status_path"):
                path = Path(root[key])
                if not path.is_absolute() or ".." in path.parts or path.resolve() != path:
                    raise ValueError("invalid enrolled directory")
                if any(
                    path == p or path.is_relative_to(p) or p.is_relative_to(path) for p in paths
                ):
                    raise ValueError("overlapping intake directories")
                paths.append(path)

    def cycle(self, *, inspect_only: bool = False) -> dict:
        if read_bounded(self.configuration) != self.raw:
            raise ValueError("intake enrollment changed")
        scanned, reports, errors = 0, [], []
        for root in self.data["reports"]:
            directory, output = Path(root["path"]), Path(root["status_path"])
            if not inspect_only:
                reject_captured_paths(output)
            if directory.resolve() != directory or output.resolve() != output:
                raise ValueError("intake directory changed")
            if not directory.exists():
                continue
            paths = []
            for path in directory.iterdir():
                scanned += 1
                if scanned > self.data["max_reports_per_scan"]:
                    raise ValueError("intake scan budget exceeded")
                paths.append(path)
            for path in sorted(paths):
                if not re.fullmatch(r"incident-[0-9a-f]{32}\.json", path.name):
                    continue
                try:
                    report, digest = read_report(path, root["project_id"])
                    target = output / path.name
                    expected = {
                        "schema": STATUS_SCHEMA,
                        "incident_id": report["incident_id"],
                        "project_id": root["project_id"],
                        "report_sha256": digest,
                        "status": public_state("HUMAN_REVIEW_REQUIRED"),
                        "reason": "automatic_repair_disabled",
                    }
                    if inspect_only:
                        try:
                            row = _validate_status(
                                json.loads(read_bounded(target, owner_mode=0o600)), expected
                            )
                        except FileNotFoundError:
                            row = {
                                **expected,
                                "status": "reported",
                                "updated_at": report["created_at"],
                            }
                    else:
                        row = _publish_status(target, expected)
                    reports.append(row)
                except (
                    OSError,
                    ValueError,
                    TypeError,
                    KeyError,
                    WriterLockRequired,
                    ControllerRefusal,
                ):
                    # No raw report contents, exception text, or credentials in logs.
                    errors.append(
                        {
                            "project_id": root["project_id"],
                            "incident_id": path.stem,
                            "reason": "intake_requires_review",
                        }
                    )
        return {
            "schema": SCHEMA,
            "automatic_repair_enabled": False,
            "reports": reports,
            "errors": errors,
        }


def main():
    import argparse
    import time

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("serve", "once", "status"))
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    intake = RemediationIntake(args.config)
    previous = None
    while True:
        result = intake.cycle(inspect_only=args.operation == "status")
        if result != previous:
            print(json.dumps(result, sort_keys=True), flush=True)
            previous = result
        if args.operation != "serve":
            return 0
        time.sleep(intake.data["poll_seconds"])


if __name__ == "__main__":
    raise SystemExit(main())
