from pathlib import Path
import json
import os
import sqlite3
from types import SimpleNamespace
import pytest
import gov_webui.household_cut as cut


@pytest.fixture
def initialized(tmp_path):
    root = tmp_path / "app"
    root.mkdir(mode=0o755)
    m = root / ".marginalia"
    m.mkdir(mode=0o700)
    (m / "contexts").mkdir()
    (m / "shared").mkdir()
    (m / "state-layout.json").write_text(
        json.dumps(
            {
                "schema": "marginalia.state-layout/v1",
                "contexts": "/data/.marginalia/contexts",
                "shared": "/data/.marginalia/shared",
                "legacy_context_link": "/data/.governor",
                "legacy_shared_link": "/data/marginalia",
            }
        )
    )
    (m / "shared/library.json").write_text(json.dumps({"schema_version": 2}))
    (root / ".governor").symlink_to("/data/.marginalia/contexts")
    (root / "marginalia").symlink_to("/data/.marginalia/shared")
    (m / "contexts/a").mkdir()
    (m / "contexts/a/marginalia").mkdir()
    p = m / "contexts/a/marginalia/generation.sqlite"
    with sqlite3.connect(p) as c:
        c.execute(
            "CREATE TABLE logical_request(id TEXT,project_id TEXT,session_id TEXT,client_request_id TEXT,request_json TEXT,status TEXT)"
        )
        c.execute(
            "INSERT INTO logical_request VALUES(?,?,?,?,?,?)",
            (
                "request",
                "project",
                "session",
                "client",
                json.dumps(
                    {"messages": [{"role": "user", "content": "local ordinary fixture input"}]}
                ),
                "queued",
            ),
        )
    (m / "contexts/a/marginalia/incident").write_text("immutable local fixture report")
    return root


def native(tmp_path):
    root = tmp_path / "native"
    root.mkdir(mode=0o700)
    with sqlite3.connect(root / "providerd.db") as c:
        c.execute("CREATE TABLE state(identity TEXT)")
    return root


def runner(root, *, mutate=False, migration=False):
    calls = []

    def run(argv, **kw):
        calls.append((argv, kw))
        if argv[2] == "gov_webui.state_layout":
            return SimpleNamespace(returncode=0, stdout=b'{"ready":true}', stderr=b"")
        if mutate:
            (root / ".marginalia/shared/library.json").write_text(
                '{"schema_version":2,"changed":true}'
            )
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "ready": True,
                    "migration_required": migration,
                    "migration_applied": False,
                    "schemas": {
                        "library": 2,
                        "creative_project": 1,
                        "artifact_index": 1,
                        "manuscript": 1,
                        "canon_review": 1,
                        "snapshot_index": 1,
                        "workspace_backup": 1,
                        "context_policy": 1,
                        "context_summary": 1,
                    },
                }
            ).encode(),
            stderr=b"",
        )

    return calls, run


def test_complete_cut_derivatives_and_exact_no_op(initialized, tmp_path):
    target = tmp_path / "custody"
    target.mkdir(mode=0o700)
    result = cut.capture_current_cut(
        initialized, native(tmp_path), target, maximum_bytes=2 * 1024**2
    )
    assert result["complete_durable_correspondence"] is True
    assert (
        result["app"]["tree_sha256"]
        == result["candidate"]["tree_sha256"]
        == result["predecessor"]["tree_sha256"]
    )
    for role in ["candidate", "predecessor"]:
        calls, run = runner(target / role)
        proof = cut.initialize_derivative(
            target / role, maximum_bytes=2 * 1024**2, context_id="fixture", run=run
        )
        assert proof["no_durable_change"] is True
        assert (
            proof["before"]["tree_sha256"]
            == result["app"]["tree_sha256"]
            == proof["after"]["tree_sha256"]
        )
        assert len(calls) == 2 and calls[0][0][2] == "gov_webui.state_layout"
        assert calls[1][0][-1] == "preflight" and "--apply-migrations" not in calls[1][0]
        assert calls[1][1]["env"]["MARGINALIA_DATA_ROOT"] == "/data"
    assert not (initialized / ".marginalia/shared/library.migration-1-2.json").exists()
    with pytest.raises(cut.CutRefusal, match="already used"):
        cut.capture_current_cut(initialized, tmp_path / "native", target, maximum_bytes=2 * 1024**2)


@pytest.mark.parametrize(
    "case",
    [
        "pending",
        "old-library",
        "future-library",
        "missing-layout",
        "missing-link",
        "root-mode",
    ],
)
def test_known_initializer_write_triggers_refuse_before_effect(initialized, tmp_path, case):
    m = initialized / ".marginalia"
    if case == "pending":
        (m / "shared/library.migration-1-2.pending.json").write_text("{}")
    elif case == "old-library":
        (m / "shared/library.json").write_text('{"schema_version":1}')
    elif case == "future-library":
        (m / "shared/library.json").write_text('{"schema_version":3}')
    elif case == "missing-layout":
        (m / "state-layout.json").unlink()
    elif case == "missing-link":
        (initialized / ".governor").unlink()
    else:
        m.chmod(0o755)
    calls, run = runner(initialized)
    with pytest.raises((cut.CutRefusal, OSError)):
        cut.initialize_derivative(
            initialized, maximum_bytes=2 * 1024**2, context_id="fixture", run=run
        )
    assert calls == []
    target = tmp_path / "custody"
    target.mkdir(mode=0o700)
    with pytest.raises((cut.CutRefusal, OSError)):
        cut.capture_current_cut(initialized, native(tmp_path), target, maximum_bytes=2 * 1024**2)
    assert list(target.iterdir()) == []


