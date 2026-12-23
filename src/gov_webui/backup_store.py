# SPDX-License-Identifier: Apache-2.0
"""Verified workspace backups and isolated restore rehearsal for Marginalia."""

from __future__ import annotations

import hashlib
import fcntl
import json
import math
import os
import shutil
import sqlite3
import stat
import tempfile
import time
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

from gov_webui.session_store import ChatSession, SessionStore

from gov_webui.artifact_store import ArtifactStore
from gov_webui.canon_promotion import CanonPromotionStore
from gov_webui.context_summary import ContextSummaryStore
from gov_webui.canon_review_store import CanonReviewStore
from gov_webui.creative_project import CreativeProjectStore
from gov_webui.generation_executor import ExecutorAttemptStore
from gov_webui.generation_store import GenerationStore
from gov_webui.prompt_draft_store import PromptDraftStore
from gov_webui.library_store import LibraryState, LibraryStore
from gov_webui.manuscript_store import ManuscriptStore
from gov_webui.snapshot_store import ProjectSnapshotStore
from gov_webui.native_writer import native_verification_ready
from gov_webui.state_layout import application_root, contexts_root, shared_root
from gov_webui.unsupported_writers import unsupported_writer_ids
from gov_webui.writer_continuity import create_registry
from gov_webui.writer_lock import WriterLock, WriterLockRequired


class BackupError(RuntimeError):
    """A backup could not be created, verified, or restored safely."""


CAPTURE_PROTOCOL_BLOCKER = "CAPTURE-PROTOCOL-10"


def backup_coordination_status(data_root: Path) -> dict[str, Any]:
    """Describe current-root writer policy, not proof of semantic restore success."""
    root = Path(data_root)
    blockers: set[str] = set()
    lock_path = application_root(root) / "writer.lock"
    try:
        metadata = lock_path.lstat()
    except FileNotFoundError:
        blockers.add("WRITER-PROTOCOL-INIT")
    else:
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_nlink != 1
        ):
            blockers.add("WRITER-PROTOCOL-INIT")
    try:
        blockers.update(unsupported_writer_ids(root))
    except (OSError, ValueError, WriterLockRequired):
        blockers.add("UNSUPPORTED-WRITERS-REGISTRY")
    if not native_verification_ready(root):
        blockers.add("NATIVE-01")
    ordered = sorted(blockers)
    return {
        "verified": False,
        "integrity_verified": True,
        "unsupported_writers": ordered,
        "capture_protocol_ready": not ordered,
        "capture_protocol_blockers": ordered,
    }


def _verification_policy(data_root: Path) -> dict[str, Any]:
    """Checksum integrity does not establish a coordinated capture boundary."""
    return backup_coordination_status(data_root)


class CommandLogLockTimeout(BackupError):
    """Command transcript custody could not be acquired within its bound."""


