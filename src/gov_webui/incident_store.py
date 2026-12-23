# SPDX-License-Identifier: Apache-2.0
"""Immutable, project-scoped diagnostic evidence; reporting grants no authority."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from gov_webui.writer_lock import WriterLock, writer_transaction

from gov_webui.project_state import project_state_lock
from gov_webui.atomic_publish import rename_no_replace


class IncidentConflict(ValueError):
    """A report retry supplied different testimony or occurrence identity."""


class IncidentStore:
    writer_path_attributes = ("root",)
    MAX_BYTES = 64_000
    MAX_TESTIMONY = 4_000
    ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,159}$")

    def __init__(
        self, context_root: Path, project_id: str, *, writer_lock: WriterLock | None = None
    ):
        self.writer_lock = writer_lock
        self.context_root = context_root
        self.project_id = project_id
        self.root = context_root / "marginalia" / "incidents"

    @staticmethod
    def _canonical(value: Any) -> bytes:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()

    @classmethod
    def _identity(cls, value: str) -> str:
        if not cls.ID.fullmatch(value):
            raise ValueError("invalid diagnostic identity")
        return value

    def _path(self, identity: str, *, occurrence: bool = False) -> Path:
        self._identity(identity)
        return self.root / ("occurrences" if occurrence else "reports") / f"{identity}.json"

    @writer_transaction
    def _install(self, path: Path, value: dict) -> None:
        content = self._canonical(value) + b"\n"
        if len(content) > self.MAX_BYTES:
            raise ValueError("diagnostic evidence exceeds the bounded report size")
        for directory in (self.root.parent, self.root, path.parent):
            try:
                directory.mkdir(mode=0o700)
            except FileExistsError:
                pass
            parent_fd = os.open(directory.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
        fd, name = tempfile.mkstemp(prefix=".incident-", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            # An existing immutable record is never overwritten, even when a
            # report or occurrence is delivered twice.
            rename_no_replace(name, path)
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass  # Exclusive rename already retired the temporary pathname.

    @writer_transaction
    def record_occurrence(self, identity: str, source: dict) -> None:
        # This can run while generation holds the project lock. Source records
        # are immutable and have unique server identities; atomic installation
        # provides the creation boundary without a nested flock acquisition.
        path = self._path(identity, occurrence=True)
        value = {
            "schema": "marginalia.operational-occurrence/v1",
            "project_id": self.project_id,
            "occurrence_id": identity,
            "source": source,
        }
        try:
            self._install(path, value)
        except FileExistsError:
            if json.loads(path.read_bytes()) != value:
                raise IncidentConflict("operational occurrence identity already exists")

    def occurrence(self, identity: str) -> dict:
        value = json.loads(self._path(identity, occurrence=True).read_bytes())
        if value.get("project_id") != self.project_id:
            raise FileNotFoundError(identity)
        return value["source"]

    def existing_submission(
        self, client_report_id: str, occurrence_id: str, session_id: str, testimony: str
    ) -> dict | None:
        self._identity(client_report_id)
        identity = (
            "incident-"
            + hashlib.sha256((self.project_id + "\0" + client_report_id).encode()).hexdigest()[:32]
        )
        if not self._path(identity).exists():
            return None
        prior = self.get(identity)
        binding = {
            "project_id": self.project_id,
            "occurrence_id": occurrence_id,
            "session_id": session_id,
            "testimony": testimony,
        }
        if prior["submission_sha256"] != hashlib.sha256(self._canonical(binding)).hexdigest():
            raise IncidentConflict("report ID is already bound to different evidence or testimony")
        return prior

    @writer_transaction
    def submit(self, client_report_id: str, source: dict, testimony: str, deployment: dict) -> dict:
        self._identity(client_report_id)
        if not isinstance(testimony, str) or len(testimony) > self.MAX_TESTIMONY:
            raise ValueError("report note is too long")
        binding = {
            "project_id": self.project_id,
            "occurrence_id": source["occurrence_id"],
            "session_id": source["session_id"],
            "testimony": testimony,
        }
        binding_hash = hashlib.sha256(self._canonical(binding)).hexdigest()
        identity = (
            "incident-"
            + hashlib.sha256((self.project_id + "\0" + client_report_id).encode()).hexdigest()[:32]
        )
        with project_state_lock(self.context_root):
            path = self._path(identity)
            if path.exists():
                prior = self.get(identity)
                if prior["submission_sha256"] != binding_hash:
                    raise IncidentConflict(
                        "report ID is already bound to different evidence or testimony"
                    )
                return prior
            value = {
                "schema": "marginalia.incident/v1",
                "incident_id": identity,
                "project_id": self.project_id,
                "status": "saved_for_diagnosis",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "submission_sha256": binding_hash,
                "source": source,
                "testimony": {"kind": "operator_observation", "text": testimony},
                "capture_deployment": deployment,
                "authority": {
                    "diagnostic_evidence_only": True,
                    "mutation_authorized": False,
                    "deployment_authorized": False,
                    "external_disclosure": False,
                },
                "disclosure": {
                    "automatic_project_text_copy": False,
                    "automatic_raw_provider_body_copy": False,
                    "automatic_credential_copy": False,
                },
            }
            value["envelope_sha256"] = hashlib.sha256(self._canonical(value)).hexdigest()
            self._install(path, value)
            return json.loads(self._canonical(value))

    def get(self, identity: str) -> dict:
        value = json.loads(self._path(identity).read_bytes())
        if value.get("project_id") != self.project_id:
            raise FileNotFoundError(identity)
        expected = value.get("envelope_sha256")
        without_hash = {key: item for key, item in value.items() if key != "envelope_sha256"}
        if expected != hashlib.sha256(self._canonical(without_hash)).hexdigest():
            raise ValueError("diagnostic evidence hash does not match")
        return value

    @writer_transaction
    def request_repair(
        self, incident_id: str, session_id: str, occurrence_id: str, *, enrolled: bool
    ) -> dict:
        """Save one explicit session-bound request; never grant repair authority."""
        from gov_webui.remediation_intake import read_report, read_repair_request

        self._identity(session_id)
        self._identity(occurrence_id)
        report_path = self._path(incident_id)
        report, digest = read_report(report_path, self.project_id)
        if (report["source"]["session_id"], report["source"]["occurrence_id"]) != (
            session_id,
            occurrence_id,
        ):
            raise FileNotFoundError(incident_id)
        path = self.root / "repair-requests" / (incident_id + ".json")
        with project_state_lock(self.context_root):
            try:
                return read_repair_request(self.root, report, digest)[0]
            except FileNotFoundError:
                pass
            value = {
                "schema": "marginalia.incident-repair-request/v1",
                "incident_id": incident_id,
                "project_id": self.project_id,
                "session_id": session_id,
                "occurrence_id": occurrence_id,
                "report_sha256": digest,
                "initiator": {
                    "kind": "household_session",
                    "id": session_id,
                    "channel": "household_ui",
                },
                "requested_at": datetime.now(timezone.utc).isoformat(),
                "disposition": "REQUESTED" if enrolled else "NEEDS_REVIEW_NOT_ENROLLED",
            }
            self._install(path, value)
            return value