def test_ready_flag_does_not_hide_actual_constructor_content_mutation(initialized):
    calls, run = runner(initialized, mutate=True)
    with pytest.raises(cut.CutRefusal, match="changed durable"):
        cut.initialize_derivative(
            initialized, maximum_bytes=2 * 1024**2, context_id="fixture", run=run
        )
    assert len(calls) == 2


def test_migration_boolean_refused_even_with_ready_true(initialized):
    calls, run = runner(initialized, migration=True)
    with pytest.raises(cut.CutRefusal, match="schema/migration"):
        cut.initialize_derivative(
            initialized, maximum_bytes=2 * 1024**2, context_id="fixture", run=run
        )


@pytest.mark.parametrize(
    "case", ["hardlink", "other-symlink", "fifo", "small-allocation", "node-limit"]
)
def test_no_follow_and_resource_bounds(initialized, tmp_path, case):
    if case == "hardlink":
        os.link(initialized / ".marginalia/shared/library.json", initialized / "alias")
    elif case == "other-symlink":
        (initialized / "outside").symlink_to(tmp_path / "unused-private")
    elif case == "fifo":
        os.mkfifo(initialized / "fifo")
    kw = {"maximum_bytes": 2 * 1024**2}
    if case == "small-allocation":
        kw["maximum_bytes"] = 1
    if case == "node-limit":
        kw["maximum_nodes"] = 1
    with pytest.raises(cut.CutRefusal):
        cut.inventory(initialized, **kw)
    assert not (tmp_path / "unused-private").exists()


def test_no_follow_replaced_parent_path(initialized, tmp_path):
    alias = tmp_path / "alias"
    alias.symlink_to(initialized)
    with pytest.raises(OSError):
        cut.inventory(alias, maximum_bytes=2 * 1024**2)


def test_immutable_sqlite_capture_creates_no_shm_or_wal(initialized):
    p = initialized / ".marginalia/contexts/a/marginalia/generation.sqlite"
    before = set(p.parent.iterdir())
    cut.inventory(initialized, maximum_bytes=2 * 1024**2)
    assert before == set(p.parent.iterdir())
    assert not Path(str(p) + "-shm").exists()


def test_input_custody_survives_status_change_but_binds_new_input(initialized):
    before = cut.input_inventory(initialized, maximum_bytes=2 * 1024**2)
    p = initialized / ".marginalia/contexts/a/marginalia/generation.sqlite"
    with sqlite3.connect(p) as c:
        c.execute("UPDATE logical_request SET status='unknown'")
    assert (
        cut.input_inventory(initialized, maximum_bytes=2 * 1024**2)["input_custody_sha256"]
        == before["input_custody_sha256"]
    )
    with sqlite3.connect(p) as c:
        c.execute(
            "INSERT INTO logical_request VALUES('next','project','session','next-client','{}','queued')"
        )
    after = cut.input_inventory(initialized, maximum_bytes=2 * 1024**2)
    assert (
        after["input_custody_sha256"] != before["input_custody_sha256"] and after["requests"] == 2
    )


def test_mode_content_and_symlink_meaning_are_distinct_state(initialized):
    before = cut.inventory(initialized, maximum_bytes=2 * 1024**2)
    p = initialized / ".marginalia/shared/library.json"
    p.chmod(0o600)
    assert (
        cut.inventory(initialized, maximum_bytes=2 * 1024**2)["tree_sha256"]
        != before["tree_sha256"]
    )
    p.write_text('{"schema_version":2,"new":true}')
    assert (
        cut.inventory(initialized, maximum_bytes=2 * 1024**2)["tree_sha256"]
        != before["tree_sha256"]
    )
    (initialized / ".governor").unlink()
    (initialized / ".governor").symlink_to("/other")
    with pytest.raises(cut.CutRefusal, match="symlink meaning"):
        cut.inventory(initialized, maximum_bytes=2 * 1024**2)


def test_snapshot_includes_real_wal_committed_input_without_source_changes(initialized, tmp_path):
    p = initialized / ".marginalia/contexts/a/marginalia/generation.sqlite"
    c = sqlite3.connect(p)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA wal_autocheckpoint=0")
    try:
        c.execute(
            "INSERT INTO logical_request VALUES('wal-input','project','session','wal-client','{}','queued')"
        )
        c.commit()
        before = {
            x.name: x.read_bytes()
            for x in p.parent.iterdir()
            if x.name.startswith("generation.sqlite")
        }
        proof = cut.input_inventory(initialized, maximum_bytes=2 * 1024**2)
        assert proof["requests"] == 2
        assert before == {
            x.name: x.read_bytes()
            for x in p.parent.iterdir()
            if x.name.startswith("generation.sqlite")
        }
        assert str(p) + "-wal" in [str(x) for x in p.parent.iterdir()]
    finally:
        c.close()


def test_snapshot_replaced_auxiliary_and_oversize_refuse(initialized, tmp_path):
    parent = initialized / ".marginalia/contexts/a/marginalia"
    fd = cut.root_fd(parent)
    try:
        target = tmp_path / "snapshot"
        target.mkdir(mode=0o700)
        with pytest.raises(cut.CutRefusal, match="exceeds bound"):
            cut.sqlite_snapshot(fd, "generation.sqlite", target, maximum_bytes=1)
        assert list(target.iterdir()) == []
        (parent / "generation.sqlite-wal").symlink_to(tmp_path / "not-opened")
        with pytest.raises(cut.CutRefusal, match="ordinary-file"):
            cut.sqlite_snapshot(fd, "generation.sqlite", target, maximum_bytes=2 * 1024**2)
        assert not (tmp_path / "not-opened").exists()
    finally:
        os.close(fd)
