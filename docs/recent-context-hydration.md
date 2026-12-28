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

### Runtime budgets

All selected channel rows share `CHANNEL_CONTEXT_CHARS` (default 6000, range 0–12000)
and `CHANNEL_CONTEXT_MAX_MESSAGES` (default 18, range 0–100). The former counts message
body characters, not serialized JSON, token counts, the current request or the separate
personal-history timeline. Media-only rows still consume a message slot.

The following lanes are selected in order, with independent hard caps. Each row in the table
names a configuration prefix; append `_MAX_CHARS` and `_MAX_MESSAGES`.

| Priority / lane | Config prefix | Characters | Messages |
| --- | --- | ---: | ---: |
| Explicit reply chain | `CHANNEL_REPLY_CONTEXT` | 4000 | 6 |
| Prior reference material | `CHANNEL_PRIOR_SOURCE_CONTEXT` | 1200 | 2 |
| Request-specific target history (basic) | `CHANNEL_TARGET_BASIC_CONTEXT` | 1200 | 3 |
| Request-specific target history (deep) | `CHANNEL_TARGET_DEEP_CONTEXT` | 2400 | 8 |
| Direct speaker thread | `CHANNEL_THREAD_CONTEXT` | 3000 | 8 |
| Speaker-related surrounding conversation | `CHANNEL_RELATED_CONTEXT` | 900 | 4 |
| General channel discussion | `CHANNEL_AMBIENT_CONTEXT` | 2000 | 18 |

Only one target-history mode is used per request. Each lane receives the smaller of its cap
and the remaining shared budget; unused space remains available to subsequent lanes.
There are no fractional allocations or extra direct-thread backfill. A zero character or
message cap disables selection of that lane, without changing capture, access rules, or
the separate personal history. Reply/current-turn anchors keep priority within their lane
and selected channel rows are restored to chronological order. With tight shared limits,
a higher-priority lane can exhaust the budget before later lanes. Character caps range
0–12000 and item caps 0–100. These are maximums, not guaranteed quotas.

The candidate collection limits are separate: `CHANNEL_CONTEXT_CANDIDATE_MESSAGES` (30,
1–100) controls per-channel buffering and hydration; changing it clears and rehydrates
the buffer. `RECENT_CONTEXT_WINDOW_MINUTES` controls the time window (default 60 minutes, range
15–720 minutes / up to 12 hours). The candidate count and selection budgets still apply.
`CHANNEL_REPLY_LOOKUP_DEPTH` (6, 1–20) limits live chain traversal in logged server channels,
subject to the same authorization, reset checks and timeout. Basic/deep target lookups use
`CHANNEL_TARGET_{BASIC,DEEP}_LOOKUP_MESSAGES` (120/300, 1–1000) and
`CHANNEL_TARGET_{BASIC,DEEP}_LOOKUP_DAYS` (1/7, 1–30); their character and message caps also
bound each candidate target's collection, then apply to the combined selected lane.
Increasing a selection cap cannot recover candidates that were not collected or retained.
Recent-buffer/reply-source snippet limits and media budgets are unchanged; target history
uses its configured text cap instead of the former fixed 2400-character per-row clipping.
The runtime dashboard separates these collection settings from the selection budgets and
from personal history/privacy. All new settings support startup environment values,
runtime overrides and resets.

## Restart and missing evidence

Hydration collects recent Discord references and looks up assistant deliveries in the already
retained turn metadata for the same channel. A delivery can identify its originating request and
recipient. If its mapping is absent, ambiguous, withdrawn, or pruned, the addressee stays unknown
unless Discord supplies a verified reply. Timestamp proximity and answer text do not establish
an addressee. The lookup restores the existing history-derived flag where available, without
restoring its source text. Live-only provenance expires with the buffer.

The existing recent limits and reset cutoff apply. The latest explicit reply can still be selected
through the live Discord reply path even if it precedes that cutoff. See [Reply source continuity](reply-source-continuity.md).
