# Interaction chronology (#684)

Store v5 records only the first/last admitted completed turn's Discord message ID and associated delivery IDs per conversation scope. Dates are derived from Discord Snowflakes, not from SQLite insertion time. No model call, text copy, or additional runtime configuration is introduced.

- Only recorded human explicit/implicit completed turns contribute; bot/withdrawn/unknown provenance is excluded. Legacy migration backfills retained live turns, not debug archives: old forget/purge operations did not remove archives, so automatic resurrection is unsafe.
- The current speaker receives only a bounded time range for their current channel or DM, subject to memory read and chatlog settings. Absence is not evidence that this is the first meeting. All ranges are partial; the earliest observation is a lower bound on acquaintance duration, not necessarily the first meeting or a measure of intimacy.
- Raw pruning and ordinary conversation reset do not delete the endpoints. Explicit user/realm/channel/global memory deletion does. If an endpoint's source or delivery is deleted, its scope's range is conservatively invalidated; a subsequent completed turn starts a new partial range.
- Analysis-data reset preserves the chronology as persistent memory, not raw text. Preparation follows the existing backed-up offline migration procedure.
- Cross-channel authorization and explicit earliest exchange retrieval (including independently verified archived sources) remain #684 follow-up work. No archive data is automatically injected.
