from writer_fixtures import generation_writer_lock
from gov_webui.writer_lock import WriterLock
from pathlib import Path

import pytest

from gov_webui.prompt_draft_store import PromptDraftConflict, PromptDraftNotFound, PromptDraftStore


def test_prompt_draft_capability_cas_and_exact_discard(tmp_path: Path) -> None:
    store = PromptDraftStore(
        tmp_path, "context-a", writer_lock=generation_writer_lock(tmp_path, create=True)
    )
    draft, cap = store.create("project-a")
    assert cap not in store.path.read_text(encoding="utf-8")
    saved = store.put(draft.id, "project-a", cap, "Sanitized first prompt", 0)
    assert saved.revision == 1
    with pytest.raises(PromptDraftConflict):
        store.put(draft.id, "project-a", cap, "stale", 0)
    with pytest.raises(PromptDraftNotFound):
        store.get(draft.id, "project-b", cap)
    with pytest.raises(PromptDraftNotFound):
        store.get(draft.id, "project-a", "not-the-capability")
    with pytest.raises(PromptDraftConflict):
        store.delete(draft.id, "project-a", cap, 1, "wrong")
    store.delete(draft.id, "project-a", cap, 1, store.content_hash(saved.content))
    with pytest.raises(PromptDraftNotFound):
        store.get(draft.id, "project-a", cap)


def test_submitted_prompt_refuses_later_edit(tmp_path: Path) -> None:
    store = PromptDraftStore(
        tmp_path, "context-a", writer_lock=generation_writer_lock(tmp_path, create=True)
    )
    draft, cap = store.create("project-a")
    saved = store.put(draft.id, "project-a", cap, "safe fixture", 0)
    submitted = store.submit(
        draft.id,
        "project-a",
        cap,
        saved.revision,
        "session-a",
        "request-a",
        store.content_hash(saved.content),
    )
    assert submitted.state == "submitted"
    with pytest.raises(PromptDraftConflict):
        store.put(draft.id, "project-a", cap, "replace", submitted.revision)


def test_prompt_draft_put_reconciles_post_replacement_failure(tmp_path: Path, monkeypatch) -> None:
    import os

    store = PromptDraftStore(
        tmp_path, "context-a", writer_lock=generation_writer_lock(tmp_path, create=True)
    )
    draft, capability = store.create("project-a")
    real_replace = os.replace

    def fail_after_replace(source, destination):
        real_replace(source, destination)
        if Path(destination).name == "prompt-drafts.json":
            raise OSError("injected post-replacement failure")

    monkeypatch.setattr(os, "replace", fail_after_replace)
    saved = store.put(draft.id, "project-a", capability, "Committed draft text", 0)

    assert saved.content == "Committed draft text"
    assert store.get(draft.id, "project-a", capability).revision == 1
