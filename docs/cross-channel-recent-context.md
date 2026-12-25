# Unified recent personal conversations (#696)

A switch between eligible spaces is not itself a new conversation session. The
owner's DM is a private aggregate space; a guild reply retains the guild's public
disclosure boundary.

## Read path

1. Discover candidates from retained completed `turns`, keyed to the requesting
   user. A positive session gap limits candidate discovery to 24h; zero disables
   the time bound. Never discover another DM, another user's turns, failed turns,
   archives, or ambient conversations.
2. The destination determines the source policy:
   - **Guild reply:** select current-guild sources with an exact matching
     `shared_calls` record (public at capture). Check live guild allowlist, membership,
     supported public text-channel type, default-role visibility, requester and bot
     view/history permissions. Fail closed on missing channels or members; automatically
     discovered threads (even public ones) remain excluded in guild replies.
     Re-resolve the guild/channel and recheck permissions after asynchronous membership
     reads. Run other context I/O before permission discovery so history selection
     begins without an intervening await.
   - **Owner DM:** when `PUBLIC_SERVER_MEMORY_IN_DM=true`, admit that user's
     retained completed guild exchanges from both public and private text channels,
     public/private threads, and forum posts. The historic setting name is retained
     for compatibility. No `shared_calls`, `exportable`, capture-public marker,
     or live Discord membership/channel lookup is required. The operation reads
     locally retained personal exchanges, not Discord originals, so it also works
     if the source is archived, deleted, or the user/bot has left. An explicit
     guild allowlist still constrains sources. This does not authorize fetching
     other users' messages, expanding references, or copying separate stored ambient
     context; the exchange consists of the stored speaker input and delivered reply.
   - Both paths retain source memory read and chatlog gates. Current-channel/DM
     direct history retains its own memory policy.
3. Query the newest `HISTORY_TURNS` (default 20) completed turns across admitted
   scopes as a single chronological tail (UTC completion timestamp, DB row ID).
   There is no per-source quota. Source discovery can stop after admitting
   HISTORY_TURNS distinct sources, since no older source could contribute to that
   tail. Recheck source read policies and enforce the owner/destination boundary
   at the repository read; guild reads also recheck capture-public provenance.
   Do not include older shared summaries or orphaned shared calls.
4. Apply `CONVERSATION_SESSION_GAP_MINUTES` (default 480; positive values also impose the
   24h absolute limit) and `HISTORY_MAX_CHARS` (default 16000) jointly to the entire tail.
   Keep complete user/reply pairs; no per-channel character limit or truncation.
   `RECENT_CONTEXT_WINDOW_MINUTES` controls current-channel ambient context only.
5. Use the selected turns once per answer in followup routing, classifier context sampling,
   routing size accounting and final assembly. Explicit replies retain causal priority.
   Deduplicate already-visible requests and verified assistant delivery IDs against live
   channel and reply context after the turn/character budget; do not backfill older turns.
   Routing and classifier speaker history use the same exchange completion-time order,
   including live copies; unmatched live messages use their own timestamps.
   Only fully selected causal rows can stand in for stored classifier context. Prefer
   complete stored exchanges to duplicate speaker-lane fragments.
6. The model receives one chronological sequence: `personal_recent_conversation` in a
   guild or `conversation_history` in DM, projected as historical exchanges with source,
   scope_relation, time, author/reply target and available reference-derived provenance.
   The DM guild-source relation is `owner_guild_in_dm`, not a claim that the source is public.
   Preserve implicit channel side replies with their originating scope and
   `source_implicit_channel_reply` marker; the classifier can use them as context
   (`personal_side_reply`), but they are not deterministic direct-request anchors.
   Do not automatically expand this timeline to previously quoted third-party sources.
   Current-channel ambient messages and explicit reply chains remain separate. No
   automatic `public_server_context` injection is needed; the legacy field may still
   be read in older traces or supplied by offline evaluation callers.

The storage schema, raw retention, structured memories and reset policy are unchanged.
The explicit DM owner history mode (see [history tool](chat-history-tool.md)) uses the same
retained source policy without automatic recency limits. Live Discord permissions remain unchanged. Public origin does not permit exposing another server's dialogue in
a guild. Current-channel questions use source metadata rather than keyword filtering.
