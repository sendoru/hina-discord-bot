# Recent-context restart and hydration semantics

Server recent context is an ephemeral, bounded conversation aid. After a process restart or after
chat-log capture is re-enabled, Discord history may be used to rebuild the recent window.

## Canonical recent-row contract

Live Gateway capture and history hydration use the same row fields:

- `message_id`
- `role`
- `author_user_id`
- `reply_target_user_id`
- `direct_trigger` and, when available, `trigger_kind` (explicit call or automatic response)
- `reply_to_message_id` for a verified same-channel Discord reply or tracked Hina delivery
- original Discord timestamp
- bounded display name/content

Timestamps come from Discord when available. Live assistant rows use the real Discord message ID
and text for each delivered part. Each part links back to the request and the request's author.

## Selecting channel context

An explicit reply chain keeps its causal order and strongest budget reservation. Within the regular
channel stream, `speaker_thread` gets priority for the current author's explicit call, Discord reply
to Hina, or request with a confirmed delivery and no Discord reply. A Hina response with a confirmed current
recipient also qualifies unless it is an implicit response to a reply addressed elsewhere. Such a
request and its automatic Hina response both stay `speaker_related`; retained provenance preserves
this distinction after restart. `speaker_related` also covers a participant replying to the current
author. Ambient chat keeps a smaller reservation so that other participants can carry a topic
forward. The selected channel messages are restored to Discord order before serialization.
The provider input serializes authorized background context in purpose-scoped reference blocks,
placing stored conversation history after other background data and the current channel stream
last, near the current utterance. Current speaker/interaction metadata and the explicit reply
chain remain adjacent to that utterance in a separate current-turn message. This is a presentation
order only: selection, budgets, deduplication, row ordering and egress policies are unchanged.

The final provider-only dialogue projection adds `reply_target_name` to Hina's channel replies
when the known recipient ID matches a display name in the admitted current speaker, channel rows,
or explicit reply chain. The original linked message is preferred; conflicting names without an
exact match or missing evidence leave only the ID. This does not fetch Discord data, persist names,
change the privacy boundary, or alter selection/order. A delivered reply establishes what Hina said
and to whom, not that her claims or guesses about that recipient were true.

`CHANNEL_RELATED_CONTEXT_MAX_CHARS` (default 900, range 0–12000) and
`CHANNEL_RELATED_CONTEXT_MAX_MESSAGES` (default 4, range 0–18) are runtime caps for
`speaker_related`. Either zero disables automatic selection of that slice, not explicit reply
chains. The existing one-third remaining character allocation and shared 18-message/channel
budget still apply; increasing a cap does not reserve additional space.

## Restart and missing evidence

Hydration collects recent Discord references and looks up assistant deliveries in the already
retained turn metadata for the same channel. A delivery can identify its originating request and
recipient. If its mapping is absent, ambiguous, withdrawn, or pruned, the addressee stays unknown
unless Discord supplies a verified reply. Timestamp proximity and answer text do not establish
an addressee. The lookup restores the existing history-derived flag where available, without
restoring its source text. Live-only provenance expires with the buffer.

The existing recent limits and reset cutoff apply. The latest explicit reply can still be selected
through the live Discord reply path even if it precedes that cutoff. See [Reply source continuity](reply-source-continuity.md).
