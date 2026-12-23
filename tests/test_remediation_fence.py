"""Bounded local SQLite/process-observation fixtures; no service mutations."""

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sqlite3

import pytest

from gov_webui import remediation_fence as module
from gov_webui.remediation_fence import (
    FenceRefusal,
    FenceTransition,
    InventoryLimits,
    NativeDispatchInventory,
    StoppedContainer,
    StoppedProducers,
    sqlite_schema_digest,
)

D = "sha256:" + "a" * 64
IDS = {
    r: str(i) * 64
    for i, r in enumerate(("web", "synthetic", "generation", "provider", "backup"), 1)
}
IDENTITY = dict(
    application_id=0x41475001,
    application_name="ag-providerd",
    schema_name="ag-store-event-v1",
    schema_version=2,
    schema_digest=D,
)


def stopped(role):
    return StoppedContainer(role, IDS[role], D, False, 0, True, (), True, D)


def producers():
    return StoppedProducers(
        *(stopped(x) for x in ("web", "synthetic", "generation")), IDS["provider"], D, D, D
    )


def state_digest(raw):
    domain = b"ag-store-materialized-state-v1"
    return (
        "sha256:"
        + hashlib.sha256(
            b"ag-ng\x00digest\x00v1\x00"
            + len(domain).to_bytes(16, "big")
            + domain
            + len(raw).to_bytes(16, "big")
            + raw
        ).hexdigest()
    )


def add(connection, index, phase="reserved", mutate=None):
    dispatch = "sha256:" + f"{index:064x}"
    entity = "provider-dispatch-" + dispatch[7:]
    states = {
        "reserved": {"state": "reserved"},
        "available": {
            "state": "available",
            "exact_event_stream": D,
            "event_stream": "e30=",
            "sanitized_headers": [],
            "protocol_terminal": False,
        },
        "acknowledged": {
            "state": "acknowledged",
            "exact_event_stream": D,
            "byte_length": 2,
            "governor_custody_record": D,
            "acknowledgment_receipt": D,
            "acknowledged_at_unix_ms": 1,
        },
    }
    value = {
        "authority_domain": "fixture-domain",
        "epoch": 1,
        "provider_policy_digest": D,
        "dispatch": dispatch,
        "capability": D,
        "request_custody_record": D,
        "exact_request": D,
        "reserved_usage": {
            "requests": 1,
            "input_bytes": 1,
            "output_bytes": 1,
            "cost_microunits": 1,
        },
        "phase": states[phase],
    }
    if mutate:
        mutate(value)
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    digest = state_digest(raw)
    connection.execute("INSERT INTO events VALUES (?,?,?,?)", (index, entity, digest, D))
    connection.execute(
        "INSERT INTO materialized_state VALUES (?,?,?,?,?,?)", (entity, 1, raw, digest, index, D)
    )
    connection.execute("UPDATE chain_head SET sequence=?", (index,))
    connection.commit()


@pytest.fixture
def native(tmp_path):
    # Exact operator-pinned schema for this local fixture, not a claim that a
    # fabricated database is a live native service or a full chain verifier.
    path = tmp_path / "provider.sqlite"
    connection = sqlite3.connect(path)
    connection.executescript("""
      CREATE TABLE store_identity(singleton INTEGER PRIMARY KEY,application_id INTEGER,application_name TEXT,schema_name TEXT,schema_version INTEGER,schema_digest TEXT);
      CREATE TABLE chain_head(singleton INTEGER PRIMARY KEY,sequence INTEGER,digest TEXT);
      CREATE TABLE events(sequence INTEGER PRIMARY KEY,entity_id TEXT,state_digest TEXT,event_digest TEXT);
      CREATE TABLE materialized_state(entity_id TEXT PRIMARY KEY,revision INTEGER,state_jcs BLOB,state_digest TEXT,last_event_sequence INTEGER,last_event_digest TEXT);
    """)
    connection.execute("INSERT INTO store_identity VALUES (1,?,?,?,?,?)", tuple(IDENTITY.values()))
    connection.execute("INSERT INTO chain_head VALUES (1,0,?)", (D,))
    connection.commit()
    schema = sqlite_schema_digest(connection)
    yield path, connection, schema
    connection.close()


def inspect(native, **kwargs):
    path, _, schema = native
    return NativeDispatchInventory.inspect(
        path,
        expected_identity=IDENTITY,
        expected_sqlite_schema_sha256=schema,
        producers=producers(),
        **kwargs,
    )


def test_complete_empty_and_mixed_terminal_inventory_no_state_changes(native):
    path, c, _ = native
    assert inspect(native).execution_terminal
    add(c, 1, "available")
    add(c, 2, "acknowledged")
    before = {p.name: p.read_bytes() for p in path.parent.iterdir()}
    proof = inspect(native, limits=InventoryLimits(page_rows=1))
    assert proof.complete and proof.execution_terminal
    assert (proof.dispatch_count, proof.available_count, proof.acknowledged_count) == (2, 1, 1)
    assert {p.name: p.read_bytes() for p in path.parent.iterdir()} == before
    assert "e30=" not in json.dumps(proof.__dict__) and "fixture-domain" not in json.dumps(
        proof.__dict__
    )


