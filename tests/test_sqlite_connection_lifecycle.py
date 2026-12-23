# SPDX-License-Identifier: Apache-2.0
"""Generation bookkeeping releases resources independently of collection."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from gov_webui import generation_executor, generation_store
from gov_webui.generation_executor import ExecutorAttemptStore
from gov_webui.generation_store import GenerationStore
from gov_webui.sqlite_connection import ScopedConnection
from gov_webui.writer_lock import WriterLock


@pytest.mark.parametrize("rollback", [False, True])
def test_scoped_connection_commits_or_rolls_back_then_closes(tmp_path, rollback):
    path = tmp_path / "transaction.sqlite"
    connection = sqlite3.connect(path, factory=ScopedConnection)
    connection.execute("CREATE TABLE facts (value TEXT)")
    original = ValueError("fixture transaction refused")
    try:
        with connection:
            connection.execute("INSERT INTO facts VALUES ('one')")
            if rollback:
                raise original
    except ValueError as exc:
        assert rollback and exc is original
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connection.execute("SELECT 1")
    check = sqlite3.connect(path)
    try:
        assert check.execute("SELECT value FROM facts").fetchall() == (
            [] if rollback else [("one",)]
        )
    finally:
        check.close()


@pytest.mark.parametrize("store_type", [GenerationStore, ExecutorAttemptStore])
def test_raw_factory_connection_remains_owned_by_caller(tmp_path, store_type):
    store = store_type(tmp_path / "journal.sqlite", writer_lock=WriterLock(tmp_path, create=True))
    connection = store._connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        assert connection.in_transaction
        assert connection.execute("SELECT 1").fetchone()[0] == 1
        connection.rollback()
        assert not connection.in_transaction
    finally:
        connection.close()


@pytest.mark.parametrize(
    "module,store_type",
    [(generation_store, GenerationStore), (generation_executor, ExecutorAttemptStore)],
)
def test_factory_setup_failure_closes_acquired_connection(
    tmp_path, monkeypatch, module, store_type
):
    store = store_type(tmp_path / "journal.sqlite", writer_lock=WriterLock(tmp_path, create=True))
    acquired = []
    original = sqlite3.OperationalError("fixture PRAGMA failure")

    class RefusingPragma(ScopedConnection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            acquired.append(self)

        def execute(self, sql, *args, **kwargs):
            if sql.startswith("PRAGMA"):
                raise original
            return super().execute(sql, *args, **kwargs)

    monkeypatch.setattr(module, "ScopedConnection", RefusingPragma)
    with pytest.raises(sqlite3.OperationalError) as caught:
        store._connect()
    assert caught.value is original
    assert len(acquired) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        acquired[0].execute("SELECT 1")


def test_commit_failure_preserves_error_rolls_back_and_closes(tmp_path):
    connection = sqlite3.connect(tmp_path / "commit.sqlite", factory=ScopedConnection)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript(
        "CREATE TABLE parent(id PRIMARY KEY); CREATE TABLE child(id REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED);"
    )
    with pytest.raises(sqlite3.IntegrityError):
        with connection:
            connection.execute("INSERT INTO child VALUES (1)")
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connection.execute("SELECT 1")
    check = sqlite3.connect(tmp_path / "commit.sqlite")
    try:
        assert check.execute("SELECT * FROM child").fetchall() == []
    finally:
        check.close()


@pytest.mark.skipif(
    not Path("/proc/self/fd").exists(), reason="Linux descriptor accounting required"
)
def test_twenty_stores_and_readonly_discovery_bound_fds_without_gc(tmp_path):
    script = tmp_path / "bounded_connections.py"
    script.write_text(r"""
import gc,json,os,pathlib,resource,sys
from concurrent.futures import ThreadPoolExecutor
from gov_webui.generation_store import GenerationStore
from gov_webui.writer_lock import WriterLock
from gov_webui.generation_executor import ExecutorAttemptStore
root=pathlib.Path(sys.argv[1])
soft,hard=resource.getrlimit(resource.RLIMIT_NOFILE)
resource.setrlimit(resource.RLIMIT_NOFILE,(min(1024,hard),hard))
stores=[]
for i in range(20):
    store=GenerationStore(root/str(i)/'generation.sqlite',writer_lock=WriterLock(root,create=True))
    request=store.create_request(client_request_id='one',project_id=str(i),session_id='s',expected_revision=0,canon_fingerprint='c',guidance_fingerprint='g',original_model='m',original_route='r',request={'context_id':str(i),'messages':[],'model':'m'}).request
    journal=root/str(i)/'executor-attempts.sqlite'
    ExecutorAttemptStore(journal,writer_lock=WriterLock(root,create=True))
    stores.append((store,request,journal))
gc.collect();gc.disable()
start=len(os.listdir('/proc/self/fd'))
def read(index):
    observed=[]
    for iteration in range(750):
        store,request,journal=stores[(index*5+iteration)%20]
        assert store.get_request(request.id).id==request.id
        ExecutorAttemptStore(journal,writer_lock=WriterLock(root,create=True))
        assert ExecutorAttemptStore.unsealed_provider_dispatches(journal,'sha256:'+'0'*64)==[]
        if iteration%25==0:observed.append(len(os.listdir('/proc/self/fd')))
    return max(observed)
with ThreadPoolExecutor(max_workers=4) as pool:
    peak=max(pool.map(read,range(4)))
end=len(os.listdir('/proc/self/fd'))
assert not gc.isenabled()
assert end<=start+2,(start,peak,end)
assert peak<=start+32,(start,peak,end)
assert stores[0][0].get_request(stores[0][1].id).id==stores[0][1].id
print(json.dumps({'soft_limit':resource.getrlimit(resource.RLIMIT_NOFILE)[0],'stores':20,'threads':4,'iterations':3000,'operations':9000,'gc_enabled':gc.isenabled(),'fds_start':start,'fds_peak_sampled':peak,'fds_end':end}))
""")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path / "stores")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=35,
        start_new_session=True,
    )
    assert result.returncode == 0, result.stdout
    observed = json.loads(result.stdout)
    assert observed["gc_enabled"] is False
    assert observed["iterations"] == 3000
    print("SQLITE_CONNECTION_RESOURCES: " + json.dumps(observed, sort_keys=True))
