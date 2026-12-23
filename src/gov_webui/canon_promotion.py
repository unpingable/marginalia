# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from gov_webui.canon_review_store import (
    CanonReviewNotFoundError,
    CanonReviewStore,
)
from gov_webui.durable_io import PublicationUncertainError, write_json_atomic
from gov_webui.project_state import project_state_lock
from gov_webui.writer_continuity import (
    Anchor,
    AnchorRegistry,
    AnchorType,
    Severity,
    create_registry,
)
from gov_webui.writer_lock import WriterLock
from gov_webui.writer_placement import require_path_lock


logger = logging.getLogger(__name__)


class CanonPromotionError(RuntimeError):
    pass


class CanonPromotionConflictError(CanonPromotionError):
    pass


class CanonPromotionPendingError(CanonPromotionError):
    pass


class CanonPromotionIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str
    capture_id: str
    capture_fingerprint: str
    anchor: dict[str, Any]
    base_anchor: dict[str, Any] | None = None
    closes_category: str = ""
    created_at: str


class CanonPromotionJournal(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_: Literal["marginalia.canon-promotions/v1"] = Field(
        default="marginalia.canon-promotions/v1", alias="schema"
    )
    intents: dict[str, CanonPromotionIntent] = Field(default_factory=dict)


def merge_canon_description(existing: str | None, *, subject: str, statement: str) -> str:
    prefix = f"{subject}: " if subject else ""
    parts: list[str] = []
    if existing:
        body = existing[len(prefix) :] if prefix and existing.startswith(prefix) else existing
        parts = [part.strip() for part in body.split("; ") if part.strip()]
    for part in statement.split("; "):
        cleaned = part.strip()
        if cleaned and cleaned not in parts:
            parts.append(cleaned)
    return prefix + "; ".join(parts)


class CanonPromotionStore:
    def __init__(
        self,
        context_root: Path,
        review_store: CanonReviewStore,
        writer_lock: WriterLock,
    ) -> None:
        self.context_root = Path(context_root)
        self.review_store = review_store
        self.writer_lock = writer_lock
        self.journal_path = self.context_root / "marginalia" / "canon-promotions.json"
        self.registry_path = self.context_root / ".governor" / "continuity" / "anchors.json"

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        lock = require_path_lock(self.journal_path, self.writer_lock)
        with lock.shared():
            require_path_lock(self.journal_path, self.writer_lock)
            with project_state_lock(self.context_root):
                yield

    def _load_journal(self) -> CanonPromotionJournal:
        if not self.journal_path.exists():
            return CanonPromotionJournal()
        try:
            return CanonPromotionJournal.model_validate_json(
                self.journal_path.read_text(encoding="utf-8")
            )
        except (OSError, ValidationError, ValueError) as error:
            raise CanonPromotionError(
                f"cannot load canon promotion journal at {self.journal_path}: {error}"
            ) from error

    def _write_journal(self, journal: CanonPromotionJournal) -> None:
        self.journal_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            write_json_atomic(self.journal_path, journal.model_dump(mode="json", by_alias=True))
        except PublicationUncertainError as error:
            try:
                persisted = self._load_journal()
            except Exception as reload_error:
                raise error from reload_error
            if persisted != journal:
                raise

    def _new_intent(self, capture_id: str, request: Any, registry: AnchorRegistry):
        capture = self.review_store.get(capture_id)
        if capture.status != "pending":
            raise CanonPromotionError(f"Capture already {capture.status}.")

        kind = request.capture_type or capture.kind or "character"
        name = request.name or capture.subject
        description = request.description or capture.statement
        closes_category = ""
        base_anchor = None
        if kind in ("character", "relationship"):
            anchor_id = (
                f"char-{name.lower().replace(' ', '-')}" if name else f"char-cap-{capture_id}"
            )
            existing = registry.get(anchor_id)
            if existing is not None:
                base_anchor = existing.to_dict()
            anchor = Anchor(
                id=anchor_id,
                anchor_type=AnchorType.CANON,
                description=merge_canon_description(
                    existing.description if existing else None,
                    subject=name,
                    statement=description,
                ),
                severity=Severity.REJECT,
            )
        elif kind in ("world_rule", "constraint"):
            anchor_id = self.review_store.allocate_anchor_id(
                "rule", {item.id for item in registry.all()}
            )
            described = f"{name}: {description}" if name else description
            anchor = Anchor(
                id=anchor_id,
                anchor_type=(
                    AnchorType.PROHIBITION if kind == "constraint" else AnchorType.DEFINITION
                ),
                description=described,
                severity=Severity.REJECT if kind == "constraint" else Severity.WARN,
            )
            if request.closes_category:
                closes_category = " ".join(request.closes_category.split())
                if not closes_category:
                    raise ValueError("closed category must not be empty")
        else:
            raise CanonPromotionError(f"Unknown capture kind: {kind}")

        return CanonPromotionIntent(
            project_id=capture.project_id,
            capture_id=capture.id,
            capture_fingerprint=capture.fingerprint(),
            anchor=anchor.to_dict(),
            base_anchor=base_anchor,
            closes_category=closes_category,
            created_at=datetime.now(timezone.utc).isoformat(),
        )

    def _validate_intent(self, intent: CanonPromotionIntent) -> None:
        try:
            capture = self.review_store.get(intent.capture_id)
        except CanonReviewNotFoundError as error:
            raise CanonPromotionConflictError(
                f"promotion capture is missing: {intent.capture_id}"
            ) from error
        if (
            capture.project_id != intent.project_id
            or capture.fingerprint() != intent.capture_fingerprint
        ):
            raise CanonPromotionConflictError(f"promotion capture changed: {intent.capture_id}")
        if capture.status == "dismissed":
            raise CanonPromotionConflictError(
                f"promotion capture was dismissed: {intent.capture_id}"
            )
        if capture.status == "accepted" and capture.promoted_to != intent.anchor["id"]:
            raise CanonPromotionConflictError(
                f"promotion capture accepted with another anchor: {intent.capture_id}"
            )

    def _apply_intent(self, intent: CanonPromotionIntent, registry: AnchorRegistry) -> str:
        self._validate_intent(intent)
        anchor_id = intent.anchor["id"]
        expected = Anchor.from_dict(intent.anchor)
        existing = registry.get(anchor_id)
        if existing is None:
            if intent.base_anchor is not None:
                raise CanonPromotionConflictError(f"promotion base anchor is missing: {anchor_id}")
            registry.register(expected)
            registry.save(self.registry_path)
        elif existing.to_dict() != intent.anchor:
            if intent.base_anchor is None or existing.to_dict() != intent.base_anchor:
                raise CanonPromotionConflictError(f"promotion anchor conflicts: {anchor_id}")
            registry.register(expected)
            registry.save(self.registry_path)

        if intent.closes_category:
            closure = self.review_store.explicit_closure_for(anchor_id)
            if closure is not None and closure != intent.closes_category:
                raise CanonPromotionConflictError(f"category closure conflicts: {anchor_id}")
            if closure is None:
                self.review_store.record_explicit_closure(anchor_id, intent.closes_category)

        capture = self.review_store.get(intent.capture_id)
        if capture.status == "pending":
            self.review_store.resolve(
                intent.capture_id,
                status="accepted",
                promoted_to=anchor_id,
            )

        try:
            journal = self._load_journal()
            journal.intents.pop(intent.capture_id, None)
            self._write_journal(journal)
        except (OSError, CanonPromotionError) as error:
            logger.warning(
                "Deferred canon promotion cleanup failed for %s: %s", intent.capture_id, error
            )
        return anchor_id

    def _accept_locked(self, capture_id: str, request: Any, registry: AnchorRegistry) -> str:
        self.review_store.reload()
        journal = self._load_journal()
        intent = journal.intents.get(capture_id)
        if intent is None:
            intent = self._new_intent(capture_id, request, registry)
            journal.intents[capture_id] = intent
            self._write_journal(journal)
        return self._apply_intent(intent, registry)

    def accept(self, capture_id: str, request: Any, registry: AnchorRegistry) -> str:
        with self._transaction():
            return self._accept_locked(capture_id, request, registry)

    def _reconcile_locked(self, registry: AnchorRegistry) -> None:
        self.review_store.reload()
        journal = self._load_journal()
        for capture_id in sorted(journal.intents):
            intent = journal.intents[capture_id]
            self._apply_intent(intent, registry)

    def reconcile(self) -> None:
        with self._transaction():
            registry = create_registry(
                self.context_root / ".governor",
                writer_lock=self.writer_lock,
            )
            self._reconcile_locked(registry)

    def ensure_no_intent(self, capture_id: str) -> None:
        if capture_id in self._load_journal().intents:
            raise CanonPromotionPendingError(
                f"capture {capture_id} has an unfinished canon promotion"
            )