def test_reserved_remains_unproved_and_never_rewritten(native):
    _, c, _ = native
    add(c, 1)
    first = inspect(native)
    second = inspect(native)
    assert not first.execution_terminal and first.reserved_count == 1
    assert first == second
    assert (
        c.execute(
            "SELECT json_extract(CAST(state_jcs AS TEXT),'$.phase.state') FROM materialized_state"
        ).fetchone()[0]
        == "reserved"
    )


@pytest.mark.parametrize(
    "limits",
    [
        InventoryLimits(max_rows=1),
        InventoryLimits(max_state_bytes=1),
        InventoryLimits(max_total_state_bytes=1),
    ],
)
def test_inventory_exhaustion_refuses_truncation(native, limits):
    _, c, _ = native
    add(c, 1)
    add(c, 2)
    with pytest.raises(FenceRefusal, match="bound"):
        inspect(native, limits=limits)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_rows": True},
        {"page_rows": 0},
        {"max_seconds": float("nan")},
        {"max_seconds": float("inf")},
        {"max_state_bytes": 129 * 1024**2},
    ],
)
def test_invalid_resource_limits_fail_closed(kwargs):
    with pytest.raises(FenceRefusal):
        InventoryLimits(**kwargs).validate()


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE store_identity SET schema_version=3",
        "UPDATE store_identity SET application_name='agd'",
        "UPDATE chain_head SET digest='invalid'",
        "CREATE TABLE unexpected(value TEXT)",
    ],
)
def test_wrong_identity_or_schema_refuses(native, sql):
    _, c, _ = native
    c.execute(sql)
    c.commit()
    with pytest.raises(FenceRefusal):
        inspect(native)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE materialized_state SET state_digest='sha256:'||printf('%064d',0)",
        "UPDATE materialized_state SET last_event_digest='sha256:'||printf('%064d',0)",
        "UPDATE materialized_state SET last_event_sequence=99",
        "UPDATE materialized_state SET entity_id='provider-dispatch-bad'",
    ],
)
def test_corrupt_materialized_association_refuses(native, sql):
    _, c, _ = native
    add(c, 1)
    c.execute(sql)
    c.commit()
    with pytest.raises(FenceRefusal):
        inspect(native)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda x: x.update(dispatch="sha256:" + "b" * 64),
        lambda x: x.update(capability="wrong"),
        lambda x: x.update(unrecognized=True),
        lambda x: x["phase"].update(state="finished"),
        lambda x: x["phase"].update(unrecognized=True),
    ],
)
def test_digest_valid_but_invalid_dispatch_shape_refuses(native, mutation):
    _, c, _ = native
    add(c, 1, mutate=mutation)
    with pytest.raises(FenceRefusal):
        inspect(native)


def test_missing_database_creates_nothing(tmp_path):
    path = tmp_path / "absent.sqlite"
    before = list(tmp_path.iterdir())
    with pytest.raises(FenceRefusal):
        NativeDispatchInventory.inspect(
            path, expected_identity=IDENTITY, expected_sqlite_schema_sha256=D, producers=producers()
        )
    assert list(tmp_path.iterdir()) == before


def test_database_link_and_parent_link_refuse(native, tmp_path):
    path, _, schema = native
    link = tmp_path / "linked.sqlite"
    link.symlink_to(path)
    with pytest.raises(FenceRefusal):
        NativeDispatchInventory.inspect(
            link,
            expected_identity=IDENTITY,
            expected_sqlite_schema_sha256=schema,
            producers=producers(),
        )
    parent = tmp_path / "alias"
    parent.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(FenceRefusal):
        NativeDispatchInventory.inspect(
            parent / path.name,
            expected_identity=IDENTITY,
            expected_sqlite_schema_sha256=schema,
            producers=producers(),
        )


def test_live_wal_sees_committed_state_and_does_not_ignore_wal(native):
    path, c, _ = native
    c.execute("PRAGMA journal_mode=WAL")
    add(c, 1)
    assert Path(str(path) + "-wal").exists() and Path(str(path) + "-shm").exists()
    proof = inspect(native)
    assert proof.reserved_count == 1 and not proof.execution_terminal


def test_missing_wal_sidecar_refuses_before_sqlite_open(native, monkeypatch):
    path, c, _ = native
    c.execute("PRAGMA journal_mode=WAL")
    add(c, 1)
    c.close()
    assert not Path(str(path) + "-shm").exists()
    monkeypatch.setattr(
        module.sqlite3,
        "connect",
        lambda *a, **k: pytest.fail("must refuse before SQLite creates sidecars"),
    )
    with pytest.raises(FenceRefusal):
        inspect(native)
    assert not Path(str(path) + "-shm").exists()


