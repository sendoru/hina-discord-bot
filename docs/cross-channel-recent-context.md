# Unified recent personal conversations (#696)

A switch between public channels in one guild, or from a public guild channel to the
owner's DM, is not itself a new conversation session.

## Read path

1. Keep the existing stored scopes. Discover other-channel candidates from retained
   completed `turns` backed by an exact matching `shared_calls` record (public at capture).
   Use the requesting owner and, for a guild reply, that guild only; never discover another
   DM, private source, or archive. A positive session gap limits candidate discovery to 24h;
   zero disables the time bound.
2. Before reading body text, check the live guild allowlist, membership, supported public
   text-channel type, default-role visibility, requester and bot view/history permissions,
   source memory reads and chatlog mode. In DM, require `PUBLIC_SERVER_MEMORY_IN_DM`.
   Current-channel/DM direct history retains its own memory policy. Fail closed on missing
   channels or members. Auto-discovered threads (even public ones) remain excluded.
   Re-resolve the guild/channel and check permissions again after asynchronous membership
   reads, including previously admitted sources. Run other context I/O before permission
   discovery, so history selection begins without an intervening await.
3. Query the newest `HISTORY_TURNS` (default 20) completed turns across admitted scopes as a single
   chronological tail (UTC completion timestamp, DB row ID). There is no per-source quota. Source discovery can
   stop after admitting HISTORY_TURNS distinct sources, since no older source could
   contribute to that tail. Recheck the source read policies and capture-public provenance
   at the repository read. Do not include older shared summaries or orphaned shared calls.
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
   Preserve implicit channel side replies with their originating scope and
   `source_implicit_channel_reply` marker; the classifier can use them as context
   (`personal_side_reply`), but they are not deterministic direct-request anchors.
   Do not automatically expand this timeline to previously quoted third-party sources.
   Current-channel ambient messages and explicit reply chains remain separate. No
   automatic `public_server_context` injection is needed; the legacy field may still
   be read in older traces or supplied by offline evaluation callers.

The storage schema, raw retention, explicit history tools, structured memories and reset
policy are unchanged. Public origin does not permit exposing another server's dialogue in
a guild. Current-channel questions use source metadata rather than keyword filtering.
