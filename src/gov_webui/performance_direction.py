# SPDX-License-Identifier: Apache-2.0
"""Experimental, per-conversation performance guidance for writing turns.

Two independent, opt-in notes ride with a conversation's writing turns:

* scene direction, written by the author in plain language, says how the scene
  in hand should be played;
* the craft note is one fixed paragraph about leaving things unsaid.

Neither is story content. They are never written to the manuscript, the Story
Bible or the derived summary; they live on the conversation record and are
omitted from it when unset, so a conversation that never uses them is stored
exactly as before and removing this module needs no data migration.
"""

from __future__ import annotations

MAX_SCENE_DIRECTION_CHARS = 2000

# The wording evaluated in the pragmatic-subtext investigation (condition P1).
CRAFT_NOTE = (
    "Working note on indirect meaning. In this project people often mean more than they say. "
    "When the writer indicates that something goes unsaid: let each character speak only from "
    "what that character knows, believes or suspects, in the manner their situation and customs "
    "allow; do not have a character or the narration state the unsaid thing outright, and do not "
    "explain afterwards what a line really meant. If the writer says something is unresolved, "
    "leave it so: write nothing that settles it. Equally, do not add hidden meanings, secrets or "
    "loaded silences the writer has not put there; a plain scene stays plain. None of this changes "
    "the project's voice: follow the writer's voice guidance exactly as given."
)

_DIRECTION_FRAME = (
    "The writer has given private direction for how the scene in hand should be played, the way "
    "a director speaks to actors. It says what the people in the scene want, hold back, notice "
    "or avoid. It is not story text and it adds no facts to the Story Bible. Let it decide what "
    "each person says, does and leaves unsaid. Do not quote it, restate it or explain it in the "
    "prose, and do not have the narrator or a character say aloud what it describes unless the "
    "direction itself asks for that. Anything it says a character understands belongs to that "
    "character alone. It applies when you are writing or revising the scene; for other requests "
    "answer normally. The writer's latest message and voice guidance still govern.\n"
    "[MARGINALIA_SCENE_DIRECTION_V1]\n{direction}\n[/MARGINALIA_SCENE_DIRECTION_V1]"
)


def normalize_scene_direction(value: str) -> str:
    normalized = "\n".join(value.splitlines()).strip()
    if len(normalized) > MAX_SCENE_DIRECTION_CHARS:
        raise ValueError(f"scene direction is limited to {MAX_SCENE_DIRECTION_CHARS} characters")
    return normalized


def performance_messages(
    *, scene_direction: str = "", craft_note: bool = False
) -> list[dict[str, str]]:
    """The system blocks a writing turn adds for this conversation, possibly none."""
    messages: list[dict[str, str]] = []
    if craft_note:
        messages.append({"role": "system", "content": CRAFT_NOTE})
    if scene_direction.strip():
        messages.append(
            {
                "role": "system",
                "content": _DIRECTION_FRAME.format(direction=scene_direction.strip()),
            }
        )
    return messages
