# SPDX-License-Identifier: Apache-2.0
"""
Versioned artifact store — file-backed, crash-safe, per-artifact concurrency.

File layout:
    <governor_dir>/.governor/artifacts/
        index.json                  # ArtifactIndex (metadata only)
        revision-provenance.json    # Additive revision custody (rollback-safe)
        content/<artifact_id>/
            v1.txt                  # Immutable content snapshot
            v2.txt
"""

from __future__ import annotations

from gov_webui.research_mode import ResearchRecord
from gov_webui.durable_io import (
    PublicationUncertainError,
    create_immutable_text,
    fsync_directory,
    write_json_atomic,
    write_text_atomic,
)
from gov_webui.project_state import project_state_lock
from gov_webui.writer_lock import WriterLock, writer_transaction

import hashlib
import json
import logging
import threading
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, Field


logger = logging.getLogger(__name__)


def _project_mutation(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with project_state_lock(self._base.parent.parent):
            return method(self, *args, **kwargs)

    return locked


# ============================================================================
# Exceptions
# ============================================================================


class ArtifactStoreError(Exception):
    """Base exception for artifact store operations."""


class ArtifactNotFoundError(ArtifactStoreError):
    """Raised when an artifact ID is not in the index."""

    def __init__(self, artifact_id: str) -> None:
        self.artifact_id = artifact_id
        super().__init__(f"Artifact not found: {artifact_id}")


class ArtifactVersionNotFoundError(ArtifactStoreError):
    """Raised when a specific version does not exist for an artifact."""

    def __init__(self, artifact_id: str, version: int) -> None:
        self.artifact_id = artifact_id
        self.version = version
        super().__init__(f"Artifact {artifact_id} version {version} not found")


class StaleArtifactVersionError(ArtifactStoreError):
    """Raised on optimistic concurrency conflict (PUT with wrong version)."""

    def __init__(
        self,
        artifact_id: str,
        expected_current_version: int,
        current_version: int,
        index_version: int,
    ) -> None:
        self.artifact_id = artifact_id
        self.expected_current_version = expected_current_version
        self.current_version = current_version
        self.index_version = index_version
        super().__init__(
            f"Artifact {artifact_id}: expected version {expected_current_version}, "
            f"but current is {current_version}"
        )


class StaleWorkingCopyRevisionError(ArtifactStoreError):
    """Raised when a working-copy mutation was based on an old observation."""

    def __init__(
        self,
        artifact_id: str,
        expected_working_copy_revision: int | None,
        current_working_copy_revision: int,
        working_copy_base_version: int | None,
        current_version: int,
        index_version: int,
    ) -> None:
        self.artifact_id = artifact_id
        self.expected_working_copy_revision = expected_working_copy_revision
        self.current_working_copy_revision = current_working_copy_revision
        self.working_copy_base_version = working_copy_base_version
        self.current_version = current_version
        self.index_version = index_version
        super().__init__(
            f"Artifact {artifact_id}: expected working-copy revision "
            f"{expected_working_copy_revision}, but current is {current_working_copy_revision}"
        )


class StaleGeneratedRevisionBaseError(StaleArtifactVersionError):
    """A retained generated proposal cannot be applied to the observed base."""

    def __init__(
        self,
        *,
        artifact_id: str,
        base_version: int,
        current_version: int,
        index_version: int,
        source_conversation_id: str,
        source_message_id: str,
    ) -> None:
        super().__init__(artifact_id, base_version, current_version, index_version)
        self.base_version = base_version
        self.source_conversation_id = source_conversation_id
        self.source_message_id = source_message_id


class DivergentWorkingCopyError(ArtifactStoreError):
    """Raised when a commit would silently destroy unsaved autosaved typing.

    The editor promises that typing is autosaved as a working copy, so a commit
    carrying different text (most visibly a revision restore) must not discard
    it in silence. The caller has to resolve the divergence deliberately by
    re-sending with `discard_working_copy=True`.
    """

    def __init__(
        self,
        artifact_id: str,
        working_copy_base_version: int | None,
        current_version: int,
        index_version: int,
    ) -> None:
        self.artifact_id = artifact_id
        self.working_copy_base_version = working_copy_base_version
        self.current_version = current_version
        self.index_version = index_version
        super().__init__(
            f"Artifact {artifact_id} has unsaved autosaved changes that are not in any "
            f"revision. Saving this text would discard them. Keep the unsaved text, or "
            f"discard it explicitly to continue."
        )


class ArtifactValidationError(ArtifactStoreError):
    """Raised for invalid inputs (bad kind, oversized content, empty title)."""


class ArtifactContentMissingError(ArtifactStoreError):
    """Raised when a content file is expected on disk but missing."""

    def __init__(self, artifact_id: str, version: int, path: str) -> None:
        self.artifact_id = artifact_id
        self.version = version
        self.path = path
        super().__init__(f"Content file missing: artifact {artifact_id} v{version} at {path}")


# ============================================================================
# Pydantic models
# ============================================================================


class ArtifactVersion(BaseModel):
    version: int
    created_at: str  # ISO8601 UTC
    content_hash: str  # SHA256 hex[:16]
    source: str = "manual"  # "promote" | "manual" | "edit" | "restore"
    message_id: str | None = None
    source_turn_seq: int | None = None
    # Additive, per-revision custody for a writer-authorized generated revision.
    revision_provenance: dict[str, object] | None = None


class ArtifactProvenance(BaseModel):
    """Where an exploratory artifact first came from."""

    conversation_id: str | None = None
    message_ids: list[str] = Field(default_factory=list)
    captured_at: str = ""


class ArtifactMeta(BaseModel):
    id: str  # uuid4().hex[:12]
    title: str
    kind: str = "text"  # "text" | "markdown" | "code"
    artifact_type: str = "draft"
    project_id: str = ""
    provenance: ArtifactProvenance = Field(default_factory=ArtifactProvenance)
    research: ResearchRecord | None = Field(default=None, exclude_if=lambda value: value is None)
    status: str = "idea"
    tags: list[str] = Field(default_factory=list)
    trashed_at: str | None = None
    working_copy_updated_at: str | None = None
    working_copy_base_version: int | None = None
    # Incremented for every mutation (including clear) of the mutable slot.
    working_copy_revision: int = 0
    language: str = ""
    current_version: int = 1
    versions: list[ArtifactVersion] = Field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""


class ArtifactIndex(BaseModel):
    version: int = 1
    artifacts: dict[str, ArtifactMeta] = Field(default_factory=dict)
    updated_at: str = ""


class RevisionProvenanceIndex(BaseModel):
    """Custody data kept outside the legacy-rewritable artifact index."""

    schema_version: int = 1
    records: dict[str, dict[str, dict[str, object]]] = Field(default_factory=dict)


class ArtifactSummary(BaseModel):
    """Not persisted — returned by list_all()."""

    id: str
    title: str
    kind: str
    artifact_type: str
    project_id: str
    provenance: ArtifactProvenance
    status: str = "idea"
    tags: list[str] = Field(default_factory=list)
    trashed_at: str | None = None
    working_copy_updated_at: str | None = None
    working_copy_base_version: int | None = None
    working_copy_revision: int = 0
    language: str
    current_version: int
    created_at: str
    updated_at: str


# ============================================================================
# Store
# ============================================================================


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]


