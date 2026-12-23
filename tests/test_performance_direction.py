# SPDX-License-Identifier: Apache-2.0
"""Experimental per-conversation scene direction and craft note."""

from __future__ import annotations

from writer_fixtures import generation_writer_lock

import json
from pathlib import Path

from gov_webui.performance_direction import (
    CRAFT_NOTE,
    MAX_SCENE_DIRECTION_CHARS,
    normalize_scene_direction,
    performance_messages,
)
from gov_webui.session_store import ChatSession, SessionStore, SessionWriteResult

import pytest

from test_marginalia_product import product_client  # noqa: F401

DIRECTION = "She wants absolution without inviting questions. Neither of them says so."


def _store(tmp_path: Path) -> SessionStore:
    return SessionStore(
        tmp_path / "sessions",
        writer_lock=generation_writer_lock(tmp_path / "sessions", create=True),
    )


def test_nothing_is_sent_or_stored_until_the_writer_opts_in(tmp_path: Path) -> None:
    store = _store(tmp_path)
    session = store.create(context_id="book", model="fiction-model")
    raw = json.loads((tmp_path / "sessions" / f"{session.id}.json").read_text())

    assert "scene_direction" not in raw and "craft_note" not in raw
    assert "scene_direction" not in session.to_summary()
    assert performance_messages() == []
    assert (
        performance_messages(scene_direction=session.scene_direction, craft_note=session.craft_note)
        == []
    )


def test_direction_and_craft_note_are_independent_blocks() -> None:
    craft_only = performance_messages(craft_note=True)
    direction_only = performance_messages(scene_direction=DIRECTION)
    both = performance_messages(scene_direction=DIRECTION, craft_note=True)

    assert [item["content"] for item in craft_only] == [CRAFT_NOTE]
    assert len(direction_only) == 1 and DIRECTION in direction_only[0]["content"]
    assert "[MARGINALIA_SCENE_DIRECTION_V1]" in direction_only[0]["content"]
    assert CRAFT_NOTE not in direction_only[0]["content"]
    assert both == craft_only + direction_only
    assert all(item["role"] == "system" for item in both)


def test_author_braces_are_direction_text_not_format_fields() -> None:
    text = "Play {this} quietly, {0} and all."
    assert text in performance_messages(scene_direction=text)[0]["content"]


def test_direction_is_bounded() -> None:
    assert normalize_scene_direction("  quiet\r\nscene  ") == "quiet\nscene"
    with pytest.raises(ValueError):
        normalize_scene_direction("x" * (MAX_SCENE_DIRECTION_CHARS + 1))


def test_set_edit_and_clear_are_revision_bound_and_reversible(tmp_path: Path) -> None:
    store = _store(tmp_path)
    path_for = lambda session_id: tmp_path / "sessions" / f"{session_id}.json"  # noqa: E731
    session = store.create(context_id="book", model="fiction-model")
    before = path_for(session.id).read_text()

    assert (
        store.set_performance(session.id, session.revision, scene_direction=DIRECTION)
        is SessionWriteResult.COMMITTED
    )
    directed = store.get(session.id)
    assert directed.scene_direction == DIRECTION and directed.craft_note is False
    assert directed.revision == session.revision + 1

    # A second tab still holding the old revision cannot overwrite it.
    assert (
        store.set_performance(session.id, session.revision, craft_note=True)
        is SessionWriteResult.CONFLICT
    )
    # Setting the same values again is not a change to the conversation.
    assert (
        store.set_performance(directed.id, directed.revision, scene_direction=DIRECTION)
        is SessionWriteResult.COMMITTED
    )
    assert store.get(session.id).revision == directed.revision

    assert (
        store.set_performance(directed.id, directed.revision, craft_note=True)
        is SessionWriteResult.COMMITTED
    )
    both = store.get(session.id)
    assert both.scene_direction == DIRECTION and both.craft_note is True

    assert (
        store.set_performance(both.id, both.revision, scene_direction="", craft_note=False)
        is SessionWriteResult.COMMITTED
    )
    cleared = json.loads(path_for(session.id).read_text())
    original = json.loads(before)
    assert "scene_direction" not in cleared and "craft_note" not in cleared
    assert {k: v for k, v in cleared.items() if k not in {"revision", "updated_at"}} == {
        k: v for k, v in original.items() if k not in {"revision", "updated_at"}
    }


