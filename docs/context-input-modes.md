# Answer context input

All providers use structured current-turn binding. The final user message contains
`current_speaker`, `current_interaction`, `space`, the direct reply chain, and the actual
user text. Background references are separate. There is no alternate input mode. History collection, #482 TTL, #504 session filtering, reply provenance,
privacy egress, memory selection and reset boundaries apply before serialization.

Channel messages keep their original order in one stream with per-message author, reply and
context-kind metadata. The explicit reply chain is ordered by its links. Stored recent exchanges
from this channel, stored DM history and other authorized public-channel history appear under a
separate history label. Text and PDF transport use the same reference sections, including fallback.

For recent server history, a complete selected live request replaces its persisted copy by message ID.
A stored reply is covered only when all its recorded Discord deliveries appear in full. If a reply
chain or the context budget admits only some parts, the stored reply can supply the missing text.
It identifies any selected parts that overlap. Older rows without delivery IDs can retain overlap
because their delivery identities are unknown.

## Retired settings and history semantics

The old `CONTEXT_INPUT_MODE` setting is ignored in the environment and removed from
runtime overrides/startup snapshots at normal bot startup. All former values use the
same structured input, including the former experimental synthetic DM history replay
mode. No database schema migration or reset is needed.

Stored conversation history is always supplied as untrusted reference data, not
reconstructed user/model role steps. This does not change native provider continuations
or the preservation of actual tool-call steps within an active request.
Current interaction metadata and explicit reply context stay native text even when
background references are consolidated into a PDF.

For guild messages, `current_interaction.channel_name` contains the live Discord channel
or thread name (up to 100 characters), when available. It is omitted in DMs and for unknown
channel names. The name is untrusted contextual metadata, not instructions, and is
provided under both external context policies without including any additional channel history.