class ArtifactStore:
    """File-backed artifact store with per-artifact optimistic concurrency."""

    writer_path_attributes = ("_base",)

    ALLOWED_KINDS = {"text", "markdown", "code"}
    ALLOWED_ARTIFACT_TYPES = {"draft", "scene", "character", "world_rule", "note", "research"}
    ALLOWED_STATUSES = {"idea", "drafting", "revised", "final"}
    ALLOWED_SOURCES = {"promote", "manual", "edit", "restore"}

    def __init__(
        self,
        governor_dir: str | Path,
        *,
        max_title_len: int = 200,
        max_content_bytes: int = 1_000_000,
        writer_lock: WriterLock | None = None,
    ) -> None:
        self.writer_lock = writer_lock
        base = Path(governor_dir) / ".governor" / "artifacts"
        self._base = base
        self._index_path = base / "index.json"
        self._revision_provenance_path = base / "revision-provenance.json"
        self._content_dir = base / "content"
        self._working_dir = base / "working"
        self._max_title_len = max_title_len
        self._max_content_bytes = max_content_bytes
        self._lock = threading.Lock()

        if not self._index_path.exists():
            self._bootstrap()
        elif self.writer_lock is not None and self._has_working_copy_intents():
            self._reconcile_working_copy_intents()
        elif self.writer_lock is not None and self._has_deferred_working_cleanup():
            self._reclaim_unreferenced_working_copies()

    @writer_transaction
    def _bootstrap(self):
        self._base.mkdir(parents=True, exist_ok=True)
        self._content_dir.mkdir(parents=True, exist_ok=True)
        self._working_dir.mkdir(parents=True, exist_ok=True)
        if not self._index_path.exists():
            self._write_index(ArtifactIndex(updated_at=_now_iso()))

    # ------------------------------------------------------------------
    # Index I/O
    # ------------------------------------------------------------------

    def _load_index(self) -> ArtifactIndex:
        data = json.loads(self._index_path.read_text(encoding="utf-8"))
        # The rollback image predates working-copy CAS and drops unknown fields
        # whenever it rewrites index.json. Its global index version is monotonic,
        # so it is a safe conservative token for a missing per-artifact revision:
        # no token observed before the rollback write can compare equal afterward.
        index_version = int(data.get("version", 1))
        for raw_meta in data.get("artifacts", {}).values():
            if "working_copy_revision" not in raw_meta:
                raw_meta["working_copy_revision"] = index_version

        index = ArtifactIndex.model_validate(data)
        provenance = self._load_revision_provenance()
        for artifact_id, versions in provenance.records.items():
            meta = index.artifacts.get(artifact_id)
            if meta is None:
                continue
            by_version = {version.version: version for version in meta.versions}
            for version_text, record in versions.items():
                try:
                    version = int(version_text)
                except ValueError:
                    continue
                if version in by_version:
                    by_version[version].revision_provenance = record
        return index

    def _load_revision_provenance(self) -> RevisionProvenanceIndex:
        if not self._revision_provenance_path.exists():
            return RevisionProvenanceIndex()
        data = json.loads(self._revision_provenance_path.read_text(encoding="utf-8"))
        return RevisionProvenanceIndex.model_validate(data)

    @writer_transaction
    def _write_revision_provenance(self, provenance: RevisionProvenanceIndex) -> None:
        """Atomically preserve additive custody across legacy-image rewrites."""
        write_json_atomic(self._revision_provenance_path, provenance.model_dump(mode="json"))

    @writer_transaction
    def _write_index(self, index: ArtifactIndex) -> None:
        write_json_atomic(self._index_path, index.model_dump(mode="json"))

    def _publish_index(
        self, index: ArtifactIndex, artifact_id: str, expected: ArtifactMeta
    ) -> tuple[ArtifactMeta, int]:
        try:
            self._write_index(index)
        except PublicationUncertainError as error:
            try:
                committed = self._reload_committed(artifact_id, expected)
            except Exception as reload_error:
                raise error from reload_error
            if committed is None:
                raise
            return committed
        return expected, index.version

    # ------------------------------------------------------------------
    # Content I/O
    # ------------------------------------------------------------------

    def _content_path(self, artifact_id: str, version: int) -> Path:
        return self._content_dir / artifact_id / f"v{version}.txt"

    @writer_transaction
    def _write_content(self, artifact_id: str, version: int, content: str) -> None:
        dest = self._content_path(artifact_id, version)
        dest.parent.mkdir(parents=True, exist_ok=True)
        create_immutable_text(dest, content)

    def _read_content(self, artifact_id: str, version: int) -> str:
        p = self._content_path(artifact_id, version)
        if not p.exists():
            raise ArtifactContentMissingError(artifact_id, version, str(p))
        return p.read_text(encoding="utf-8")

    def _working_path(self, artifact_id: str) -> Path:
        return self._working_dir / f"{artifact_id}.txt"

    @writer_transaction
    def _write_working_copy(self, artifact_id: str, content: str) -> None:
        self._working_dir.mkdir(parents=True, exist_ok=True)
        write_text_atomic(self._working_path(artifact_id), content)

    def _has_working_copy_intents(self) -> bool:
        return self._working_dir.is_dir() and any(self._working_dir.glob("*.intent.json"))

    def _has_deferred_working_cleanup(self) -> bool:
        if not self._working_dir.is_dir():
            return False
        index = self._load_index()
        return any(
            meta.working_copy_updated_at is None
            and self._working_path(artifact_id).exists()
            and not self._working_intent_path(artifact_id).exists()
            for artifact_id, meta in index.artifacts.items()
        )

    @writer_transaction
    def _reclaim_unreferenced_working_copies(self) -> None:
        with project_state_lock(self._base.parent.parent), self._lock:
            index = self._load_index()
            for artifact_id, meta in index.artifacts.items():
                if (
                    meta.working_copy_updated_at is None
                    and not self._working_intent_path(artifact_id).exists()
                ):
                    self._cleanup_working_copy(artifact_id)

    def _working_intent_path(self, artifact_id: str) -> Path:
        return self._working_dir / f"{artifact_id}.intent.json"

    @writer_transaction
    def _write_working_intent(
        self,
        artifact_id: str,
        *,
        content: str,
        base_version: int,
        previous_revision: int,
        updated_at: str,
    ) -> None:
        self._working_dir.mkdir(parents=True, exist_ok=True)
        write_json_atomic(
            self._working_intent_path(artifact_id),
            {
                "schema": "marginalia.artifact-working-copy/v1",
                "artifact_id": artifact_id,
                "base_version": base_version,
                "previous_revision": previous_revision,
                "revision": previous_revision + 1,
                "updated_at": updated_at,
                "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            },
        )

    def _clear_working_intent(self, artifact_id: str) -> None:
        try:
            self._working_intent_path(artifact_id).unlink(missing_ok=True)
            fsync_directory(self._working_dir)
        except OSError as error:
            logger.warning(
                "Deferred working-copy intent cleanup failed for %s: %s", artifact_id, error
            )

    @writer_transaction
    def _reconcile_working_copy_intents(self) -> None:
        if not self._working_dir.is_dir():
            return
        with project_state_lock(self._base.parent.parent), self._lock:
            for path in sorted(self._working_dir.glob("*.intent.json")):
                artifact_id = path.name[: -len(".intent.json")]
                try:
                    intent = json.loads(path.read_text(encoding="utf-8"))
                    if (
                        intent.get("schema") != "marginalia.artifact-working-copy/v1"
                        or intent.get("artifact_id") != artifact_id
                    ):
                        raise ValueError("invalid working-copy intent identity")
                    base_version = intent["base_version"]
                    previous_revision = intent["previous_revision"]
                    revision = intent["revision"]
                    if (
                        not isinstance(base_version, int)
                        or base_version < 1
                        or not isinstance(previous_revision, int)
                        or previous_revision < 0
                        or revision != previous_revision + 1
                        or not isinstance(intent["updated_at"], str)
                    ):
                        raise ValueError("invalid working-copy intent revision")
                    content = self._working_path(artifact_id).read_text(encoding="utf-8")
                    if (
                        hashlib.sha256(content.encode("utf-8")).hexdigest()
                        != intent["content_sha256"]
                    ):
                        raise ValueError("working-copy intent content hash mismatch")
                except (OSError, ValueError, KeyError, TypeError) as error:
                    logger.warning("Preserving unreadable working-copy intent %s: %s", path, error)
                    continue

                index = self._load_index()
                meta = index.artifacts.get(artifact_id)
                if meta is None:
                    continue
                if (
                    meta.current_version == base_version
                    and meta.working_copy_revision == revision
                    and meta.working_copy_base_version == base_version
                    and meta.working_copy_updated_at == intent["updated_at"]
                ):
                    self._clear_working_intent(artifact_id)
                    continue
                if (
                    meta.current_version != base_version
                    or meta.working_copy_revision != previous_revision
                ):
                    logger.warning("Preserving conflicting working-copy intent %s", path)
                    continue
                meta.working_copy_updated_at = intent["updated_at"]
                meta.working_copy_base_version = base_version
                meta.working_copy_revision = revision
                index.version += 1
                index.updated_at = _now_iso()
                self._write_index(index)
                self._clear_working_intent(artifact_id)

    def _cleanup_working_copy(self, artifact_id: str) -> None:
        try:
            self._working_path(artifact_id).unlink(missing_ok=True)
            self._working_intent_path(artifact_id).unlink(missing_ok=True)
            fsync_directory(self._working_dir)
        except OSError as error:
            logger.warning("Deferred working-copy cleanup failed for %s: %s", artifact_id, error)

    def _reload_committed(
        self, artifact_id: str, expected: ArtifactMeta
    ) -> tuple[ArtifactMeta, int] | None:
        index = self._load_index()
        persisted = index.artifacts.get(artifact_id)
        if persisted != expected:
            return None
        return persisted, index.version

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def _validate_kind(self, kind: str) -> None:
        if kind not in self.ALLOWED_KINDS:
            raise ArtifactValidationError(
                f"Invalid kind '{kind}'. Allowed: {sorted(self.ALLOWED_KINDS)}"
            )

    def _validate_source(self, source: str, *, allow_generated_revision: bool = False) -> None:
        if source not in self.ALLOWED_SOURCES and not (
            allow_generated_revision and source == "generated_revision"
        ):
            raise ArtifactValidationError(
                f"Invalid source '{source}'. Allowed: {sorted(self.ALLOWED_SOURCES)}"
            )

    def _validate_artifact_type(self, artifact_type: str) -> None:
        if artifact_type not in self.ALLOWED_ARTIFACT_TYPES:
            raise ArtifactValidationError(
                "Invalid artifact type "
                f"'{artifact_type}'. Allowed: {sorted(self.ALLOWED_ARTIFACT_TYPES)}"
            )

    def _validate_status(self, status: str) -> None:
        if status not in self.ALLOWED_STATUSES:
            raise ArtifactValidationError(
                f"Invalid status '{status}'. Allowed: {sorted(self.ALLOWED_STATUSES)}"
            )

    @staticmethod
    def _clean_tags(tags: list[str] | None) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in tags or []:
            tag = " ".join(raw.split())
            key = tag.casefold()
            if not tag or key in seen:
                continue
            if len(tag) > 60:
                raise ArtifactValidationError("Artifact tags are limited to 60 characters")
            cleaned.append(tag)
            seen.add(key)
        if len(cleaned) > 30:
            raise ArtifactValidationError("Artifacts are limited to 30 tags")
        return cleaned

    def _validate_title(self, title: str) -> None:
        if not title or not title.strip():
            raise ArtifactValidationError("Title must not be empty")
        if len(title) > self._max_title_len:
            raise ArtifactValidationError(f"Title exceeds {self._max_title_len} characters")

    def _validate_content(self, content: str) -> None:
        size = len(content.encode("utf-8"))
        if size > self._max_content_bytes:
            raise ArtifactValidationError(
                f"Content size {size} bytes exceeds limit of {self._max_content_bytes}"
            )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @writer_transaction
    @_project_mutation
    def create(
        self,
        *,
        title: str,
        content: str,
        kind: str = "text",
        artifact_type: str = "draft",
        project_id: str = "",
        status: str = "idea",
        tags: list[str] | None = None,
        language: str = "",
        message_id: str | None = None,
        conversation_id: str | None = None,
        source_message_ids: list[str] | None = None,
        source: str = "manual",
        source_turn_seq: int | None = None,
        research: ResearchRecord | None = None,
    ) -> tuple[ArtifactMeta, str, int]:
        """Create a new artifact. Returns (meta, content, index_version)."""
        # 1. Validate
        self._validate_kind(kind)
        self._validate_artifact_type(artifact_type)
        if (artifact_type == "research") != (research is not None):
            raise ArtifactValidationError("Research artifacts require an accepted research turn.")
        if research is not None:
            if not conversation_id or not message_id:
                raise ArtifactValidationError("Research artifacts require an originating turn.")
            content = research.note_text()
        self._validate_status(status)
        self._validate_source(source)
        self._validate_title(title)
        self._validate_content(content)

        now = _now_iso()
        artifact_id = uuid4().hex[:12]
        chash = _content_hash(content)
        message_ids = list(source_message_ids or [])
        if message_id and message_id not in message_ids:
            message_ids.append(message_id)

        ver = ArtifactVersion(
            version=1,
            created_at=now,
            content_hash=chash,
            source=source,
            message_id=message_id,
            source_turn_seq=source_turn_seq,
        )
        meta = ArtifactMeta(
            id=artifact_id,
            title=title,
            kind=kind,
            artifact_type=artifact_type,
            project_id=project_id,
            provenance=ArtifactProvenance(
                conversation_id=conversation_id,
                message_ids=message_ids,
                captured_at=now,
            ),
            research=research,
            status=status,
            tags=self._clean_tags(tags),
            language=language,
            current_version=1,
            versions=[ver],
            created_at=now,
            updated_at=now,
        )

        with self._lock:
            index = self._load_index()
            if research is not None:
                for existing in index.artifacts.values():
                    if (
                        existing.artifact_type == "research"
                        and existing.provenance.conversation_id == conversation_id
                        and message_id in existing.provenance.message_ids
                    ):
                        if existing.trashed_at is not None:
                            raise ArtifactValidationError(
                                "This note is in Trash. Restore it to use it again."
                            )
                        return (
                            existing,
                            self._read_content(existing.id, existing.current_version),
                            index.version,
                        )
            index.artifacts[artifact_id] = meta
            self._write_content(artifact_id, 1, content)
            index.version += 1
            index.updated_at = now
            meta, index_version = self._publish_index(index, artifact_id, meta)

        return meta, content, index_version

    @writer_transaction
    @_project_mutation
    def update(
        self,
        artifact_id: str,
        *,
        content: str,
        title: str | None = None,
        expected_current_version: int | None = None,
        expected_working_copy_revision: int | None = None,
        source: str = "manual",
        message_id: str | None = None,
        source_turn_seq: int | None = None,
        revision_provenance: dict[str, object] | None = None,
        _allow_generated_revision_source: bool = False,
        discard_working_copy: bool = False,
    ) -> tuple[ArtifactMeta, str, int]:
        """Update an artifact, creating a new version. Returns (meta, content, index_version).

        Committing always clears the autosaved working copy. When that working
        copy holds text the commit would not preserve, the caller must opt in
        with `discard_working_copy=True`; otherwise `DivergentWorkingCopyError`
        is raised so unsaved typing cannot disappear without a decision.
        """
        self._validate_source(source, allow_generated_revision=_allow_generated_revision_source)
        self._validate_content(content)
        if title is not None:
            self._validate_title(title)

        with self._lock:
            index = self._load_index()
            meta = index.artifacts.get(artifact_id)
            if meta is None:
                raise ArtifactNotFoundError(artifact_id)
            if meta.artifact_type == "research":
                raise ArtifactValidationError(
                    "Saved research preserves the accepted evidence snapshot."
                )

            # Per-artifact concurrency check
            if (
                expected_current_version is not None
                and expected_current_version != meta.current_version
            ):
                raise StaleArtifactVersionError(
                    artifact_id=artifact_id,
                    expected_current_version=expected_current_version,
                    current_version=meta.current_version,
                    index_version=index.version,
                )

            # A commit/restore clears the mutable slot, so it must be based on
            # the same observed slot revision as an autosave or discard.
            if expected_working_copy_revision != meta.working_copy_revision:
                raise StaleWorkingCopyRevisionError(
                    artifact_id=artifact_id,
                    expected_working_copy_revision=expected_working_copy_revision,
                    current_working_copy_revision=meta.working_copy_revision,
                    working_copy_base_version=meta.working_copy_base_version,
                    current_version=meta.current_version,
                    index_version=index.version,
                )

            # Unsaved autosaved typing is only safe to drop when the commit
            # preserves it, or when the caller has explicitly chosen to lose it.
            if not discard_working_copy and meta.working_copy_updated_at is not None:
                working_path = self._working_path(artifact_id)
                if working_path.exists():
                    working_text = working_path.read_text(encoding="utf-8")
                    if working_text != content:
                        raise DivergentWorkingCopyError(
                            artifact_id=artifact_id,
                            working_copy_base_version=meta.working_copy_base_version,
                            current_version=meta.current_version,
                            index_version=index.version,
                        )

            now = _now_iso()
            new_version = meta.current_version + 1
            chash = _content_hash(content)

            ver = ArtifactVersion(
                version=new_version,
                created_at=now,
                content_hash=chash,
                source=source,
                message_id=message_id,
                source_turn_seq=source_turn_seq,
                revision_provenance=revision_provenance,
            )

            # Mutate in-memory metadata
            meta.current_version = new_version
            meta.versions.append(ver)
            meta.updated_at = now
            if title is not None:
                meta.title = title

            # Write content first, then index
            self._write_content(artifact_id, new_version, content)
            # A legacy rollback image ignores this sidecar, while a successor
            # overlays it after parsing index.json. Write before the index commit:
            # a crash can leave only an ignored orphan, never an accepted revision
            # without its generated-source custody record.
            provenance = self._load_revision_provenance()
            artifact_records = provenance.records.setdefault(artifact_id, {})
            if revision_provenance is None:
                artifact_records.pop(str(new_version), None)
            else:
                artifact_records[str(new_version)] = revision_provenance
            if not artifact_records:
                provenance.records.pop(artifact_id, None)
            self._write_revision_provenance(provenance)
            meta.working_copy_updated_at = None
            meta.working_copy_base_version = None
            meta.working_copy_revision += 1
            index.version += 1
            index.updated_at = now
            meta, index_version = self._publish_index(index, artifact_id, meta)
            self._cleanup_working_copy(artifact_id)

        return meta, content, index_version

    @writer_transaction
    def apply_generated_revision(
        self,
        artifact_id: str,
        *,
        content: str,
        base_version: int,
        expected_current_version: int,
        expected_working_copy_revision: int,
        source_conversation_id: str,
        source_message_id: str,
    ) -> tuple[ArtifactMeta, str, int]:
        """Append server-resolved model output to exactly the observed draft base."""
        if base_version != expected_current_version:
            # A malformed caller must not choose a different provenance base.
            with self._lock:
                index = self._load_index()
                meta = index.artifacts.get(artifact_id)
                if meta is None:
                    raise ArtifactNotFoundError(artifact_id)
                raise StaleGeneratedRevisionBaseError(
                    artifact_id=artifact_id,
                    base_version=base_version,
                    current_version=meta.current_version,
                    index_version=index.version,
                    source_conversation_id=source_conversation_id,
                    source_message_id=source_message_id,
                )
        try:
            # Result ids are deterministic from this append: the next immutable version.
            return self.update(
                artifact_id,
                content=content,
                expected_current_version=expected_current_version,
                expected_working_copy_revision=expected_working_copy_revision,
                source="generated_revision",
                message_id=source_message_id,
                _allow_generated_revision_source=True,
                revision_provenance={
                    "user_action": "apply_generated_revision",
                    "base_artifact_id": artifact_id,
                    "base_version": base_version,
                    "result_artifact_id": artifact_id,
                    "result_version": expected_current_version + 1,
                    "source_conversation_id": source_conversation_id,
                    "source_message_id": source_message_id,
                },
            )
        except StaleArtifactVersionError as exc:
            raise StaleGeneratedRevisionBaseError(
                artifact_id=artifact_id,
                base_version=base_version,
                current_version=exc.current_version,
                index_version=exc.index_version,
                source_conversation_id=source_conversation_id,
                source_message_id=source_message_id,
            ) from exc

    def get(self, artifact_id: str) -> tuple[ArtifactMeta, str, int]:
        """Get artifact metadata + latest content. Returns (meta, content, index_version)."""
        with self._lock:
            index = self._load_index()
            meta = index.artifacts.get(artifact_id)
            if meta is None:
                raise ArtifactNotFoundError(artifact_id)

        content = self._read_content(artifact_id, meta.current_version)
        return meta, content, index.version

    def get_version(self, artifact_id: str, version: int) -> str:
        """Get content for a specific version."""
        with self._lock:
            index = self._load_index()
            meta = index.artifacts.get(artifact_id)
            if meta is None:
                raise ArtifactNotFoundError(artifact_id)

        # Check version exists in metadata
        version_exists = any(v.version == version for v in meta.versions)
        if not version_exists:
            raise ArtifactVersionNotFoundError(artifact_id, version)

        return self._read_content(artifact_id, version)

    def list_all(self) -> tuple[list[ArtifactSummary], int]:
        """List all artifacts (metadata only, sorted by updated_at desc). Returns (summaries, index_version)."""
        with self._lock:
            index = self._load_index()

        summaries = [
            ArtifactSummary(
                id=m.id,
                title=m.title,
                kind=m.kind,
                artifact_type=m.artifact_type,
                project_id=m.project_id,
                provenance=m.provenance,
                status=m.status,
                tags=list(m.tags),
                trashed_at=m.trashed_at,
                working_copy_updated_at=m.working_copy_updated_at,
                working_copy_base_version=m.working_copy_base_version,
                working_copy_revision=m.working_copy_revision,
                language=m.language,
                current_version=m.current_version,
                created_at=m.created_at,
                updated_at=m.updated_at,
            )
            for m in index.artifacts.values()
        ]
        summaries.sort(key=lambda s: s.updated_at, reverse=True)
        return summaries, index.version

    @writer_transaction
    @_project_mutation
    def set_lifecycle(
        self,
        artifact_id: str,
        *,
        status: str | None = None,
        tags: list[str] | None = None,
        trashed: bool | None = None,
    ) -> tuple[ArtifactMeta, int]:
        """Update organizational metadata without creating a content revision."""
        if status is not None:
            self._validate_status(status)
        cleaned_tags = self._clean_tags(tags) if tags is not None else None
        with self._lock:
            index = self._load_index()
            meta = index.artifacts.get(artifact_id)
            if meta is None:
                raise ArtifactNotFoundError(artifact_id)
            now = _now_iso()
            if status is not None:
                meta.status = status
            if cleaned_tags is not None:
                meta.tags = cleaned_tags
            if trashed is not None:
                meta.trashed_at = now if trashed else None
            meta.updated_at = now
            index.version += 1
            index.updated_at = now
            self._write_index(index)
        return meta, index.version

    @writer_transaction
    @_project_mutation
    def save_working_copy(
        self,
        artifact_id: str,
        *,
        content: str,
        base_version: int,
        expected_working_copy_revision: int,
    ) -> tuple[ArtifactMeta, int]:
        """Autosave mutable draft text without creating a durable revision."""
        self._validate_content(content)
        with self._lock:
            index = self._load_index()
            meta = index.artifacts.get(artifact_id)
            if meta is None:
                raise ArtifactNotFoundError(artifact_id)
            if meta.artifact_type == "research":
                raise ArtifactValidationError(
                    "Saved research preserves the accepted evidence snapshot."
                )
            if base_version != meta.current_version:
                raise StaleArtifactVersionError(
                    artifact_id=artifact_id,
                    expected_current_version=base_version,
                    current_version=meta.current_version,
                    index_version=index.version,
                )
            if expected_working_copy_revision != meta.working_copy_revision:
                raise StaleWorkingCopyRevisionError(
                    artifact_id=artifact_id,
                    expected_working_copy_revision=expected_working_copy_revision,
                    current_working_copy_revision=meta.working_copy_revision,
                    working_copy_base_version=meta.working_copy_base_version,
                    current_version=meta.current_version,
                    index_version=index.version,
                )
            now = _now_iso()
            self._write_working_intent(
                artifact_id,
                content=content,
                base_version=base_version,
                previous_revision=expected_working_copy_revision,
                updated_at=now,
            )
            self._write_working_copy(artifact_id, content)
            meta.working_copy_updated_at = now
            meta.working_copy_base_version = base_version
            meta.working_copy_revision += 1
            index.version += 1
            index.updated_at = now
            meta, index_version = self._publish_index(index, artifact_id, meta)
            self._clear_working_intent(artifact_id)
            return meta.model_copy(deep=True), index_version

    def get_working_copy(self, artifact_id: str) -> tuple[str | None, int | None]:
        """Return autosaved text and its base revision, if one exists."""
        with self._lock:
            index = self._load_index()
            meta = index.artifacts.get(artifact_id)
            if meta is None:
                raise ArtifactNotFoundError(artifact_id)
            path = self._working_path(artifact_id)
            if meta.working_copy_updated_at is None or not path.exists():
                return None, None
            return path.read_text(encoding="utf-8"), meta.working_copy_base_version

    @writer_transaction
    @_project_mutation
    def discard_working_copy(
        self, artifact_id: str, *, expected_working_copy_revision: int
    ) -> tuple[ArtifactMeta, int]:
        """Discard only the mutable autosave; committed revisions remain intact."""
        with self._lock:
            index = self._load_index()
            meta = index.artifacts.get(artifact_id)
            if meta is None:
                raise ArtifactNotFoundError(artifact_id)
            if expected_working_copy_revision != meta.working_copy_revision:
                raise StaleWorkingCopyRevisionError(
                    artifact_id=artifact_id,
                    expected_working_copy_revision=expected_working_copy_revision,
                    current_working_copy_revision=meta.working_copy_revision,
                    working_copy_base_version=meta.working_copy_base_version,
                    current_version=meta.current_version,
                    index_version=index.version,
                )
            meta.working_copy_updated_at = None
            meta.working_copy_base_version = None
            meta.working_copy_revision += 1
            index.version += 1
            index.updated_at = _now_iso()
            meta, index_version = self._publish_index(index, artifact_id, meta)
            self._cleanup_working_copy(artifact_id)
            return meta.model_copy(deep=True), index_version

    @writer_transaction
    @_project_mutation
    def delete(self, artifact_id: str) -> tuple[bool, int]:
        """Delete artifact from index (content files left on disk). Returns (True, index_version)."""
        with self._lock:
            index = self._load_index()
            if artifact_id not in index.artifacts:
                raise ArtifactNotFoundError(artifact_id)

            # Index-only delete — content files left on disk
            # TODO: archive/cleanup content files later
            del index.artifacts[artifact_id]
            index.version += 1
            index.updated_at = _now_iso()
            self._write_index(index)

        return True, index.version

    def get_state(self) -> dict:
        """Quick state for polling. Returns {version, updated_at, count}."""
        with self._lock:
            index = self._load_index()
        return {
            "version": index.version,
            "updated_at": index.updated_at,
            "count": len(index.artifacts),
        }

    def exists(self, artifact_id: str) -> bool:
        """Check if an artifact exists in the index."""
        with self._lock:
            index = self._load_index()
        return artifact_id in index.artifacts