def test_a_record_written_before_the_experiment_loads_without_direction() -> None:
    session = ChatSession.from_dict(
        {
            "id": "s",
            "context_id": "book",
            "title": "Old",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
    )
    assert session.scene_direction == "" and session.craft_note is False


def _durable(client, adapter, monkeypatch, tmp_path):
    from gov_webui.evidence_store import create_keyring

    monkeypatch.setattr(adapter, "MARGINALIA_DURABLE_GENERATION_AVAILABLE", True)
    keyring = tmp_path / "secrets" / "evidence.json"
    create_keyring(keyring, key_id="test", key=b"k" * 32)
    monkeypatch.setattr(adapter, "MARGINALIA_EVIDENCE_KEY_FILE", str(keyring))
    client.put("/v1/generation/settings", json={"enabled": True, "expected_version": 0})


def _frozen_system_blocks(adapter, response) -> list[str]:
    assert response.status_code == 202, response.text
    payload = adapter._get_generation_store("default").request_payload(
        response.json()["request_id"]
    )
    return [item["content"] for item in payload["messages"] if item["role"] == "system"]


@pytest.mark.parametrize(
    ("direction", "craft"),
    [("", False), ("", True), (DIRECTION, False), (DIRECTION, True)],
)
def test_each_combination_freezes_exactly_its_own_blocks(
    product_client,  # noqa: F811
    monkeypatch,
    tmp_path: Path,
    direction: str,
    craft: bool,
) -> None:
    client, adapter = product_client
    _durable(client, adapter, monkeypatch, tmp_path)
    session = client.post("/sessions/", json={"title": "Rite", "model": "fiction-model"}).json()
    if direction or craft:
        updated = client.put(
            f"/sessions/{session['id']}/direction",
            json={
                "expected_revision": session["revision"],
                "scene_direction": direction,
                "craft_note": craft,
            },
        )
        assert updated.status_code == 200, updated.text
        session = updated.json()
        assert session.get("scene_direction", "") == direction
        assert session.get("craft_note", False) is craft

    blocks = _frozen_system_blocks(
        adapter,
        client.post(
            "/v1/chat/completions",
            json={
                "model": "fiction-model",
                "project_id": "default",
                "session_id": session["id"],
                "client_request_id": "turn-1",
                "messages": [{"role": "user", "content": "Write her confession."}],
            },
        ),
    )

    assert (CRAFT_NOTE in blocks) is craft
    directed = [item for item in blocks if "[MARGINALIA_SCENE_DIRECTION_V1]" in item]
    assert len(directed) == (1 if direction else 0)
    if direction:
        assert direction in directed[0]
    # Direction is guidance to the model; it is never part of the conversation.
    assert client.get(f"/sessions/{session['id']}").json()["messages"] == []


def test_direction_endpoint_refuses_stale_and_oversized_updates(
    product_client,  # noqa: F811
) -> None:
    client, _ = product_client
    session = client.post("/sessions/", json={"title": "Rite", "model": "fiction-model"}).json()
    url = f"/sessions/{session['id']}/direction"

    too_long = client.put(
        url,
        json={
            "expected_revision": session["revision"],
            "scene_direction": "x" * (MAX_SCENE_DIRECTION_CHARS + 1),
        },
    )
    assert too_long.status_code == 422
    saved = client.put(
        url, json={"expected_revision": session["revision"], "scene_direction": DIRECTION}
    ).json()
    stale = client.put(url, json={"expected_revision": session["revision"], "craft_note": True})
    assert stale.status_code == 409
    # Omitted fields are left alone, so the two controls stay independent.
    crafted = client.put(
        url, json={"expected_revision": saved["revision"], "craft_note": True}
    ).json()
    assert crafted["scene_direction"] == DIRECTION and crafted["craft_note"] is True
    cleared = client.put(
        url, json={"expected_revision": crafted["revision"], "scene_direction": ""}
    ).json()
    assert "scene_direction" not in cleared and cleared["craft_note"] is True


def test_a_fork_carries_the_scene_direction_and_canon_is_untouched(
    product_client,  # noqa: F811
) -> None:
    client, adapter = product_client
    session = client.post("/sessions/", json={"title": "Rite", "model": "fiction-model"}).json()
    client.put(
        f"/sessions/{session['id']}/direction",
        json={
            "expected_revision": session["revision"],
            "scene_direction": DIRECTION,
            "craft_note": True,
        },
    )
    fork = client.post(f"/sessions/{session['id']}/fork", json={"title": "Rite, again"})
    assert fork.status_code == 201, fork.text
    assert fork.json()["scene_direction"] == DIRECTION and fork.json()["craft_note"] is True

    exported = json.dumps(client.get("/v1/project/export").json())
    assert exported.count(DIRECTION) == 2  # the two conversation records, nowhere else
    assert client.get("/v1/story/characters").json()["characters"] == []
    assert client.get("/v1/manuscript").json()["nodes"] == []