@contextmanager
def command_log_capture_lock(
    commands_dir: Path, *, exclusive: bool = False, timeout_seconds: float = 2.0
) -> Iterator[None]:
    """Coordinate capture with publication/pruning of one dispatch's transcripts.

    The stable directory inode is the lock identity, so a read-only backup mount
    needs no new writable lock file. Writers hold this only around transcript
    publication/pruning, never while a command or provider is executing.
    """
    if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
        raise ValueError("command log lock timeout must be finite and nonnegative")
    descriptor = os.open(commands_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    acquired = False
    try:
        identity = os.fstat(descriptor)

        def check_identity() -> None:
            current = commands_dir.stat()
            if (identity.st_dev, identity.st_ino) != (current.st_dev, current.st_ino):
                raise BackupError(
                    f"command transcript directory changed during capture: {commands_dir}"
                )

        check_identity()
        deadline = time.monotonic() + timeout_seconds
        operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        while True:
            try:
                fcntl.flock(descriptor, operation | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CommandLogLockTimeout(
                        f"command transcript capture is busy: {commands_dir}"
                    ) from None
                time.sleep(min(0.01, remaining))
        check_identity()
        try:
            yield
        finally:
            check_identity()
    finally:
        if acquired:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class WorkspaceBackupManager:
    """Create exact, hash-manifested archives for one contextual workspace."""

    SCHEMA = "marginalia.workspace-backup/v1"

    def __init__(
        self,
        *,
        data_root: Path,
        backup_root: Path,
        default_context_id: str,
        deployment: dict[str, str] | None = None,
        require_remote: bool = False,
    ) -> None:
        self.data_root = data_root.resolve()
        self.backup_root = backup_root.resolve()
        self.default_context_id = default_context_id
        self.deployment = deployment or {}
        self.require_remote = require_remote

    @property
    def library_path(self) -> Path:
        return shared_root(self.data_root) / "library.json"

    def _library(self) -> LibraryStore:
        return LibraryStore(
            self.library_path,
            default_context_id=self.default_context_id,
        )

    def workspace_directory(self, workspace_id: str) -> Path:
        workspace = self._library().get_workspace(workspace_id)
        destination = (self.backup_root / workspace.backup_subdirectory).resolve()
        try:
            destination.relative_to(self.backup_root)
        except ValueError as exc:
            raise BackupError("workspace backup path escapes the configured root") from exc
        return destination

    @staticmethod
    def _read_stable(path: Path) -> bytes:
        """Read a source file only if its size/mtime remain stable across the read."""
        for _attempt in range(3):
            before = path.stat()
            content = path.read_bytes()
            after = path.stat()
            if (
                before.st_size == after.st_size == len(content)
                and before.st_mtime_ns == after.st_mtime_ns
            ):
                if path.suffix == ".json":
                    try:
                        json.loads(content)
                    except json.JSONDecodeError as exc:
                        raise BackupError(f"invalid JSON source file: {path}") from exc
                return content
        raise BackupError(f"source changed repeatedly during backup: {path}")

    @staticmethod
    def _sqlite_snapshot(path: Path) -> bytes:
        """Return a coherent SQLite backup without copying a live WAL piecemeal.

        The backup container mounts the data root read-only, and a WAL-mode
        database cannot be opened even read-only without creating its ``-shm``
        recovery file beside the source. Stage the database and any WAL
        sidecars onto a writable filesystem first. WAL recovery validates the
        frame checksum chain, so a staged copy torn mid-read degrades to a
        consistent prefix rather than corrupt data, and the destination
        integrity check remains the final gate.
        """
        with tempfile.TemporaryDirectory() as staging_name:
            staging = Path(staging_name)
            staged = staging / path.name
            staged.write_bytes(WorkspaceBackupManager._read_stable(path))
            for suffix in ("-wal", "-shm"):
                sidecar = path.with_name(path.name + suffix)
                if sidecar.is_file():
                    (staging / sidecar.name).write_bytes(
                        WorkspaceBackupManager._read_stable(sidecar)
                    )
            destination = staging / f"{path.name}.snapshot"
            source: sqlite3.Connection | None = None
            target: sqlite3.Connection | None = None
            try:
                source = sqlite3.connect(staged, timeout=10)
                target = sqlite3.connect(destination)
                source.backup(target)
                integrity = target.execute("PRAGMA integrity_check").fetchone()
                if integrity is None or integrity[0] != "ok":
                    raise BackupError(f"SQLite snapshot failed integrity check: {path}")
                target.close()
                target = None
                return destination.read_bytes()
            except sqlite3.Error as exc:
                raise BackupError(f"cannot snapshot SQLite source {path}: {exc}") from exc
            finally:
                if target is not None:
                    target.close()
                if source is not None:
                    source.close()

    @classmethod
    def _read_context_file(cls, path: Path) -> bytes | None:
        if path.name.endswith((".sqlite-wal", ".sqlite-shm")):
            return None
        if path.suffix == ".sqlite":
            return cls._sqlite_snapshot(path)
        return cls._read_stable(path)

    def _workspace_library_bytes(self, workspace_id: str) -> tuple[bytes, list[str]]:
        library = self._library()
        state = library.snapshot()
        workspace = library.get_workspace(workspace_id)
        projects = {
            project.id: project
            for project in library.list_projects(
                include_archived=True,
                workspace_id=workspace.id,
            )
        }
        conversations = {
            record.session_id: record
            for record in state.conversations.values()
            if record.project_id in projects
        }
        subset = LibraryState(
            default_workspace_id=workspace.id,
            default_project_id=workspace.default_project_id,
            workspaces={workspace.id: workspace},
            projects=projects,
            conversations=conversations,
            updated_at=state.updated_at,
        )
        return (
            (subset.model_dump_json(indent=2) + "\n").encode("utf-8"),
            [project.context_id for project in projects.values()],
        )

    def _collect(self, workspace_id: str) -> dict[str, bytes]:
        library_bytes, context_ids = self._workspace_library_bytes(workspace_id)
        entries: dict[str, bytes] = {"payload/library.json": library_bytes}

        context_base = contexts_root(self.data_root)
        for context_id in context_ids:
            root = context_base / context_id
            if not root.exists():
                continue
            ordinary_files: list[Path] = []
            command_directories: list[Path] = []
            # Do not enumerate prunable children before taking their inode lock.
            # Other files retain the existing stable-read/fail-closed behavior.
            for directory_name, directories, filenames in os.walk(root):
                directory = Path(directory_name)
                parts = directory.relative_to(root).parts
                if (
                    len(parts) == 5
                    and parts[:2] == ("marginalia", "governed-generations")
                    and parts[2].startswith("gen_")
                    and parts[3] == "dispatches"
                    and parts[4].startswith("dsp_")
                    and "commands" in directories
                ):
                    command_directories.append(directory / "commands")
                    directories.remove("commands")
                ordinary_files.extend(
                    path for name in filenames if (path := directory / name).is_file()
                )
            for path in sorted(ordinary_files):
                relative = path.relative_to(root).as_posix()
                content = self._read_context_file(path)
                if content is not None:
                    entries[f"payload/contexts/{context_id}/{relative}"] = content
            for directory in sorted(command_directories):
                with command_log_capture_lock(directory):
                    for path in sorted(item for item in directory.rglob("*") if item.is_file()):
                        relative = path.relative_to(root).as_posix()
                        content = self._read_context_file(path)
                        if content is not None:
                            entries[f"payload/contexts/{context_id}/{relative}"] = content

        snapshots_root = shared_root(self.data_root) / "snapshots"
        state = LibraryState.model_validate_json(library_bytes)
        for project_id in state.projects:
            root = snapshots_root / project_id
            if not root.exists():
                continue
            for path in sorted(item for item in root.rglob("*") if item.is_file()):
                relative = path.relative_to(root).as_posix()
                entries[f"payload/snapshots/{project_id}/{relative}"] = self._read_stable(path)

        marginalia_root = shared_root(self.data_root)
        operational_paths = [
            *marginalia_root.glob("library.migration-*.json"),
            *marginalia_root.glob("library.pre-schema-*.json"),
        ]
        for path in sorted(item for item in operational_paths if item.is_file()):
            entries[f"payload/operations/{path.name}"] = self._read_stable(path)

        refusal_registry = application_root(self.data_root) / "unsupported-writers.json"
        if refusal_registry.exists():
            if refusal_registry.is_symlink() or not refusal_registry.is_file():
                raise BackupError("unsupported-writer registry is not a regular file")
            entries["payload/operations/unsupported-writers.json"] = self._read_stable(
                refusal_registry
            )
        native_intents = application_root(self.data_root) / "native-writer-intents"
        if native_intents.exists():
            if native_intents.is_symlink() or not native_intents.is_dir():
                raise BackupError("native intent namespace is not a regular directory")
            for path in sorted(native_intents.rglob("*")):
                if path.is_symlink():
                    raise BackupError(f"native intent path is a symlink: {path}")
                if path.is_file():
                    relative = path.relative_to(native_intents).as_posix()
                    entries[f"payload/operations/native-writer-intents/{relative}"] = (
                        self._read_stable(path)
                    )

        for shared_name in ("evidence", "receipts"):
            root = context_base / shared_name
            if not root.exists():
                continue
            for path in sorted(item for item in root.rglob("*") if item.is_file()):
                relative = path.relative_to(root).as_posix()
                entries[f"payload/shared/{shared_name}/{relative}"] = self._read_stable(path)
        return entries

    def create(
        self,
        workspace_id: str,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        destination_status = self.backup_root_status()
        if self.require_remote and not destination_status["remote"]:
            raise BackupError(
                "backup destination must be a remote filesystem, but /backups "
                f"is {destination_status.get('filesystem_type') or 'unknown'}"
            )
        with WriterLock(self.data_root, create=False).exclusive():
            library = self._library()
            workspace = library.get_workspace(workspace_id)
            entries = self._collect(workspace.id)
            destination_dir = self.workspace_directory(workspace.id)
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            raise BackupError("backup timestamp must be timezone-aware")
        current = current.astimezone(timezone.utc)
        created_at = current.isoformat()
        stamp = current.strftime("%Y%m%dT%H%M%S%fZ")
        filename = f"marginalia-{workspace.id}-{stamp}.zip"
        try:
            destination_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise BackupError(
                f"backup destination is not writable: {destination_dir}: {exc}"
            ) from exc
        destination = destination_dir / filename
        manifest = {
            "schema": self.SCHEMA,
            "created_at": created_at,
            "workspace": {
                "id": workspace.id,
                "name": workspace.name,
            },
            "deployment": self.deployment,
            "files": {
                name: {"sha256": _digest(content), "size": len(content)}
                for name, content in sorted(entries.items())
            },
        }
        fd, temporary_name = tempfile.mkstemp(
            dir=str(destination_dir),
            prefix=f".{filename}.",
            suffix=".tmp",
        )
        os.close(fd)
        temporary = Path(temporary_name)
        try:
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for name, content in sorted(entries.items()):
                    archive.writestr(name, content)
                archive.writestr(
                    "manifest.json",
                    json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                )
            with temporary.open("rb") as handle:
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
            archive_hash = _digest(destination.read_bytes())
            checksum = destination.with_suffix(destination.suffix + ".sha256")
            self._write_sidecar_atomic(
                checksum,
                f"{archive_hash}  {destination.name}\n",
            )
            verification = self.verify(destination)
        except (OSError, zipfile.BadZipFile, BackupError) as exc:
            temporary.unlink(missing_ok=True)
            destination.unlink(missing_ok=True)
            destination.with_suffix(destination.suffix + ".sha256").unlink(missing_ok=True)
            raise BackupError(f"cannot create verified backup: {exc}") from exc
        if verification["verified"]:
            self._enforce_retention(workspace.id, workspace.backup_retention_count)
        return {
            "workspace_id": workspace.id,
            "path": str(destination),
            "filename": destination.name,
            "sha256": archive_hash,
            "created_at": created_at,
            "file_count": len(entries),
            "size": destination.stat().st_size,
            **verification,
        }

    @staticmethod
    def _write_sidecar_atomic(path: Path, content: str) -> None:
        temporary = path.with_suffix(path.suffix + ".tmp")
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        except OSError:
            temporary.unlink(missing_ok=True)
            raise

    def _enforce_retention(self, workspace_id: str, retain: int) -> None:
        archives = self.list(workspace_id)
        for record in archives[retain:]:
            path = Path(record["path"])
            path.unlink(missing_ok=True)
            path.with_suffix(path.suffix + ".sha256").unlink(missing_ok=True)

    def list(self, workspace_id: str) -> list[dict[str, Any]]:
        directory = self.workspace_directory(workspace_id)
        if not directory.exists():
            return []
        records = []
        for path in sorted(
            directory.glob(f"marginalia-{workspace_id}-*.zip"),
            reverse=True,
        ):
            records.append(
                {
                    "filename": path.name,
                    "path": str(path),
                    "size": path.stat().st_size,
                    "created_at": datetime.fromtimestamp(
                        path.stat().st_mtime, tz=timezone.utc
                    ).isoformat(),
                }
            )
        return records

    def resolve_archive(self, workspace_id: str, filename: str) -> Path:
        if Path(filename).name != filename or not filename.endswith(".zip"):
            raise BackupError("invalid backup filename")
        if not filename.startswith(f"marginalia-{workspace_id}-"):
            raise BackupError("backup filename does not belong to this workspace")
        path = (self.workspace_directory(workspace_id) / filename).resolve()
        if not path.is_file():
            raise BackupError(f"backup not found: {filename}")
        return path

    def _verify_checksum(self, path: Path) -> dict[str, Any]:
        try:
            checksum_path = path.with_suffix(path.suffix + ".sha256")
            outer_checksum_verified = False
            if checksum_path.exists():
                checksum_parts = checksum_path.read_text(encoding="utf-8").split()
                if len(checksum_parts) != 2 or checksum_parts[1] != path.name:
                    raise BackupError("invalid archive checksum sidecar")
                if checksum_parts[0] != _digest(path.read_bytes()):
                    raise BackupError("archive checksum does not match its sidecar")
                outer_checksum_verified = True
            with zipfile.ZipFile(path, "r") as archive:
                names = set(archive.namelist())
                if "manifest.json" not in names:
                    raise BackupError("backup manifest is missing")
                manifest = json.loads(archive.read("manifest.json"))
                if manifest.get("schema") != self.SCHEMA:
                    raise BackupError("unsupported backup schema")
                expected = manifest.get("files", {})
                if set(expected) != names - {"manifest.json"}:
                    raise BackupError("backup file list does not match its manifest")
                for name, record in expected.items():
                    pure = PurePosixPath(name)
                    if pure.is_absolute() or ".." in pure.parts:
                        raise BackupError(f"unsafe backup member: {name}")
                    content = archive.read(name)
                    if len(content) != record["size"] or _digest(content) != record["sha256"]:
                        raise BackupError(f"backup checksum mismatch: {name}")
                library = LibraryState.model_validate_json(archive.read("payload/library.json"))
        except (OSError, zipfile.BadZipFile, json.JSONDecodeError, ValueError) as exc:
            raise BackupError(f"backup verification failed: {exc}") from exc
        return {
            **_verification_policy(self.data_root),
            "path": str(path),
            "schema": manifest["schema"],
            "workspace_id": library.default_workspace_id,
            "project_count": len(library.projects),
            "conversation_count": len(library.conversations),
            "file_count": len(expected),
            "outer_checksum_verified": outer_checksum_verified,
        }

    def verify(self, path: Path) -> dict[str, Any]:
        return self.restore_test(path)

    @staticmethod
    def _restore_member_path(target: Path, name: str) -> Path | None:
        pure = PurePosixPath(name)
        parts = pure.parts
        if parts[:1] != ("payload",):
            return None
        if parts[1:] == ("library.json",):
            return shared_root(target) / "library.json"
        if parts[1:2] == ("contexts",) and len(parts) >= 4:
            return contexts_root(target) / Path(*parts[2:])
        if parts[1:2] == ("snapshots",) and len(parts) >= 4:
            return shared_root(target) / "snapshots" / Path(*parts[2:])
        if parts[1:] == ("operations", "unsupported-writers.json"):
            return application_root(target) / "unsupported-writers.json"
        if parts[1:3] == ("operations", "native-writer-intents") and len(parts) >= 4:
            return application_root(target) / "native-writer-intents" / Path(*parts[3:])
        if parts[1:2] == ("operations",) and len(parts) == 3:
            return shared_root(target) / parts[2]
        if parts[1:2] == ("shared",) and len(parts) >= 4:
            return contexts_root(target) / Path(*parts[2:])
        return None

    def restore(self, path: Path, *, target_data_root: Path) -> dict[str, Any]:
        """Restore into an empty target only; never overwrite an existing service."""
        verification = self._verify_checksum(path)
        target = target_data_root.resolve()
        if target.exists() and any(target.iterdir()):
            raise BackupError(f"restore target must be empty: {target}")
        target.mkdir(parents=True, exist_ok=True)
        try:
            with zipfile.ZipFile(path, "r") as archive:
                for name in archive.namelist():
                    destination = self._restore_member_path(target, name)
                    if destination is None:
                        continue
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(archive.read(name))
                    if (
                        destination.name == "unsupported-writers.json"
                        or "native-writer-intents" in destination.parts
                    ):
                        os.chmod(destination, 0o600)
        except (OSError, zipfile.BadZipFile) as exc:
            raise BackupError(f"restore failed: {exc}") from exc
        return {**verification, "restored_to": str(target)}

    def restore_test(self, path: Path) -> dict[str, Any]:
        """Rebuild in a temporary root and parse real library/session records."""
        try:
            return self._restore_test(path)
        except BackupError:
            raise
        except Exception as exc:
            raise BackupError(f"restore validation failed: {exc}") from exc

    def _restore_test(self, path: Path) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="marginalia-restore-test-") as directory:
            target = Path(directory)
            result = self.restore(path, target_data_root=target)
            writer_lock = WriterLock(target, create=True)
            with writer_lock.shared():
                pass
            library = LibraryStore(
                shared_root(target) / "library.json",
                default_context_id=self.default_context_id,
                writer_lock=writer_lock,
            )
            state = library.snapshot()
            canon_promotions_reconciled = 0
            session_deletions_reconciled = 0
            for project in state.projects.values():
                context_root = contexts_root(target) / project.context_id
                journal_path = context_root / "marginalia" / "canon-promotions.json"
                if journal_path.exists():
                    intents = json.loads(journal_path.read_text(encoding="utf-8")).get(
                        "intents", {}
                    )
                    if intents:
                        review_store = CanonReviewStore(
                            context_root / "marginalia" / "canon-review.json",
                            project_id=project.id,
                            writer_lock=writer_lock,
                        )
                        CanonPromotionStore(context_root, review_store, writer_lock).reconcile()
                        canon_promotions_reconciled += len(intents)
                deleted_dir = context_root / "sessions" / ".deleted"
                if deleted_dir.exists():
                    tombstones = list(deleted_dir.glob("*.json"))
                    if tombstones:
                        SessionStore(
                            context_root / "sessions", writer_lock=writer_lock
                        ).reconcile_deletions(library.has_conversation)
                        session_deletions_reconciled += len(tombstones)

            messages = 0
            sessions = 0
            loaded_session_ids: set[str] = set()
            artifacts = 0
            manuscript_nodes = 0
            canon_reviews = 0
            snapshots = 0
            for project in state.projects.values():
                context_root = contexts_root(target) / project.context_id
                if not context_root.is_dir() and any(
                    record.project_id == project.id for record in state.conversations.values()
                ):
                    raise BackupError(f"project context directory is missing: {context_root}")
                sessions_dir = context_root / "sessions"
                session_store = SessionStore(sessions_dir, writer_lock=writer_lock)
                project_sessions: dict[str, ChatSession] = {}
                for session_path in sessions_dir.glob("*.json"):
                    session = ChatSession.from_dict(json.loads(session_path.read_text()))
                    if session.context_id != project.context_id:
                        raise BackupError(f"session project context mismatch: {session.id}")
                    if session_path != session_store._session_path(session.id):
                        raise BackupError(
                            f"session filename does not match its identity: {session.id}"
                        )
                    if session.id in loaded_session_ids:
                        raise BackupError(f"duplicate session identity: {session.id}")
                    if session_store.get(session.id) is None:
                        raise BackupError(f"session cannot be reopened: {session.id}")
                    project_sessions[session.id] = session
                    sessions += 1
                    messages += len(session.messages)
                    loaded_session_ids.add(session.id)
                artifact_index = (
                    context_root / ".governor" / ".governor" / "artifacts" / "index.json"
                )
                artifact_ids: set[str] = set()
                if artifact_index.exists():
                    artifact_store = ArtifactStore(
                        context_root / ".governor", writer_lock=writer_lock
                    )
                    summaries, _ = artifact_store.list_all()
                    artifacts += len(summaries)
                    for summary in summaries:
                        meta, _, _ = artifact_store.get(summary.id)
                        artifact_ids.add(meta.id)
                        versions = {version.version for version in meta.versions}
                        for version in meta.versions:
                            content = artifact_store.get_version(meta.id, version.version)
                            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
                            if digest != version.content_hash:
                                raise BackupError(
                                    f"artifact content hash mismatch: {meta.id} v{version.version}"
                                )
                        working_copy, base_version = artifact_store.get_working_copy(meta.id)
                        if base_version is not None and base_version not in versions:
                            raise BackupError(
                                f"working copy base version is missing: {meta.id} v{base_version}"
                            )
                        if meta.working_copy_updated_at is not None and working_copy is None:
                            raise BackupError(f"working copy content is missing: {meta.id}")
                manuscript_path = context_root / "marginalia" / "manuscript.json"
                if manuscript_path.exists():
                    nodes, _ = ManuscriptStore(
                        manuscript_path, writer_lock=writer_lock
                    ).list_nodes()
                    manuscript_nodes += len(nodes)
                    missing_artifacts = {
                        node.artifact_id
                        for node in nodes
                        if node.artifact_id and node.artifact_id not in artifact_ids
                    }
                    if missing_artifacts:
                        raise BackupError(
                            "restore has missing manuscript artifacts: "
                            + ", ".join(sorted(missing_artifacts))
                        )
                review_path = context_root / "marginalia" / "canon-review.json"
                if review_path.exists():
                    review_items = CanonReviewStore(
                        review_path, project_id=project.id, writer_lock=writer_lock
                    ).list(status="all")
                    canon_reviews += len(review_items)
                    registry = create_registry(context_root / ".governor", writer_lock=writer_lock)
                    for item in review_items:
                        if item.status == "accepted" and (
                            not item.promoted_to or registry.get(item.promoted_to) is None
                        ):
                            raise BackupError(
                                f"canon review {item.id} has a missing promoted anchor: "
                                f"{item.promoted_to}"
                            )
                context_store = ContextSummaryStore(context_root)
                if context_store.policy_path.exists():
                    context_store.policy()
                for session in project_sessions.values():
                    if context_store.summary_path(session.id).exists():
                        context_store.load(session)
                    if context_store.work_path(session.id).exists():
                        context_store.load_work(session.id)
                project_path = context_root / "marginalia" / "project.json"
                if project_path.exists():
                    CreativeProjectStore(context_root, project.context_id).get()
                PromptDraftStore(context_root, project.context_id).validate()
                snapshot_index = target / "marginalia" / "snapshots" / project.id / "index.json"
                if snapshot_index.exists():
                    snapshot_store = ProjectSnapshotStore(
                        target / "marginalia" / "snapshots",
                        project_id=project.id,
                    )
                    project_snapshots = snapshot_store.list()
                    snapshots += len(project_snapshots)
                    for snapshot in project_snapshots:
                        snapshot_store.get(snapshot.id)
                for database_path in context_root.rglob("*.sqlite"):
                    connection = sqlite3.connect(database_path)
                    try:
                        integrity = connection.execute("PRAGMA integrity_check").fetchone()
                        if integrity is None or integrity[0] != "ok":
                            raise BackupError(
                                f"restored SQLite integrity check failed: {database_path}"
                            )
                    finally:
                        connection.close()
                    if database_path.name == "generation.sqlite":
                        GenerationStore(database_path, writer_lock=writer_lock)
                    elif database_path.name == "executor-attempts.sqlite":
                        ExecutorAttemptStore(database_path, writer_lock=writer_lock)
            missing_sessions = set(state.conversations) - loaded_session_ids
            if missing_sessions:
                raise BackupError(
                    "restore is missing conversation files: " + ", ".join(sorted(missing_sessions))
                )
            for json_path in target.rglob("*.json"):
                json.loads(json_path.read_text(encoding="utf-8"))
            from gov_webui.ops import migration_preflight

            preflight = migration_preflight(
                data_root=target,
                default_context_id=self.default_context_id,
            )
            if not preflight["ready"]:
                raise BackupError("restore preflight failed: " + "; ".join(preflight["errors"]))
            policy = backup_coordination_status(target)
            return {
                **result,
                **policy,
                "verified": policy["capture_protocol_ready"],
                "restore_tested": True,
                "workspace_count": len(state.workspaces),
                "sessions_loaded": sessions,
                "messages_loaded": messages,
                "artifacts_loaded": artifacts,
                "manuscript_nodes_loaded": manuscript_nodes,
                "canon_reviews_loaded": canon_reviews,
                "snapshots_loaded": snapshots,
                "canon_promotions_reconciled": canon_promotions_reconciled,
                "session_deletions_reconciled": session_deletions_reconciled,
                "untracked_session_files": len(loaded_session_ids - set(state.conversations)),
            }

    def backup_root_status(self) -> dict[str, Any]:
        """Report configuration/mount state without creating a probe file."""
        exists = self.backup_root.exists()
        read_only = None
        if exists:
            try:
                read_only = bool(os.statvfs(self.backup_root).f_flag & os.ST_RDONLY)
            except OSError:
                read_only = None
        mount = self._mount_info()
        remote = bool(
            mount
            and (
                mount["filesystem_type"] in {"nfs", "nfs4", "cifs", "smb3"}
                or mount["filesystem_type"].startswith("fuse.sshfs")
            )
        )
        writable = exists and os.access(self.backup_root, os.W_OK) and not read_only
        return {
            "path": str(self.backup_root),
            "exists": exists,
            "writable": writable,
            "read_only": read_only,
            "filesystem_type": mount["filesystem_type"] if mount else None,
            "mount_source": mount["source"] if mount else None,
            "remote": remote,
            "require_remote": self.require_remote,
            "usable": writable and (remote or not self.require_remote),
            "free_bytes": shutil.disk_usage(self.backup_root).free if exists else None,
        }

    def _mount_info(self) -> dict[str, str] | None:
        """Find the longest enclosing Linux mount without probing it with writes."""
        try:
            lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines()
        except OSError:
            return None
        candidates: list[tuple[int, dict[str, str]]] = []
        for line in lines:
            try:
                left, right = line.split(" - ", 1)
                left_fields = left.split()
                right_fields = right.split()
                mount_point = Path(
                    left_fields[4]
                    .replace("\\040", " ")
                    .replace("\\011", "\t")
                    .replace("\\134", "\\")
                )
                self.backup_root.relative_to(mount_point)
                candidates.append(
                    (
                        len(mount_point.parts),
                        {
                            "mount_point": str(mount_point),
                            "filesystem_type": right_fields[0],
                            "source": right_fields[1],
                        },
                    )
                )
            except (IndexError, ValueError):
                continue
        return max(candidates, key=lambda item: item[0])[1] if candidates else None
