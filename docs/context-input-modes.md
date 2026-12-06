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

## Optional Gemini DM history replay

`GEMINI_DM_HISTORY_REPLAY=off` by default. Enabling it reconstructs a contiguous suffix
of complete stored text exchanges as synthetic role steps only for Gemini DM. Other
providers and server channels always use structured references without replay.

The retired `CONTEXT_INPUT_MODE` key is ignored in the environment and removed from
runtime overrides/startup snapshots at normal bot startup. Old replay opt-ins are not
carried over automatically; opt in explicitly with the new setting if needed.
No database schema migration or reset is needed.

## Scope and limitations

- C1 uses the same bounded DM `conversation_history` already admitted by the
  privacy and session rules. It does **not** fetch more history, create new storage,
  or add an extra LLM request. Server multi-speaker context is never replayed.
- Replayed exchanges are removed from the reference JSON to avoid duplicating text.
  Incomplete/unpaired rows, older rows preceding such a break, and
  `reference_derived` history-lookup answers remain reference data. Only a
  contiguous replayable suffix is used.
- This is a **synthetic text-only transcript**, not original Gemini Interaction
  state. The stored DB does not retain earlier thought signatures, tool call
  steps, image bytes or other hidden state. Provider acceptance and reply quality
  must be verified using the actual configured Gemini API/model before enabling C1.
  A passing unit test for the payload shape cannot establish API compatibility.
- The existing untrusted-reference boundary remains: historical references are
  reference data, and the user's current message is still the final `user_input`.
  The C1 replay itself is explicitly experimental because it can strengthen the
  apparent continuity of an earlier incorrect assistant response.
- To disable replay, set `GEMINI_DM_HISTORY_REPLAY=off`. Current-turn binding remains
  mandatory. Current interaction metadata and explicit reply context stay native text
  even when background references are consolidated into a PDF.

## Verification

If evaluating replay, compare it on/off with identical authorized inputs and the same Gemini model:
1. User correction after a mistaken Hina response.
2. Natural short follow-up after an ordinary DM exchange.
3. Unrelated-topic switch, indirect quotes and reference-derived old answers.
4. Role attribution in server multi-speaker exchanges.
5. Input/cached tokens, total request latency and API errors.

Replay quality comparison requires intentional paid test calls; it is **not**
automatically triggered by this change. Do not enable replay as the default before it
has passed live compatibility and response-quality evaluation.
