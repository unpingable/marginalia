from __future__ import annotations

import hashlib
import json
from pathlib import Path
from uuid import uuid4

from test_backup_store import _populated_manager

from gov_webui.backup_store import backup_coordination_status
from gov_webui.state_layout import application_root
from gov_webui.unsupported_writers import mark_unsupported_writer
from gov_webui.writer_lock import WriterLock


def _native_intent(data_root: Path, project_id: str = "project") -> tuple[Path, bytes]:
    root = (
        application_root(data_root)
        / "native-writer-intents"
        / (hashlib.sha256(project_id.encode()).hexdigest())
    )
    root.mkdir(parents=True, mode=0o700)
    path = root / f"{uuid4()}.json"
    content = b'{"schema":"marginalia.native-writer-transition/v1"}\n'
    path.write_bytes(content)
    return path, content


def test_clean_root_waits_only_for_detached_capture(tmp_path):
    with WriterLock(tmp_path, create=True).shared():
        pass

    assert backup_coordination_status(tmp_path) == {
        "verified": False,
        "integrity_verified": True,
        "unsupported_writers": [],
        "capture_protocol_ready": True,
        "capture_protocol_blockers": [],
    }


def test_arbitrary_command_and_native_intent_have_precise_refusal_ids(tmp_path):
    lock = WriterLock(tmp_path, create=True)
    mark_unsupported_writer(tmp_path, lock, "CODE-02")
    _native_intent(tmp_path)

    status = backup_coordination_status(tmp_path)

    assert status["verified"] is False
    assert status["capture_protocol_ready"] is False
    assert status["unsupported_writers"] == ["CODE-02", "NATIVE-01"]
    assert status["capture_protocol_blockers"] == ["CODE-02", "NATIVE-01"]


def test_missing_writer_protocol_fails_closed(tmp_path):
    status = backup_coordination_status(tmp_path)

    assert status["verified"] is False
    assert "WRITER-PROTOCOL-INIT" in status["unsupported_writers"]
    assert status["capture_protocol_ready"] is False


def test_malformed_unsupported_registry_fails_closed(tmp_path):
    lock = WriterLock(tmp_path, create=True)
    mark_unsupported_writer(tmp_path, lock, "CODE-02")
    registry = application_root(tmp_path) / "unsupported-writers.json"
    registry.write_text("not json", encoding="utf-8")

    status = backup_coordination_status(tmp_path)

    assert status["verified"] is False
    assert "UNSUPPORTED-WRITERS-REGISTRY" in status["unsupported_writers"]


def test_malformed_native_namespace_fails_closed(tmp_path):
    WriterLock(tmp_path, create=True)
    staging = application_root(tmp_path) / "native-writer-intents" / "project" / ".staging"
    staging.mkdir(parents=True)

    status = backup_coordination_status(tmp_path)

    assert status["verified"] is False
    assert "NATIVE-01" in status["unsupported_writers"]


def test_refusal_records_are_collected_and_restored(tmp_path):
    manager, _ = _populated_manager(tmp_path)
    lock = WriterLock(manager.data_root, create=True)
    mark_unsupported_writer(manager.data_root, lock, "CODE-02")
    intent, intent_bytes = _native_intent(manager.data_root)
    relative_intent = intent.relative_to(
        application_root(manager.data_root) / "native-writer-intents"
    )

    entries = manager._collect("default")

    registry_member = "payload/operations/unsupported-writers.json"
    intent_member = f"payload/operations/native-writer-intents/{relative_intent.as_posix()}"
    assert registry_member in entries
    assert intent_member in entries
    operations = json.loads(entries[registry_member])["operations"]
    assert set(operations) == {"CODE-02"}
    assert isinstance(operations["CODE-02"], str)
    assert entries[intent_member] == intent_bytes

    created = manager.create("default")
    target = tmp_path / "restored"
    manager.restore(Path(created["path"]), target_data_root=target)

    assert (application_root(target) / "unsupported-writers.json").is_file()
    assert (
        application_root(target) / "native-writer-intents" / relative_intent
    ).read_bytes() == intent_bytes
    restored_status = backup_coordination_status(target)
    assert "CODE-02" in restored_status["unsupported_writers"]
    assert "NATIVE-01" in restored_status["unsupported_writers"]
    assert restored_status["verified"] is False