def test_reader_snapshot_exhaustion_excludes_later_commit(native, monkeypatch):
    _, writer, _ = native
    writer.execute("PRAGMA journal_mode=WAL")
    add(writer, 1, "available")
    original = sqlite3.connect
    counts = [0]

    class Reader(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if "ORDER BY entity_id COLLATE BINARY LIMIT" in sql:
                counts[0] += 1
                if counts[0] == 2:
                    add(writer, 2)
            return super().execute(sql, *args, **kwargs)

    monkeypatch.setattr(
        module.sqlite3, "connect", lambda *a, **k: original(*a, **k, factory=Reader)
    )
    proof = inspect(native, limits=InventoryLimits(page_rows=1))
    assert proof.dispatch_count == 1 and proof.execution_terminal
    assert inspect(native).reserved_count == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"running": True},
        {"init_pid": 8},
        {"cgroup_empty": False},
        {"owned_pids": (99,)},
        {"boundary_verified": False},
    ],
)
def test_stopped_container_requires_full_original_process_boundary(changes):
    with pytest.raises(FenceRefusal):
        replace(stopped("generation"), **changes).validate()


def test_preserved_queue_is_not_inferred_from_stopped_process():
    with pytest.raises(FenceRefusal):
        replace(producers(), queued_custody_after="sha256:" + "b" * 64).validate()


def transition_to_generation():
    transition = FenceTransition(IDS, D)
    for role in ("web", "synthetic", "generation"):
        transition.observe_stopped(stopped(role))
    transition.bind_preserved_queue(D, D)
    return transition


def test_finite_sequence_accepts_preserved_queue_without_drain_or_new_dispatch(native):
    _, c, _ = native
    add(c, 1, "available")
    transition = transition_to_generation()
    proof = inspect(native)
    transition.observe_native(proof)
    for role in ("provider", "backup"):
        transition.observe_stopped(stopped(role))
    result = transition.replacement_proof(
        current_schema=D,
        candidate_schema=D,
        predecessor_schema=D,
        current_layout=D,
        candidate_layout=D,
        predecessor_layout=D,
        data_custody_before=D,
        data_custody_after=D,
    )
    assert result["replacement_eligible"] and result["queued_custody_sha256"] == D
    assert result["native_inventory_sha256"] == proof.digest


def test_stop_out_of_order_or_replacement_container_refuses():
    transition = FenceTransition(IDS, D)
    with pytest.raises(FenceRefusal):
        transition.observe_stopped(stopped("generation"))
    with pytest.raises(FenceRefusal):
        transition.observe_stopped(replace(stopped("web"), container_id="f" * 64))
    assert transition.phase == "admitted" and not transition.stopped


def test_reserved_native_refuses_provider_stop_and_can_observe_same_original_later(native):
    _, c, _ = native
    add(c, 1)
    transition = transition_to_generation()
    with pytest.raises(FenceRefusal):
        transition.observe_native(inspect(native))
    with pytest.raises(FenceRefusal):
        transition.observe_stopped(stopped("provider"))
    assert transition.phase == "generation_stopped"
    # Trusted local fixture changes only the original row to a native completion,
    # not replay/settlement by the observer. Its source event remains consistent.
    c.execute("DELETE FROM materialized_state")
    c.execute("DELETE FROM events")
    c.commit()
    add(c, 1, "available")
    transition.observe_native(inspect(native))
    assert transition.phase == "native_closed"


def test_inventory_different_producer_fence_refuses(native):
    proof = inspect(native)
    transition = transition_to_generation()
    with pytest.raises(FenceRefusal):
        transition.observe_native(replace(proof, producer_fence_sha256="sha256:" + "b" * 64))


@pytest.mark.parametrize(
    "field",
    [
        "candidate_schema",
        "predecessor_schema",
        "candidate_layout",
        "predecessor_layout",
        "data_custody_after",
    ],
)
def test_no_schema_layout_or_data_conversion_admitted(native, field):
    transition = transition_to_generation()
    transition.observe_native(inspect(native))
    for role in ("provider", "backup"):
        transition.observe_stopped(stopped(role))
    args = dict(
        current_schema=D,
        candidate_schema=D,
        predecessor_schema=D,
        current_layout=D,
        candidate_layout=D,
        predecessor_layout=D,
        data_custody_before=D,
        data_custody_after=D,
    )
    args[field] = "sha256:" + "b" * 64
    with pytest.raises(FenceRefusal):
        transition.replacement_proof(**args)


def test_partial_sequence_never_grants_replacement():
    transition = transition_to_generation()
    with pytest.raises(FenceRefusal):
        transition.replacement_proof(
            current_schema=D,
            candidate_schema=D,
            predecessor_schema=D,
            current_layout=D,
            candidate_layout=D,
            predecessor_layout=D,
            data_custody_before=D,
            data_custody_after=D,
        )
