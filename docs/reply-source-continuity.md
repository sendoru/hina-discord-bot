# Reply source continuity

With guild chatlog enabled, an explicit Discord reply can include up to six
messages from the same channel. Hina follows Discord replies and uses the delivery
IDs in retained conversation turns to find the Discord message that prompted one
of her own answers. Every delivered chunk can lead back to its trigger. The chain
shows the selected live chunk and preserves the current speaker and direct reply
target's attribution.

Hina checks the channel, author and applicable permissions. A missing, deleted
or unreadable message ends the walk. Older links stop at the conversation reset
cutoff. If a turn was forgotten, pruned or never saved, its delivery mapping is
unavailable. An explicitly selected message can still be included on its own.
Restarting Hina or expiring the recent-message buffer leaves retained delivery
mappings available.

In `full` mode, the chain can include different users connected by these reply
links. In `bot_interactions_only`, the chain stops at another user's message.
DMs retain their existing personal history and direct-reply behavior. Channel
chatlog settings continue to control guild reply-chain context.

The direct reply and prior triggers have priority within the existing shared
channel character budget. Text and media use the same selected guild chain, with
separate transfer limits for images and audio. Excerpts are marked when truncated.

Ordinary follow-ups without an explicit reply can still include short reference
excerpts from the caller's most recent buffered answer in `full` mode. The
excerpts expire with the buffer. Explicit chains use Discord's live messages and
the retained delivery IDs. All reply text is treated as reference data.
