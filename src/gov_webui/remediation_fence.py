"""Read-only native inventory and ordered household replacement proof.

This module has no stop/start/execute/deploy operation. Container observations
come from the fixed trusted controller, never incident/model statements. The
controller must retain the original stopped-container fence while inspecting
the original live provider. Queued work is preserved, not classified as closed.
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from urllib.parse import quote


class FenceRefusal(RuntimeError):
    """No replacement authority follows from an incomplete observation."""


_HEX = re.compile(r"[0-9a-f]{64}\Z")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_ROLES = ("web", "synthetic", "generation", "provider", "backup")
_IDENTITY = ("application_id", "application_name", "schema_name", "schema_version", "schema_digest")


def _canonical(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def _hash(value):
    return "sha256:" + hashlib.sha256(_canonical(value)).hexdigest()


def _digest(value):
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise FenceRefusal("invalid fixed digest")
    return value


@dataclass(frozen=True)
class StoppedContainer:
    """Exact native observations plus the admitted original cgroup boundary.

    `cgroup_empty` covers the original container's entire owned subtree,
    including setsid children. PID 0 or Docker Running=false alone is inadequate.
    A missing/reused cgroup needs a separately bound native retirement receipt.
    """

    role: str
    container_id: str
    image: str
    running: bool
    init_pid: int
    cgroup_empty: bool
    owned_pids: tuple[int, ...]
    boundary_verified: bool
    observation_sha256: str

    def validate(self):
        if (
            self.role not in _ROLES
            or not isinstance(self.container_id, str)
            or not _HEX.fullmatch(self.container_id)
        ):
            raise FenceRefusal("original container identity invalid")
        _digest(self.image)
        _digest(self.observation_sha256)
        if (
            self.running is not False
            or type(self.init_pid) is not int
            or self.init_pid != 0
            or self.cgroup_empty is not True
            or self.boundary_verified is not True
            or not isinstance(self.owned_pids, tuple)
            or self.owned_pids
        ):
            raise FenceRefusal("original container process boundary is not stopped")
        return self


@dataclass(frozen=True)
class StoppedProducers:
    web: StoppedContainer
    synthetic: StoppedContainer
    generation: StoppedContainer
    original_provider_container_id: str
    admitted_identity_sha256: str
    queued_custody_before: str
    queued_custody_after: str

    def validate(self):
        for role in ("web", "synthetic", "generation"):
            item = getattr(self, role)
            if not _stopped_type(item) or item.role != role:
                raise FenceRefusal("stopped producer role differs")
            item.validate()
        ids = [
            self.web.container_id,
            self.synthetic.container_id,
            self.generation.container_id,
            self.original_provider_container_id,
        ]
        if any(not isinstance(x, str) or not _HEX.fullmatch(x) for x in ids) or len(set(ids)) != 4:
            raise FenceRefusal("original producer/provider identities overlap")
        _digest(self.admitted_identity_sha256)
        _digest(self.queued_custody_before)
        _digest(self.queued_custody_after)
        if self.queued_custody_before != self.queued_custody_after:
            raise FenceRefusal("queued request/input custody changed during stop")
        return self

    @property
    def digest(self):
        self.validate()
        return _hash(asdict(self))


@dataclass(frozen=True)
class InventoryLimits:
    max_rows: int = 100_000
    page_rows: int = 256
    max_state_bytes: int = 96 * 1024**2
    max_total_state_bytes: int = 1024**3
    max_seconds: float = 10.0

    def validate(self):
        values = (self.max_rows, self.page_rows, self.max_state_bytes, self.max_total_state_bytes)
        if (
            any(type(x) is not int or x <= 0 for x in values)
            or self.max_rows > 1_000_000
            or self.page_rows > 10_000
            or self.max_state_bytes > 128 * 1024**2
            or self.max_total_state_bytes > 4 * 1024**3
            or type(self.max_seconds) not in (int, float)
            or not 0 < self.max_seconds <= 60
        ):
            raise FenceRefusal("inventory resource bound invalid")
        return self


@dataclass(frozen=True)
class NativeInventoryProof:
    producer_fence_sha256: str
    original_provider_container_id: str
    database_identity_sha256: str
    database_dev: int
    database_inode: int
    sqlite_schema_sha256: str
    chain_sequence: int
    chain_digest: str
    dispatch_count: int
    reserved_count: int
    available_count: int
    acknowledged_count: int
    inventory_sha256: str
    inspected_state_bytes: int
    complete: bool = True

    @property
    def execution_terminal(self):
        return self.complete is True and self.reserved_count == 0

    @property
    def digest(self):
        return _hash(asdict(self))


def sqlite_schema_digest(connection):
    """Operator-pinned current SQLite schema, not a model-selected descriptor."""
    rows = connection.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"
    ).fetchall()
    if len(rows) > 128 or sum(len(str(x).encode()) for row in rows for x in row) > 128 * 1024:
        raise FenceRefusal("native schema descriptor exceeds bound")
    return _hash(rows)


def _file_identity(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise FenceRefusal("native database/sidecar must be an ordinary single-link file")
    return (info.st_dev, info.st_ino)


class NativeDispatchInventory:
    """Complete content-free census, read-only, with no provider RPC.

    The pathname and its ancestors must be operator-owned stable installation
    paths: concurrent pathname replacement is outside native append-only writer
    operation and is refused when observed. One SQLite transaction includes WAL
    state; immutable=1 is never used. Live WAL/SHM must already exist. SQLite may
    acquire native read locks; this does not mean zero filesystem metadata I/O.
    Stored state digests and exact event association are checked; this is not a
    replacement for the native full-chain verifier or upstream cancellation.
    """

    @staticmethod
    def inspect(
        database: Path,
        *,
        expected_identity: dict,
        expected_sqlite_schema_sha256: str,
        producers: StoppedProducers,
        limits: InventoryLimits = InventoryLimits(),
    ):
        producers.validate()
        limits.validate()
        _digest(expected_sqlite_schema_sha256)
        if (
            not isinstance(expected_identity, dict)
            or set(expected_identity) != set(_IDENTITY)
            or expected_identity["application_id"] != 0x41475001
            or expected_identity["application_name"] != "ag-providerd"
            or expected_identity["schema_name"] != "ag-store-event-v1"
            or expected_identity["schema_version"] != 2
        ):
            raise FenceRefusal("native provider store identity descriptor invalid")
        _digest(expected_identity["schema_digest"])
        database = Path(database)
        if not database.is_absolute() or ".." in database.parts:
            raise FenceRefusal("native database path must be fixed and absolute")
        parent_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        fd = None
        connection = None
        deadline = time.monotonic() + limits.max_seconds

        def bounded():
            if time.monotonic() >= deadline:
                raise FenceRefusal("native inventory deadline exceeded")

        try:
            for part in database.parts[1:-1]:
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
                )
                os.close(parent_fd)
                parent_fd = child
            fd = os.open(database.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise FenceRefusal("native database is not a single-link regular file")
            bound_parent = Path(f"/proc/self/fd/{parent_fd}")
            held_path = bound_parent / database.name
            initial = _file_identity(held_path)
            if initial != (info.st_dev, info.st_ino):
                raise FenceRefusal("native database pathname replaced")
            # Header journal version 2 denotes WAL. Refuse sidecar creation.
            header = os.pread(fd, 100, 0)
            if len(header) != 100 or header[:16] != b"SQLite format 3\x00":
                raise FenceRefusal("native database header invalid")
            sidecars = {}
            if header[18:20] == b"\x02\x02":
                for suffix in ("-wal", "-shm"):
                    path = bound_parent / (database.name + suffix)
                    sidecars[path] = _file_identity(path)
            connection = sqlite3.connect(
                "file:" + quote(str(held_path), safe="/") + "?mode=ro",
                uri=True,
                timeout=min(1.0, limits.max_seconds),
            )
            connection.execute("PRAGMA query_only=ON")
            connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            connection.execute("BEGIN")
            bounded()
            identity_rows = connection.execute(
                "SELECT application_id,application_name,schema_name,schema_version,schema_digest FROM store_identity WHERE singleton=1"
            ).fetchall()
            if (
                len(identity_rows) != 1
                or dict(zip(_IDENTITY, identity_rows[0])) != expected_identity
            ):
                raise FenceRefusal("native database identity differs")
            if connection.execute("SELECT count(*) FROM store_identity").fetchone()[0] != 1:
                raise FenceRefusal("native identity is not unique")
            schema = sqlite_schema_digest(connection)
            if schema != expected_sqlite_schema_sha256:
                raise FenceRefusal("native SQLite schema differs")
            heads = connection.execute(
                "SELECT sequence,digest FROM chain_head WHERE singleton=1"
            ).fetchall()
            if (
                len(heads) != 1
                or connection.execute("SELECT count(*) FROM chain_head").fetchone()[0] != 1
            ):
                raise FenceRefusal("native chain head missing or ambiguous")
            sequence, chain_digest = heads[0]
            if type(sequence) is not int or sequence < 0:
                raise FenceRefusal("native sequence invalid")
            _digest(chain_digest)
            cursor = ""
            counts = dict(reserved=0, available=0, acknowledged=0)
            total = 0
            size = 0
            aggregate = hashlib.sha256(b"marginalia.native-inventory/v1\x00")
            while True:
                bounded()
                rows = connection.execute(
                    """SELECT rowid,entity_id,revision,length(state_jcs),state_digest,
                    last_event_sequence,last_event_digest FROM materialized_state
                    WHERE substr(entity_id,1,18)='provider-dispatch-' AND entity_id COLLATE BINARY>?
                    ORDER BY entity_id COLLATE BINARY LIMIT ?""",
                    (cursor, limits.page_rows),
                ).fetchall()
                if not rows:
                    break
                for (
                    rowid,
                    entity,
                    revision,
                    byte_length,
                    state_digest,
                    event_sequence,
                    event_digest,
                ) in rows:
                    bounded()
                    total += 1
                    size += byte_length
                    if (
                        total > limits.max_rows
                        or not 0 < byte_length <= limits.max_state_bytes
                        or size > limits.max_total_state_bytes
                    ):
                        raise FenceRefusal("native inventory exceeds admitted row/byte bound")
                    if (
                        not _HEX.fullmatch(entity[18:])
                        or revision <= 0
                        or not 0 < event_sequence <= sequence
                    ):
                        raise FenceRefusal("native dispatch identity/revision invalid")
                    _digest(state_digest)
                    _digest(event_digest)
                    associated = connection.execute(
                        "SELECT entity_id,state_digest,event_digest FROM events WHERE sequence=?",
                        (event_sequence,),
                    ).fetchall()
                    if associated != [(entity, state_digest, event_digest)]:
                        raise FenceRefusal("native materialized state event association differs")
                    domain = b"ag-store-materialized-state-v1"
                    hashed = hashlib.sha256(
                        b"ag-ng\x00digest\x00v1\x00"
                        + len(domain).to_bytes(16, "big")
                        + domain
                        + byte_length.to_bytes(16, "big")
                    )
                    with connection.blobopen(
                        "materialized_state", "state_jcs", rowid, readonly=True
                    ) as blob:
                        while True:
                            bounded()
                            chunk = blob.read(65536)
                            if not chunk:
                                break
                            hashed.update(chunk)
                    if "sha256:" + hashed.hexdigest() != state_digest:
                        raise FenceRefusal("native state bytes differ from stored digest")
                    projected = connection.execute(
                        """SELECT json_extract(CAST(state_jcs AS TEXT),'$.dispatch'),
                        json_extract(CAST(state_jcs AS TEXT),'$.phase.state'),
                        json_extract(CAST(state_jcs AS TEXT),'$.capability'),
                        json_extract(CAST(state_jcs AS TEXT),'$.request_custody_record'),
                        json_extract(CAST(state_jcs AS TEXT),'$.exact_request')
                        FROM materialized_state WHERE rowid=?""",
                        (rowid,),
                    ).fetchone()
                    dispatch, phase, capability, request_custody, exact_request = projected
                    if dispatch != "sha256:" + entity[18:] or phase not in counts:
                        raise FenceRefusal("native dispatch phase/binding invalid")
                    top_keys = connection.execute(
                        "SELECT key FROM materialized_state,json_each(CAST(state_jcs AS TEXT)) WHERE materialized_state.rowid=?",
                        (rowid,),
                    ).fetchall()
                    expected_keys = {
                        "authority_domain",
                        "epoch",
                        "provider_policy_digest",
                        "dispatch",
                        "capability",
                        "request_custody_record",
                        "exact_request",
                        "reserved_usage",
                        "phase",
                    }
                    if (
                        len(top_keys) != len(expected_keys)
                        or {x[0] for x in top_keys} != expected_keys
                    ):
                        raise FenceRefusal(
                            "native dispatch state has unknown/duplicate/missing fields"
                        )
                    phase_keys = connection.execute(
                        "SELECT key FROM materialized_state,json_each(CAST(state_jcs AS TEXT),'$.phase') WHERE materialized_state.rowid=?",
                        (rowid,),
                    ).fetchall()
                    expected_phase = {
                        "reserved": {"state"},
                        "available": {
                            "state",
                            "exact_event_stream",
                            "event_stream",
                            "sanitized_headers",
                            "protocol_terminal",
                        },
                        "acknowledged": {
                            "state",
                            "exact_event_stream",
                            "byte_length",
                            "governor_custody_record",
                            "acknowledgment_receipt",
                            "acknowledged_at_unix_ms",
                        },
                    }[phase]
                    if (
                        len(phase_keys) != len(expected_phase)
                        or {x[0] for x in phase_keys} != expected_phase
                    ):
                        raise FenceRefusal("native phase has unknown/duplicate/missing fields")
                    for value in (capability, request_custody, exact_request):
                        _digest(value)
                    counts[phase] += 1
                    aggregate.update(
                        _canonical(
                            [entity, revision, state_digest, event_sequence, event_digest, phase]
                        )
                    )
                    aggregate.update(b"\n")
                    cursor = entity
            # Exact exhaustion, not a limited/truncated empty-looking sample.
            bounded()
            if _file_identity(held_path) != initial or any(
                _file_identity(p) != i for p, i in sidecars.items()
            ):
                raise FenceRefusal("native database/sidecar pathname replaced during inventory")
            return NativeInventoryProof(
                producers.digest,
                producers.original_provider_container_id,
                _hash(expected_identity),
                info.st_dev,
                info.st_ino,
                schema,
                sequence,
                chain_digest,
                total,
                counts["reserved"],
                counts["available"],
                counts["acknowledged"],
                "sha256:" + aggregate.hexdigest(),
                size,
            )
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            raise FenceRefusal("native read-only inventory unavailable or invalid") from exc
        finally:
            if connection is not None:
                connection.close()
            if fd is not None:
                os.close(fd)
            os.close(parent_fd)


@dataclass
class FenceTransition:
    """Ordered proof checker only. It never changes a service or durable state."""

    admitted: dict[str, str]
    admitted_identity_sha256: str
    phase: str = field(default="admitted", init=False)
    stopped: dict[str, StoppedContainer] = field(default_factory=dict, init=False)
    producers: StoppedProducers | None = field(default=None, init=False)
    inventory: NativeInventoryProof | None = field(default=None, init=False)

    def __post_init__(self):
        if (
            set(self.admitted) != set(_ROLES)
            or len(set(self.admitted.values())) != 5
            or any(not isinstance(x, str) or not _HEX.fullmatch(x) for x in self.admitted.values())
        ):
            raise FenceRefusal("fixed five original service identities required")
        _digest(self.admitted_identity_sha256)
        self.admitted = dict(self.admitted)

    def observe_stopped(self, observation: StoppedContainer):
        if not _stopped_type(observation):
            raise FenceRefusal("unknown original retirement proof type")
        observation.validate()
        expected = {
            "admitted": "web",
            "web_stopped": "synthetic",
            "synthetic_stopped": "generation",
            "native_closed": "provider",
            "provider_stopped": "backup",
        }.get(self.phase)
        if (
            observation.role != expected
            or observation.container_id != self.admitted[observation.role]
        ):
            raise FenceRefusal("stop observation is out of order or not the original container")
        self.stopped[observation.role] = observation
        self.phase = observation.role + "_stopped"

    def bind_preserved_queue(self, before: str, after: str):
        if self.phase != "generation_stopped":
            raise FenceRefusal("generation process fence required")
        self.producers = StoppedProducers(
            *(self.stopped[x] for x in ("web", "synthetic", "generation")),
            self.admitted["provider"],
            self.admitted_identity_sha256,
            before,
            after,
        ).validate()
        return self.producers

    def observe_native(self, proof: NativeInventoryProof):
        if (
            self.phase != "generation_stopped"
            or self.producers is None
            or not isinstance(proof, NativeInventoryProof)
            or proof.producer_fence_sha256 != self.producers.digest
            or proof.original_provider_container_id != self.admitted["provider"]
            or proof.complete is not True
            or proof.dispatch_count
            != proof.reserved_count + proof.available_count + proof.acknowledged_count
            or any(
                type(x) is not int or x < 0
                for x in (
                    proof.dispatch_count,
                    proof.reserved_count,
                    proof.available_count,
                    proof.acknowledged_count,
                )
            )
        ):
            raise FenceRefusal("native inventory is not bound to the retained producer fence")
        if not proof.execution_terminal:
            raise FenceRefusal("native Reserved execution remains unproved")
        self.inventory = proof
        self.phase = "native_closed"

    def replacement_proof(
        self,
        *,
        current_schema: str,
        candidate_schema: str,
        predecessor_schema: str,
        current_layout: str,
        candidate_layout: str,
        predecessor_layout: str,
        data_custody_before: str,
        data_custody_after: str,
    ):
        if self.phase != "backup_stopped" or self.inventory is None:
            raise FenceRefusal("complete original service process fence required")
        for x in (
            current_schema,
            candidate_schema,
            predecessor_schema,
            current_layout,
            candidate_layout,
            predecessor_layout,
            data_custody_before,
            data_custody_after,
        ):
            _digest(x)
        if (
            current_schema != candidate_schema
            or current_schema != predecessor_schema
            or current_layout != candidate_layout
            or current_layout != predecessor_layout
            or data_custody_before != data_custody_after
        ):
            raise FenceRefusal(
                "replacement/rollback requires unchanged schema, layout and data custody"
            )
        return {
            "schema": "marginalia.household-replacement-proof/v1",
            "execution_terminal": True,
            "replacement_eligible": True,
            "admitted_identity_sha256": self.admitted_identity_sha256,
            "stopped_containers": {r: asdict(self.stopped[r]) for r in _ROLES},
            "producer_fence_sha256": self.producers.digest,
            "native_inventory_sha256": self.inventory.digest,
            "queued_custody_sha256": self.producers.queued_custody_after,
            "schema_sha256": current_schema,
            "layout_sha256": current_layout,
            "data_custody_sha256": data_custody_after,
        }


def _stopped_type(value):
    # Keep the existing physical-cgroup branch unchanged. The alternative is a
    # distinct receipt; it never sets cgroup_empty=True without observation.
    from gov_webui.remediation_retirement import NamespaceStoppedContainer

    return isinstance(value, (StoppedContainer, NamespaceStoppedContainer))
