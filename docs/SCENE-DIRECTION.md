# Scene direction (experimental)

## For the writer

Just above the message box, beside Mode, there is now a small **Scene
direction** link. It is
optional. If you never open it, nothing about Marginalia changes.

Open it when a scene depends on what people do not say. Write a few plain
sentences about how the scene should be played, the way you would brief an
actor:

- She wants absolution without inviting further questions.
- Let the confessions before hers decide how forthcoming she is.
- The priest understands more than she says.
- Neither of them puts that understanding into words.

Then write as usual. Marginalia treats the direction as instructions about
performance. It is not story text: it is never added to your manuscript, your
Story Bible or the story so far, and replies should not repeat it back to you
in the prose.

The direction belongs to the conversation you set it in. It stays in use for
that conversation until you edit it or press **Clear**, and the link shows
"on" while it is. Other conversations are not affected. If you type a
direction and send your message without saving, it is saved for you first.

The tick box **Prefer implication to explanation in this conversation** is
separate. It asks Marginalia to stop the narrator explaining what a line
really meant, and to leave open questions open. Leave it off when you want
things stated outright. You can use the box, the direction, both or neither.

If a scene still comes out too explicit, too coy, or wrong in some other way,
that is exactly what we want to hear about: what you asked for, what you got,
and how much nudging it took.

## For the operator

- Storage: two optional keys on the conversation record,
  `scene_direction` (at most 2,000 characters) and `craft_note`. They are
  written only when set. A conversation that never uses them is stored
  byte-for-byte as before.
- Delivery: `performance_direction.performance_messages` adds up to two system
  blocks after the Story Bible block on writing turns of that conversation.
  Research turns do not receive them. The blocks are part of the frozen
  request, counted by admission and by maintenance planning.
- Changing either value advances the conversation revision
  (`PUT /sessions/{id}/direction` with `expected_revision`), so an edit made
  while a reply is being written fences that reply like any other change.
- Observation: each directed turn logs one `performance_guidance` telemetry
  line with the conversation, revision, whether the craft note was on and the
  direction's length. The text itself is not logged.
- Removal: a release without this feature reads these conversations normally
  and ignores the two keys. They disappear from a record the next time that
  release rewrites it. No manuscript, Story Bible or summary data refers to
  them, so nothing needs migrating.
- Evidence and limits: the experiment records are kept with the private
  development records and are not part of this repository.
