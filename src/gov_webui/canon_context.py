# SPDX-License-Identifier: Apache-2.0
"""Optional author-authored claim context; derived diagnostics confer no authority."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from gov_webui.project_state import project_state_lock, validate_project_lock
from gov_webui.writer_lock import WriterLock
from gov_webui.writer_placement import require_path_lock


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Event(StrictModel):
    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    label: str = Field(min_length=1, max_length=240)


class Claim(StrictModel):
    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    anchor_id: str = Field(min_length=1, max_length=128)
    subject: str = Field(min_length=1, max_length=240)
    predicate: str = Field(min_length=1, max_length=240)
    value: str = Field(min_length=1, max_length=1000)
    scope: str = Field(default="", max_length=240)
    perspective: Literal["world", "knowledge", "belief", "perception"] = "world"
    observer: str = Field(default="", max_length=240)
    valid_from: str = Field(default="", max_length=64)
    valid_until: str = Field(default="", max_length=64)
    revealed_at: str = Field(default="", max_length=64)
    narrative_at: str = Field(default="", max_length=64)
    used_at: str = Field(default="", max_length=64)
    relation: Literal["", "refinement", "classification_correction", "supersession"] = ""
    related_to: str = Field(default="", max_length=64)
    source_sha256: str = Field(default="", max_length=64, pattern=r"^([a-f0-9]{64})?$")

    @model_validator(mode="after")
    def consistent_fields(self):
        if (self.perspective == "world") == bool(self.observer):
            raise ValueError("World facts have no observer; other perspectives require one")
        if bool(self.relation) != bool(self.related_to):
            raise ValueError("An explicit relation requires a related claim")
        if self.used_at and self.perspective != "knowledge":
            raise ValueError("Scene-use checks apply to knowledge claims")
        return self


class ContextInput(StrictModel):
    events: list[Event] = Field(default_factory=list, max_length=64)
    world_before: list[tuple[str, str]] = Field(default_factory=list, max_length=128)
    narrative_before: list[tuple[str, str]] = Field(default_factory=list, max_length=128)
    claims: list[Claim] = Field(default_factory=list, max_length=128)

    @model_validator(mode="after")
    def valid_references(self):
        events = {event.id for event in self.events}
        claims = {claim.id for claim in self.claims}
        if len(events) != len(self.events) or len(claims) != len(self.claims):
            raise ValueError("Event and claim identifiers must be unique")
        world = EventOrder(events, self.world_before)
        EventOrder(events, self.narrative_before)
        for claim in self.claims:
            for name in ("valid_from", "valid_until", "revealed_at", "narrative_at", "used_at"):
                value = getattr(claim, name)
                if value and value not in events:
                    raise ValueError(f"Unknown event {value!r}")
            if claim.related_to and (
                claim.related_to not in claims or claim.related_to == claim.id
            ):
                raise ValueError("Related claim must identify another claim")
            if (
                claim.valid_from
                and claim.valid_until
                and (
                    claim.valid_from == claim.valid_until
                    or world.before(claim.valid_until, claim.valid_from)
                )
            ):
                raise ValueError("Validity interval must not be empty or reversed")
        return self

    @property
    def enabled(self) -> bool:
        return bool(self.events or self.claims)


class ContextDocument(ContextInput):
    schema_version: Literal[1] = 1
    context_id: str
    version: int = Field(default=0, ge=0)


class EventOrder:
    """Reachability only: insertion order and missing edges imply nothing."""

    def __init__(self, events: set[str], edges: list[tuple[str, str]]):
        self.reachable = {event: set() for event in events}
        for left, right in edges:
            if left not in events or right not in events:
                raise ValueError("Ordering refers to an unknown event")
            self.reachable[left].add(right)
        for pivot in events:
            for left in events:
                if pivot in self.reachable[left]:
                    self.reachable[left].update(self.reachable[pivot])
        if any(event in reached for event, reached in self.reachable.items()):
            raise ValueError("Event ordering must not contain a cycle")

    def before(self, left: str, right: str) -> bool:
        return right in self.reachable.get(left, ())

    def at_or_before(self, left: str, right: str) -> bool:
        return left == right or self.before(left, right)


def anchor_digest(anchor) -> str:
    return hashlib.sha256(
        json.dumps(
            anchor.to_dict(), sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def read_context(context_root: Path) -> ContextDocument:
    path = context_root / "marginalia" / "canon-context.json"
    if not path.exists():
        return ContextDocument(context_id=context_root.name)
    document = ContextDocument.model_validate_json(path.read_bytes())
    if document.context_id != context_root.name:
        raise ValueError("Canon context belongs to another project")
    return document


def active_claims(document: ContextDocument, anchors: dict) -> tuple[list[Claim], list[str]]:
    active, stale = [], []
    for claim in document.claims:
        anchor = anchors.get(claim.anchor_id)
        if anchor is not None and claim.source_sha256 == anchor_digest(anchor):
            active.append(claim)
        else:
            stale.append(claim.id)
    return active, stale


class VersionConflict(ValueError):
    pass


def replace_context(
    context_root: Path,
    value: ContextInput,
    expected_version: int,
    *,
    writer_lock: WriterLock | None = None,
) -> ContextDocument:
    from gov_webui.writer_continuity import AnchorType, create_registry

    lock = require_path_lock(context_root / "marginalia" / "canon-context.json", writer_lock)
    validate_project_lock(context_root)
    with lock.shared():
        require_path_lock(context_root / "marginalia" / "canon-context.json", writer_lock)
        validate_project_lock(context_root)
        with project_state_lock(context_root):
            current = read_context(context_root)
            if current.version != expected_version:
                raise VersionConflict("Canon context changed. Reload before saving.")
            anchors = {a.id: a for a in create_registry(context_root / ".governor").all()}
            claims = []
            for claim in value.claims:
                anchor = anchors.get(claim.anchor_id)
                if anchor is None or anchor.anchor_type not in (
                    AnchorType.DEFINITION,
                    AnchorType.CANON,
                ):
                    raise ValueError("Each claim must link to an accepted world or character fact")
                digest = anchor_digest(anchor)
                if claim.source_sha256 != digest:
                    raise ValueError(
                        "A linked fact changed or was not observed. Reload and re-enter its metadata "
                        "against the displayed current fact."
                    )
                claims.append(claim.model_copy(update={"source_sha256": digest}))
            document = ContextDocument(
                **{**value.model_dump(), "claims": claims},
                context_id=context_root.name,
                version=current.version + 1,
            )
            path = context_root / "marginalia" / "canon-context.json"
            temporary = path.with_name(f".canon-context-{uuid.uuid4().hex}.tmp")
            try:
                with temporary.open("x", encoding="utf-8") as handle:
                    os.chmod(temporary, 0o600)
                    handle.write(document.model_dump_json(indent=2) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, path)
                fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                temporary.unlink(missing_ok=True)
            return document


def _interval_relation(a: Claim, b: Claim, order: EventOrder) -> str:
    # An unknown interval's own non-emptiness must also be established.
    for claim in (a, b):
        if (
            claim.valid_from
            and claim.valid_until
            and not order.before(claim.valid_from, claim.valid_until)
        ):
            return "unknown"
    for end, start in ((a.valid_until, b.valid_from), (b.valid_until, a.valid_from)):
        if end and start and order.at_or_before(end, start):
            return "disjoint"
    for start, end in ((a.valid_from, b.valid_until), (b.valid_from, a.valid_until)):
        if start and end and not order.before(start, end):
            return "unknown"
    return "overlap"


def classify(document: ContextDocument, claims: list[Claim]) -> list[dict[str, object]]:
    """Classifications describe explicit structured inputs, never arbitrary prose."""
    events = {event.id for event in document.events}
    world = EventOrder(events, document.world_before)
    narrative = EventOrder(events, document.narrative_before)
    findings = []

    def report(kind, *items):
        findings.append({"classification": kind, "claims": [item.id for item in items]})

    for index, a in enumerate(claims):
        if a.used_at:
            if a.valid_from and world.before(a.used_at, a.valid_from):
                report("knowledge_before_acquisition", a)
            elif a.valid_until and world.at_or_before(a.valid_until, a.used_at):
                report("knowledge_after_loss", a)
            elif (a.valid_from and not world.at_or_before(a.valid_from, a.used_at)) or (
                a.valid_until and not world.before(a.used_at, a.valid_until)
            ):
                report("knowledge_order_unknown", a)
        for b in claims[index + 1 :]:
            explicit = next(
                (item.relation for item, other in ((a, b), (b, a)) if item.related_to == other.id),
                "",
            )
            if explicit:
                report(explicit, a, b)
                continue
            if (a.subject, a.predicate, a.scope) != (b.subject, b.predicate, b.scope):
                continue
            if (a.perspective, a.observer) != (b.perspective, b.observer):
                if a.value != b.value:
                    report("observer_disagreement", a, b)
                continue
            if a.value == b.value:
                if (
                    a.revealed_at
                    and b.revealed_at
                    and (
                        narrative.before(a.revealed_at, b.revealed_at)
                        or narrative.before(b.revealed_at, a.revealed_at)
                    )
                ):
                    report("later_revelation", a, b)
                continue
            relation = _interval_relation(a, b, world)
            report(
                {
                    "disjoint": "temporal_transition",
                    "overlap": "contradiction",
                    "unknown": "order_unknown",
                }[relation],
                a,
                b,
            )
    return findings


def context_view(context_root: Path) -> dict:
    from gov_webui.writer_continuity import AnchorType, create_registry

    with project_state_lock(context_root, create=False):
        document = read_context(context_root)
        anchors = {a.id: a for a in create_registry(context_root / ".governor").all()}
        claims, stale = active_claims(document, anchors)
        return {
            "document": document.model_dump(mode="json"),
            "stale_claims": stale,
            "diagnostics": classify(document, claims),
            "anchors": [
                {"id": a.id, "description": a.description, "source_sha256": anchor_digest(a)}
                for a in anchors.values()
                if a.anchor_type in (AnchorType.DEFINITION, AnchorType.CANON)
            ],
        }


def prompt_context(context_root: Path, anchors: dict) -> dict | None:
    document = read_context(context_root)
    if not document.enabled:
        return None
    claims, _ = active_claims(document, anchors)
    # Exclude links to stale claims instead of dangling explanatory relations.
    active_ids = {claim.id for claim in claims}
    for claim in claims:
        if claim.related_to not in active_ids:
            claim.relation = ""
            claim.related_to = ""
    value = ContextInput(
        **{**document.model_dump(include=set(ContextInput.model_fields)), "claims": claims}
    )
    return value.model_dump(mode="json", exclude_defaults=True)
