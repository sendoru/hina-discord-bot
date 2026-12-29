# Dashboard observability and local admin foundation

The dashboard started as a read-only observability surface. Local admin writes are now opt-in and
flow through an audited command queue that is executed by the owning bot process; the existing
read repository remains read-only.

## Install and run

Install the optional dashboard dependencies:

```bash
uv sync --extra dashboard
uv run hina-dashboard
```

The dashboard reuses the normal runtime database/log paths by default:

```dotenv
DATABASE_PATH=data/hina.sqlite3
USAGE_LOG_PATH=data/logs/usage.jsonl
EVENT_LOG_PATH=data/logs/events.jsonl
```

Dashboard-only overrides are available when a different mounted/read-only view is needed:

```dotenv
DASHBOARD_DATABASE_PATH=
DASHBOARD_USAGE_LOG_PATH=
DASHBOARD_EVENT_LOG_PATH=
DASHBOARD_HOST=127.0.0.1
DASHBOARD_PORT=8765
DASHBOARD_ENABLE_WRITES=false
```

Keep `DASHBOARD_HOST=127.0.0.1`. The service still has no authentication. `DASHBOARD_ENABLE_WRITES`
defaults to false and, until authentication is added, write mode refuses non-loopback hosts.

The dashboard currently exposes the following read-only routes:

- `/`: retained telemetry overview and recent traces
- `/traces`: server-side filtered/paginated turn traces
- `/traces/{turn_id}`: correlated stored turn + event/usage/exchange timeline
- `/analytics`: model/search routing and API usage analytics
- `/usage`: daily and per-user API usage
- `/conversations` and `/conversations/{id}/context`: bounded raw-turn inspection and nearby turns
- `/memory`: structured-memory list/filter view
- `/memory/{id}`: memory provenance/source-turn detail
- `/server-memory`: server shared memories, evidence, and review status
- `/relationships`: target-scope FULL/raw relationships + effective relationship profile
- `/state`: effective memory/chat-log inheritance and manual notes
- `/summaries`: retained shared/public summary status
- `/memory/cursors`: structured extraction cursor/pending state
- `/reconciliation`: shadow reconciliation proposal review
- `/reconciliation/{id}`: old/new memory comparison and extraction context
- `/admin/runtime`: queued runtime configuration set/reset + recent action audit
- `/admin/prompts`: dynamic instruction/runtime knowledge list/edit/state/remove + recent action audit
- `/healthz`: database/telemetry source health

The HTML surface is intentionally desktop-oriented and server-rendered. It uses no client-side
application state and does not add new content telemetry.

## Required database schema

Startup validates the complete recorded current `store`, `settings`, and `admin`
schema through the shared read-only validator, before creating the app or command
writer. Unprepared, older, incomplete, future-version, or drifted business schemas
are refused instead of returning partial results or hiding memory controls.
Dashboard never creates a missing database, registers a baseline, or runs migrations.

For an unversioned current schema, inspect with `hina-prepare-db --dry-run` and
follow the [offline preparation procedure](db-initialization.md). Older unversioned
schemas are refused; convert them with `hina-upgrade-legacy-db` from a version before
#463, as that page describes. Stop all writers and use the backup procedure.
The validator checks metadata and migration history, not application row contents.

Current business tables/columns are queried directly. Optional maintenance/audit
metadata such as `observability_epochs` still works when absent and is read when
present. Empty cursor rows and missing source messages remain valid data states.

## Read/write boundary

`AdminRepository` still opens SQLite with `mode=ro` and `PRAGMA query_only=ON`. It never constructs
the production `Store`, so normal inspection paths cannot migrate or mutate runtime data.

When local write mode is explicitly enabled, POST handlers may only append typed requests to the
`admin_commands` queue through `AdminCommandWriter`. The production bot remains the schema owner and
executes queued actions in its own process, so runtime-only side effects (for example recent-buffer
clears or cached runtime settings) stay synchronized with persistent state.

Completed command rows retain action/target/result/error audit metadata but scrub the original payload.
A command that was `running` when the bot stopped is marked failed on restart rather than retried
automatically.

In the audit table, open Result JSON, Error details, or Action details to read the full
Action and Target. Select the Action or Target cell value to copy it.

Existing raw-retention behavior is unchanged. The dashboard does not turn `turns` into a permanent
conversation archive; it can only inspect rows that the normal bounded retention policy still keeps.

## Memory, recent-context, and note controls

`/state` remains the effective inheritance/notes inspector and, in local write mode, also exposes
queued controls for memory mode, recent-context mode, user/server notes, recent-buffer clearing, and
automatic-memory purge. Scope IDs are reconstructed and validated server-side before queueing.

Destructive memory purge requires an explicit confirmation checkbox. The bot process executes the
action under the same channel/memory locks and uses the same Store/recent-buffer operations as the
Discord commands.

## Prompt-state editing

`/admin/prompts` exposes the existing dynamic instruction and runtime knowledge registries. The
dashboard reads their persisted rows through the read-only repository, while add/edit/enable/disable/
remove operations are queued and executed by the bot process through `InstructionRegistry` and
`RuntimeKnowledgeRegistry`.

Active dynamic instructions are trusted administrator response guidance. They take precedence over
adjustable default style, verbosity, and presentation guidance, not fixed policy, privacy, permissions,
identity/immersion, or Discord transport constraints. See [Prompt budget](prompt-budget.md).

Registry validation remains authoritative, including instruction active-budget limits, ID/content
limits, knowledge kind/awareness validation, and keyword/subject bounds. Remove operations require an
explicit confirmation. Submitted instruction/knowledge bodies are scrubbed from the admin-command row
after completion.

The inventory starts with compact, expandable read-only rows and separate edit controls. Search
matches persisted ID/content/keywords/subjects; kind and enabled filters are local to the page.
The counts and character limits come from the registries. New knowledge requires an explicit
awareness choice. Field validation runs before enqueueing, and the bot repeats validation when
executing the command (including state-dependent limits). With JavaScript, item-level updates
preserve other drafts and filters; uncertain submissions can be reconciled with the original
request nonce via Check again. A normal form submission remains available as a fallback.
Server/user notes remain in Memory & Context (`/state`), not in the global prompt registries.
This UI does not change knowledge retrieval, scopes, or prompt assembly.

## Runtime configuration editing

The runtime editor never updates `runtime_config` directly. POST actions append `runtime.set`,
`runtime.reset`, `runtime.reset_all`, or `runtime.provider` commands to the audited queue. The bot applies the changes
through RuntimeSettings and refreshes recent-context side effects. **Clear All Overrides** shows the
number of stored rows (including obsolete keys), asks for confirmation, and clears all overrides
present when the command executes. The startup snapshot and all unrelated data are preserved.

CLI (from the same environment as the bot):

```sh
hina-reset-runtime-config                      # dry run, counts overrides
hina-reset-runtime-config --yes                # enqueue; bot applies it without restart
hina-reset-runtime-config --yes --offline-confirmed  # only with all DB writers stopped
```

Use `--database PATH` to select an explicit database. The default follows environment,
`.env.local`, then `.env` precedence. The live command reports a queued ID, not completion;
check Recent runtime actions in the dashboard. An offline reset refuses pending/running
runtime commands so they cannot silently reintroduce overrides on startup. The live reset
restores the **running process's startup values**, not edits to dotenv files made since startup;
restart to load those edits.

The editor shows the persisted DB override, its source, and the startup value captured by the
bot when a snapshot is available. Startup values without a snapshot are marked unavailable.
Settings can be searched in either access mode. On narrower screens, each row shows the setting,
current value, source, and edit action when writes are enabled. Open the information button for the
internal key, type, timestamps, and constraints. Editors use the full row width. Open **Change route**
under LLM_PROVIDER to edit the provider and all model IDs together. Individual reset actions appear
for stored overrides. Override maintenance contains the bulk reset action.

Recent actions in Runtime Config, Prompt State, and State show compact rows on narrow screens.
Open **Result JSON** or **Error details** to read and copy the full output. The command ID and target
can also be copied directly from the row.

## Turn correlation

Discord request lifecycle telemetry and LLM usage telemetry already share an opaque `turn_id`.
Newly stored `turns` rows now persist that same ID, allowing later dashboard pages to join:

```text
stored input/reply
    ↕ turn_id
events.jsonl
usage.jsonl
discord-usage.jsonl
```

The current schema requires the nullable `turn_id` column. Rows migrated from older
versions may still contain `NULL` because historical trace correlation cannot be inferred.
Dashboard refuses pre-migration schema files; it does not synthesize missing columns
or upgrade the database on read.

## Telemetry files

`TelemetryReader` reads the active JSONL files and the current three `RotatingFileHandler`
backups in oldest-to-newest order. Malformed JSON lines are ignored so an interrupted final write
does not make the whole snapshot unreadable.

The reader derives `discord-usage.jsonl` from the configured usage-log directory, matching
`UsageLogger`.

Telemetry retention remains file-rotation based. A future UI must report the actual oldest/newest
available timestamps instead of promising a fixed number of retained days.

## Current UI semantics

### Overview

The overview reports the actual retained telemetry window, source-file availability, trace/status
counts, model-tier counts, aggregate exchange token usage, web-search usage, memory post-processing
failures, and recent safe error fingerprints.

Totals come from `discord-usage.jsonl` where possible so per-call rows are not double-counted.
Background server-memory extraction is recorded in `usage.jsonl` with the originating
turn ID when available, and is excluded from the Discord exchange total.

### Traces

A trace combines all retained rows sharing one opaque `turn_id`:

```text
turn.received / turn.completed / turn.failed
        +
usage.jsonl answer/classifier/memory rows
        +
discord-usage.jsonl exchange aggregate
        +
bounded SQLite turn, when still retained
```

Missing sources are expected. Rotation can remove telemetry before a raw turn expires, and bounded
raw retention can remove the stored message before telemetry rotates. The UI shows correlation
availability rather than treating either case as corruption. The Raw status filter uses the
recorded status. The degraded badge marks completed traces with observed issues.

On a single trace, **Latency breakdown** shows the measured preflight and turn-stage
durations instead of analytics averages. Failed turn events can also contribute any
stage timings they retained; the delivery stage falls back to reply telemetry when
it is absent from the terminal event. Unrecorded stages display as `—`, never zero.

Generation attribution follows the aggregate analytics definition: answer calls
and active model-route classifier calls, excluding shadow routing. It is only
computed when all critical API calls and the generation stage have measured times.
Stages may overlap, so their durations are not additive. No new telemetry is stored.


### Context / provenance

Each successfully stored turn may include a bounded `context_provenance` snapshot describing the
context that Python admitted to the answer request. The snapshot is metadata-only: it records section
counts, message/memory identifiers, ownership relation, provenance class, access/projection, visual
reference metadata, and adapter/provider egress decisions, but it does not copy channel messages,
memory contents, lore bodies, or image bytes.

Trace detail renders this as:

- current-channel / cross-channel-memory decisions,
- adapter and final provider-boundary allowed/blocked counts,
- admitted channel/reply/public/lore/visual sources,
- structured-memory item ids with projection/access and current lifecycle state,
- the bounded causal `memory_context` excerpt when that already-retained data can be correlated by
  message id.

DM conversation-history and server personal-recent slices record the exact source message ids without
copying their text. Structured-memory provenance is derived from the same access rules as request
projection and defaults to active Store items only.

If generation fails before the turn can be stored, a content-free `context.provenance` usage event
still records section counts, scope flags, and blocked-row counts for the trace. It deliberately does
not carry source contents or structured-memory text.

The detailed snapshot is bounded independently from provider context. If its source/item cap is
reached, the trace shows omitted counts instead of silently implying that the displayed metadata is
complete.

Reference-gated factual recall now uses this same schema. Trace detail shows the detector reason,
terminal status, bounded candidate/relevant counts, selected memory item ids, and authorization reason
without copying factual memory contents into telemetry. The corresponding structured-memory rows use the
`authorized_factual_recall` projection so operators can drill into the selected items through the
existing memory inspector.

### Conversations

The conversations page only queries the existing `turns` table. Search and pagination happen in
SQLite through the read-only repository. Starting the dashboard still does not change
`HISTORY_TURNS` or preserve old messages.

## Search and local-time UX

The dashboard has one display/search timezone. It is resolved as:

1. `DASHBOARD_TIMEZONE`
2. `RUNTIME_TIMEZONE`
3. `Asia/Seoul`

SQLite and telemetry timestamps remain stored in UTC. Dashboard `datetime-local` controls are
interpreted in the configured dashboard timezone and converted to UTC at the query boundary.
Rendered timestamps are converted back to the dashboard timezone.
The display timezone appears in the mobile navigation menu or the desktop sidebar.

High-traffic inspection views expose quick local-time windows such as Today, 1h, 24h, 7d and 30d.

`/conversations` and `/memory` expose content search as a primary control rather than hiding it
among metadata filters. Matching fields are shown with a short escaped snippet and highlighted match.
Conversation search covers input, reply and message ID; memory search covers content and source
message IDs.

Conversation results also link to a bounded same-scope context view showing nearby turns around the
selected result. This is a read-only inspection helper and does not expand runtime retention.

## Responsive/mobile layout

The dashboard uses the same server-rendered HTML on desktop and mobile. No separate mobile app or
JavaScript navigation layer is required.

At 1000px and below the grouped sidebar becomes a native disclosure showing the current section.
Escape closes the menu and returns focus to its toggle. The menu also closes when focus moves out.
The header includes the access mode and display timezone. Metric groups use two columns on phones.
Traces, Memory, and Reconciliation use compact result cards at phone widths. Shared summaries and
Cursors reflow table rows into labeled fields. Numeric cells keep each value and its unit on one
line. Dense analytical tables retain local horizontal scrolling. Conversation results keep their full Input and Reply in a disclosure, with search
matches or previews in the list. All raw IDs and values remain available.

## Observability epochs

Successful analysis-baseline resets append `observability_epochs(id, reset_at)` without copying the
epoch ID into every JSONL row. The dashboard assigns retained telemetry to a generation by timestamp:

- data before the first reset is `legacy`,
- epoch `N` starts at reset `N` and ends immediately before the next reset,
- the newest epoch is the current analysis baseline.

When at least one marker exists, telemetry-based pages default to the current epoch. Overview is always
current-epoch scoped; Traces and Analytics can explicitly select a historical epoch,
`legacy`, or `all`.

This default prevents fields introduced after an older deployment from being silently compared with
rows where those fields did not exist. Selecting `all` is intentionally allowed for coarse historical
inspection, but the UI warns that missing fields may represent schema-generation differences rather
than runtime zero/false values.

Rows without a valid `at` timestamp cannot be assigned to a specific epoch and are excluded from
epoch-scoped views. They remain visible when `all` retained telemetry is selected.

## Daily usage dashboard

`/usage` groups logical API request rows from the retained `usage.jsonl` and its rotating
backups by local calendar date in the configured dashboard timezone. Presets include today.
Custom ranges are inclusive and limited to 366 days. The URL retains the period, filters
and user ranking sort. User selections can be combined in the request filters. Custom date
fields are shown when the custom period is selected. The usage summary includes coverage and
unattributed requests. Daily charts use a denser layout for longer periods and link to the exact
daily values, including zero and unobserved values.

- One recorded logical request counts once, including errors and timeouts. Retries inside
  that request count with their parent; separately logged calls such as tool continuations
  count separately. This is a count of logical requests, not provider HTTP attempts. Routing
  events and Discord exchange totals contribute no requests or tokens.
- New calls have an opaque request ID. Legacy OpenRouter calls with a generation ID are
  deduplicated by generation ID. Other legacy records can only be deduplicated if their
  JSON rows are identical. Token totals sum known fields, including recorded partial usage
  on errors, and retain Gemini interaction deltas when supplied by the writer.
- Returned model identifiers appear when recorded. Requested names carry a
  `(requested)` label when the provider's actual model is unavailable. This includes much
  of the legacy Gemini history and Decision calls. A Gemini generateContent response
  contributes its returned model version when provided.
- Linked turns count distinct trace IDs among matching requests. A turn can appear in
  multiple model or purpose groups. The dashboard resolves user/server/channel using
  exact trace matches in retained successful, failed and archived DB rows. Existing
  scope-only telemetry can identify DM or server even without a DB match. System tasks,
  older unlinked calls and pruned or privacy-limited turns can appear as Unknown / system.
- Days with no request log entries show missing coverage. An observed day with no matching
  requests displays zero recorded matches. The observed date range and token row counts
  are evidence of availability, since gaps, retention and partial days limit completeness.

The dashboard reads the operational database through its existing read-only connection
and turn-ID indexes. Request rows are normalized into an in-memory SQLite table per page
load for filtering and aggregation. There is no persistent usage or aggregate table,
schema migration, or historical backfill.

## Routing and usage analytics

`/analytics` reads only retained `usage.jsonl` and `discord-usage.jsonl` telemetry. It does not
persist aggregates or copy prompts/messages into an analytics store.

The page separates several different questions instead of mixing them into one total:

- answer routing: FAST/SMART, deterministic baseline -> final tier, semantic status/level,
  decision source, score margin, components, reasons, and policy,
- classifier overhead: `model_route_classify` calls, tokens, errors, latency, and provider,
- shadow evaluation: retained `model_route_shadow` baseline -> proposed tier/search transitions,
- web routing: baseline/final search modes, lock reason, semantic web need, and actual
  `web_search_used`,
- API usage: operation/model/provider calls, token fields, errors, latency, search calls, and
  empty-response retries,
- daily UTC provider/model breakdown for before/after deployment comparisons.

Operation/model/provider/time filters apply to per-call usage tables. Routing/search always operate
on answer rows; the operation filter deliberately does not hide answer-routing evidence. Model,
provider, and time filters still apply there. Discord exchange aggregates represent whole turns and
therefore use only the time window rather than pretending an operation/provider-specific exchange
total exists.

Token fields are never defaulted to zero when absent. Each aggregate reports known and missing row
counts. `discord-usage.jsonl` also exposes `usage_complete`, and the UI separates complete,
partial, and older/unknown exchange rows. This makes partial provider telemetry visible instead of
silently undercounting it.

No provider price table is embedded in the dashboard. Cost conversion can be added later as a
configurable layer if needed.

## Memory inspection

The memory pages expose structured items without changing visibility or lifecycle state.

The list supports owner/origin/kind/disclosure/confidence/time/source-content filters. Relationship
evidence and source message IDs are decoded only in the dashboard read model. Memory detail tries
to resolve each source message ID against the currently retained `turns` rows and links to the
correlated trace when available. A missing raw source is displayed as expired bounded retention,
not as missing provenance.

Structured memory has `active`, `superseded`, and `retracted` lifecycle states plus an optional
`superseded_by` link. Normal bot retrieval uses active rows only, while the dashboard intentionally
queries the full table so operators can inspect superseded/retracted history and follow replacement links.
These columns are required by the current schema and queried directly. Older database copies
must be upgraded offline before Dashboard startup; inspection never changes their schema.

When dashboard write mode is enabled, an active memory detail page can revise only the semantic fields
`content`, `kind`, `disclosure`, `confidence`, and `relationship_evidence`. The dashboard
queues a `memory.item.edit` command containing the item ID and expected revision; it never supplies
authoritative owner/origin scope. The bot reloads the stored item, reconstructs that scope, acquires the
memory lock, and updates the row in place. Each successful change stores the previous editable snapshot
in `memory_item_edit_history` and increments `memory_items.revision`; stale revisions are rejected.
This preserves item IDs, creation/source provenance, relationship-recency ordering, and reconciliation
references. Active items also expose a separate confirmed `memory.item.retract` action. Retraction
keeps the row and provenance but removes it from runtime/reconciliation candidates. All lifecycle
states expose a separate irreversible `memory.item.delete` action, and the list supports batch
retraction (active only) or permanent deletion (any state), up to 50 selected rows per request.
The UI requires typing `DELETE`, while the server requires an explicit confirmation marker, CSRF
token, and current revision before queueing. The bot acquires the persisted item's memory lock
and deletes the selected memory row and its edit history, annotation and reconciliation proposals
atomically.
Other memories that referenced the deleted row via `superseded_by` retain their state and
lose only that reference (with a revision bump); they are never reactivated. A memory that inherited
its annotation quote from the deleted row loses the quote unless another superseded duplicate still
carries it (see Memory annotations below). Source conversations,
extraction cursors, telemetry, and external backups are not erased by item deletion.
This action is not a user-wide forget or a privacy erasure of all source records.
Superseded and retracted items remain read-only for editing and retraction.
Manual add, restore/undo, and pinning remain separate follow-up features.

#### Memory annotations (memory v2)

Non-relationship memory details show the item's annotation (#451): time scope and stability,
event date or recurrence, usage mode and directive verification, audience, importance, slot,
keywords, the verified evidence quote, observation/confirmation/use timestamps, proactive state,
lint flags, annotator and the item revision it was written for. The panel is labelled `current`,
`stale` (the item was edited after annotation; runtime treats it as defaults until re-annotated)
or `missing` (no row yet; run `hina-backfill-annotations`). A stale annotation's judgments fall back
to defaults, except that a stale directive stays a directive until re-annotation. Relationship items
have no annotation.

When the annotation has a quote, **Evidence items** links the superseded duplicates whose annotation
carries the same quote. For a memory that was reinforced by a same-space duplicate (#471) this is
where the quote came from. Permanently deleting all of them, or purging their channel, also clears the
quote from this item and drops an automated `ambient` judgment to `contextual` (an admin judgment is
kept); see `docs/structured-memory.md`. The list is derived by quote equality and is read-only.

The panel also shows **Effective now**: the status the tiered read path computes at the dashboard
clock (`current`, `unverified`, `upcoming`, `just_passed`, `past`, `recent_event`, `past_event`,
with the date and whether an undated plan has expired), next to the last-used and proactive
follow-up markers it records after replies (#457).

Trace detail shows a **Memory selection** block for tiered or Decisions memory modes. It lists tier
counts, exclusions and session follow-up attempts. In historical `tiered_shadow` or `decision_shadow` traces the
answer used legacy memory and **Selection coverage** shows how many legacy notes the answer used, how many of
them the selection had (and how many only through the core profile or a carried-over topic), and
links to the missed items, with photo-turn and recent-own-turn markers (see
`docs/structured-memory.md`). Tier counts include `Tp` for the core profile. A `recall_memory` call is shown with its call and item
counts. The **Gemini Decisions** section shows each configured domain's mode, candidate and
question counts, selection, input tokens, timing and fallback. Selected IDs are available in the
stored trace. See [Gemini Decisions](gemini-decisions.md).

The memory list's **Annotation** filter is the review queue, derived from the tables rather than
stored separately: `missing` and `stale` (active items only, the backfill's work list),
`lint flagged`, `backfilled (review)` for checking backfill output before P2 reads annotations, and
`admin reviewed`.

With write mode enabled, an active item's annotation can be edited. The dashboard validates the
fields with the same helper the runtime uses and queues `memory.annotation.set` with the item ID,
expected revision and fields. The bot re-validates, takes the item's memory lock, rejects a changed
revision, and stores an `admin` annotation pinned to the current revision. Observation,
confirmation, use and proactive markers and the evidence quote are kept; lint flags are cleared and
directives are marked verified. `audience=server` is still narrowed to `owner` for items not
captured in a public guild channel. Automated extraction and backfill never overwrite an admin
annotation.

### Effective relationship profiles

`/relationships` uses the shared Guild/DM target-scope picker. The selected scope is evaluated with
the same structured-memory access policy as request assembly.

For a **Guild** target, the page shows both sides of the shared-space relationship context:

- **FULL/raw relationship memory**: the newest eight active relationship items whose access resolves
  to `full` in that shared target scope. Their content and evidence are the same bounded items used
  for `structured_relationship_memory`.
- **Cross-space IMPLICIT projection**: active `relationship + implicit` memories from other
  disclosure spaces whose evidence is eligible for implicit access. Positive-confidence observations
  are weighted continuously by their stored confidence instead of being dropped at a fixed threshold.
  At most the eight newest observations are combined with confidence-weighted noisy-OR and `0.85`
  exponential recency decay.

A relationship item cannot be both FULL and an implicit contributor for the same Guild target.
Same-space or `global` items resolve to FULL; eligible cross-space implicit items contribute only
their evidence vector to the projection.

For a **DM** target, owner memory is the private aggregate space. No DM channel ID is required:
the page evaluates each listed user's owner-DM memory independently, which also avoids pretending that
one shared DM channel could apply to every user row. Active relationship memories owned by each user
resolve to FULL and are shown as the relationship subset of `structured_owner_memory`.

Eligible owner relationship evidence is also aggregated into `owner_relationship_profile` with the
same continuous confidence weighting, per-axis newest-eight window, noisy-OR combination, and recency
decay used by the shared-space relationship projection. Unlike `cross_space_relationship`, this is not a privacy
projection: the same owner-DM response already has FULL access to the concrete relationship memories.

Each user row therefore exposes the stored active relationship count, the target-appropriate FULL/raw
view, the effective 1..4 profile axes, and the observations that actually contributed. For Guild
targets those inputs are cross-space IMPLICIT observations; for DM targets they are eligible owner
relationship observations.

The dashboard shows contributor source text for administrative inspection. In Guild runtime context,
cross-space raw text remains hidden and only aggregated axis values are sent. In DM, the contributor
texts are already present through `structured_owner_memory`, while `owner_relationship_profile`
provides the stable aggregate signal. Missing axes mean no stored positive evidence, never negative
evidence.

### Effective memory / recent-context state

`/state` evaluates the configuration that applies to one target guild/channel/user without constructing
the production `Store` or writing migrations.

The page resolves the same global -> server -> channel inheritance used by runtime code and shows:

- automatic-memory mode plus whether the effective mode permits reads and writes,
- recent-channel-context enablement (`on/off`) and capture scope (`all/direct`) as separate chains,
- the final runtime recent-context behavior (`all`, `direct`, or `off`),
- the exact user/server manual notes addressed by that scope,
- all stored memory/chat-log overrides and all non-`config:*` manual notes.

DM targets intentionally report recent-channel context as `off`, matching runtime behavior even when
the underlying global chat-log setting is `on`.

Stored override tables separate **Realm** and **Channel**, while manual notes separate **Kind**,
**Realm**, and **User** alongside their content. A DM realm identifies its owner (`DM · user <id>`);
it does not add a user-level override. Canonical keys remain available in a **Scope key** disclosure.
Unknown keys and notes classified as `other` show their raw keys directly. The shared dashboard
`scopepresenter` parses display components without changing stored keys, note eligibility, or runtime
inheritance. Summaries and extraction cursors use the same Realm/Channel/User components; Memory and
Reconciliation keep their existing Origin and Owner/origin groupings with structured realm/channel
labels. Trace stored turns, conversation results/context, and source turns in Memory/Reconciliation
details use Realm/Channel/User metadata. Relationship origins and admitted structured-memory origins
in Trace also use the shared presenter. Effective State targets and manual-note keys follow the same
format. Canonical keys remain available in disclosures instead of being repeated beside the labels.
Telemetry Scope values in Overview/Traces are scope-type categories (`guild`/`dm`), not canonical keys;
raw event/context JSON retains its original fields for debugging.
On narrow screens, manual-note rows place Realm/User side by side and content below, so long IDs and
note text remain readable without squeezing four columns together.

For DM lookup, the operator normally enters only the user ID. The dashboard discovers retained DM
channel IDs from conversation rows, shared-summary rows, structured-memory origins, reconciliation rows,
and channel-level override keys. A single known channel is selected automatically; multiple known channels
are offered as a selector because a shared test database may contain DM channels from more than one bot.
If no channel can be recovered, the UI exposes a manual channel-ID fallback so channel-level overrides
can still be inspected. Legacy URLs that pass `target_channel_id` for a DM remain accepted.

The `notes` table also stores internal configuration markers such as chat-log capture overrides.
Those rows are excluded from the manual-note list and represented through their relevant configuration
view instead, so internal state is not mistaken for prompt-visible user/server notes.

Manual notes shown for a target are configuration-eligible when memory reads are enabled. Current-channel
relevance hints do not remove these explicit notes; they remain separate from cross-channel conversation
history.

## Shared summary and extraction state

`/summaries` reports only the remaining shared/public summary path: its `through_id`, latest retained
shared call, and pending shared calls. Personal persistent memory is inspected through `/memory`.

`/memory/cursors` reports the standalone structured extraction cursor, latest retained turn, and pending
turn count. A scope without a persisted cursor has an effective baseline of 0. Legacy
personal-summary cursors were converted by the offline `hina-upgrade-legacy-db` command
(removed in #463); neither the runtime Store nor Dashboard migrates older schemas.

## Reconciliation review

`/reconciliation` is a read-only workbench over `memory_reconciliation_proposals`. The list joins
each proposal with its target/old and new memory items, supports relation/confidence/kind/origin/date
filters, and reports current-filter rollout metrics such as relation counts and relationship-memory
proposal counts.

The **retry suspect** filter is deliberately conservative: it is true only when the target and new
memory items have the same non-empty source-message ID set. Source order does not matter. This is a
review heuristic, not a conclusion that a retry or extractor bug occurred.

The reconciliation table reserves readable widths for identifiers, owner/origin, numeric metadata,
and timestamps. Target/new content uses bounded three-line previews with links to the full memory
items. Narrow viewports scroll within the table instead of compressing metadata into vertical letters.

Proposal detail compares old/new content and provenance side by side, resolves source message IDs
against bounded raw turns when still available, and follows retained source `turn_id` values into
`extract_memory_items_shadow` and `memory.shadow_extraction` usage rows. Telemetry rotation or raw
retention can make some of this context unavailable; the UI treats that as normal partial evidence.

The runtime may now automatically apply the conservative #76 lifecycle policy to eligible
high-confidence `duplicate` / `corrects` proposals. The workbench itself remains read-only: it does
not approve/reject proposals or mutate lifecycle state. Memory detail pages expose the resulting
`status` and `superseded_by` values for audit.

## Next phase

The reconciliation workbench remains the review surface for tuning the automatic threshold and deciding
whether currently deferred relationship/conflict cases ever need stronger lifecycle semantics. Dashboard domain write actions are added incrementally on top of the local audited queue. Remote access
and authenticated authorization remain out of scope until the secure deployment/authentication phase.

## Internal module boundaries

The dashboard remains part of the same repository as the Discord runtime, but the application boundary is
explicit:

- `dashboard/app.py` is the composition root: settings, read-only repository/telemetry construction,
  templates/static setup, router registration, and health checks.
- `dashboard/routes/` owns FastAPI request/response wiring by domain.
- `dashboard/services/` owns trace, memory, context-state, and reconciliation read models. Routes receive
  the specific domain service they need rather than a shared compatibility facade.
- `dashboard/analytics.py` remains a pure read-model builder instead of being wrapped in an unnecessary
  service class; its route composes observability-epoch selection directly.
- `dashboard/repository.py` remains the explicit SQLite read boundary. It still opens the database
  read-only and does not construct the production `Store`.

The intended dependency direction is runtime and dashboard code depending on shared contracts/data, not
the dashboard importing Discord transport details. Regression tests reject direct `dashboard -> discord`
imports, dashboard use of the runtime `Store`, and reverse `core -> dashboard/FastAPI` dependencies.

This layout is the extension point for #99-#101: authentication dependencies can be composed at router/app
boundaries, while future audited write services can remain separate from the existing read repository.


### 개요 지표의 관측 범위

Overview의 API calls, tokens, web searches는 현재 epoch의 exchange 로그 합계입니다.
각 지표는 관측 건수와 누락 건수를 함께 표시합니다. 전부 미관측이면 `—`, 일부
미관측이면 부분 합계, 실제 관측된 0이면 `0`입니다. usage만 남은 trace는 exchange
누락에 포함하며 usage 값으로 합계를 대체하지 않습니다. Stored turns는 epoch와 무관한
SQLite 보존 데이터 수입니다.

Memory failures는 `turn.completed`의 실패 횟수 합계와 실패가 있는 trace 수를 구분합니다.
카드는 `/traces?memory_failure=yes`로 연결되며 실제 `memory_failures > 0` 조건을 사용합니다.

날짜와 confidence 필터는 공통 검증을 거칩니다. Confidence는 유한한 `0..1` 범위이며,
시작 값은 끝 값 이하여야 합니다. 오류가 있으면 조회를 수행하지 않고 입력을 유지하며
필드 옆에 한국어 오류 이유를 표시합니다. 잘못된 날짜는 text 입력으로 보존합니다.

적용 필터 칩은 read model의 정규화된 조건을 표시합니다. 파생된 Guild realm이나 무시된
boolean 조건은 표시하지 않습니다. Scope 유형 제거는 해당 Guild·Channel·legacy realm을
함께 제거하며 개별 ID 제거는 나머지 조건을 유지합니다. 조건 제거는 첫 페이지로 돌아갑니다.
Analytics·Summaries·Cursors에도 같은 칩을 제공합니다.

목록에서 상세 화면으로 이동할 때 `return_to`에 필터와 페이지를 전달합니다. 복귀 경로는
해당 목록의 정확한 내부 경로만 허용합니다. 외부 URL, fragment, 제어 문자, 역슬래시,
다른 화면 경로는 기본 목록으로 돌아갑니다.

HTML 상세의 404와 잘못된 페이지·식별자의 422는 공통 오류 화면과 목록 복귀 링크를
제공합니다. HTTP 상태 코드는 유지합니다. `/healthz`, static, JSON을 요청한 클라이언트는
기존 JSON 오류 형식을 유지합니다. 페이지 번호는 1 이상의 정수여야 합니다.

필터에는 항상 보이는 label을 제공하며 기존 Scope picker의 중첩 label을 유지합니다.
현재 메뉴는 `aria-current="page"`로 표시합니다. 첫 Tab은 본문 바로가기이며 데이터 표의
가로 스크롤 영역도 키보드 포커스를 받을 수 있습니다. 입력 오류는 `aria-invalid`와
`aria-describedby`로 연결합니다.

표시 용어: 메뉴·필드명은 기존 영문을 유지하며 설명·빈 결과·입력 오류는 한국어로
제공합니다. `—`는 미관측·미보존·해당 없음, `Unknown`은 상태 판단 불가입니다. 작은 보조
텍스트는 최소 12px를 사용하고 입력·정보·위험 상태에 공통 색상을 적용합니다.

Trace 상세의 Summary·Stored turn·Context·Timeline 이동 링크는 해당 구간이 있을 때
표시합니다. 600px 이하에서는 Traces·Memory·Reconciliation을 카드로 보여주며 시간·상태·
상세 링크·본문 요약을 먼저 배치합니다. 메타데이터는 펼치기로 보존하고, 600px 초과 및
Analytics 등의 분석 표는 기존 가로 스크롤을 유지합니다.

날짜 입력은 표시 시간대로 변환하되 초·소수 초를 유지합니다. 시간대가 포함된 URL도
빈 날짜 입력으로 바뀌지 않으며 다시 적용할 때 같은 시각으로 조회합니다.

브라우저 검증은 합성 데이터로 재현합니다. Playwright를 별도로 설치한 뒤 다음을 실행합니다.

```bash
python tests/dashboard/check_browser_ui.py --browser /usr/bin/chromium
```

기본 Playwright Chromium을 설치했다면 `--browser`를 생략할 수 있습니다. 픽스처·스크린샷·
결과 JSON은 매번 `/tmp/hina-dashboard-browser-*`에 생성됩니다. 1440·768·390px에서 긴
한국어 본문·식별자, 빈 결과, 부분 데이터, 오류 입력, 목록 복귀와 키보드 동작을 점검합니다.
실제 기기·스크린리더 검증은 별도이며, 밀리초보다 정밀한 날짜는 값을 보존하는 텍스트
입력으로 표시합니다.

보존·재시도·관계 접근·epoch·최근 관측 안내도 한국어 설명을 사용합니다. 상태·필드·
원본 telemetry 식별자는 영문을 유지하며, Trace의 미관측 문맥 수치를 0으로 보정하지 않습니다.

밀리초까지의 날짜는 native 날짜 컨트롤을 유지하고 불필요한 소수 초의 0을 제거합니다.
이보다 정밀한 값만 텍스트 입력으로 표시하므로 컨트롤 변경으로 정밀도를 잃지 않습니다.

### Memory 일괄 상태 변경

쓰기 모드에서 `/memory`의 체크박스로 현재 페이지의 active 항목을 선택하거나 전체 선택·
선택 해제할 수 있습니다. 모바일 카드와 데스크톱 표는 같은 선택을 공유하며 필터·페이지
이동 시 선택을 초기화합니다. 일괄 작업은 최대 50개입니다.

기존 수동 lifecycle 작업과 동일하게 `active → retracted`만 허용합니다. `superseded`는
reconciliation에서 결정하며 복구·재활성화 작업은 제공하지 않습니다. 실행 전에 runtime
memory에서 제외됨을 확인합니다. 내용·출처와 기존 개별 편집·retract 기능은 유지합니다.

`POST /memory/bulk-status`는 기존 CSRF·쓰기 권한 검증을 거치며 form의 `status`, `confirm`,
`items` JSON 배열(`item_id`, `expected_revision`)을 검증합니다. 각 항목은 독립된 기존
`memory.item.retract` 명령으로 처리합니다. runtime에서 scope lock과 revision을 다시
검사하므로 일부 실패가 다른 항목의 적용을 막지 않습니다. 동일 제출의 재전송은 기존
명령을 재사용합니다. 화면은 항목별 성공·실패·처리 중 상태를 표시하며 완료 후 현재 필터와
페이지를 유지해 목록을 갱신하고 선택을 초기화합니다. 20초 내 처리되지 않으면 선택을
잠근 상태에서 결과 다시 조회 버튼을 제공합니다. 봇이 실행 중이어야 명령이 처리됩니다.

API 및 runtime 회귀 테스트는 기본 pytest에 포함됩니다. 브라우저 회귀 테스트 실행:

```bash
python -m pip install -e '.[dev,dashboard-test]'
python -m playwright install chromium
pytest -q tests/dashboard/test_memory_bulk.py
```

CI의 `dashboard-browser` job은 Chromium으로 선택·모바일 동기화·확인 취소·부분 실패·
완료 갱신·페이지 경계를 검사합니다.

### Delegated code execution latency

Analytics → Runtime performance의 Code execution performance 표는 `code_execution.delegated` usage를
기존 turn_id로 결합합니다. 호출별/턴별 누적 worker 시간과 Discord reply delivered(사전 처리 포함),
generation, total turn의 평균/p50/p95 및 관측 범위를 표시합니다. Native 결과 관측 턴과 실행 미관측 턴을
별도 비교군으로 표시하고, 실패/timeout 호출도 worker 집계에 포함합니다. 모델/provider 필터는 답변 턴
기준으로 적용합니다. 연결되지 않은 호출 및 누락된 이벤트는 별도로 표시하며, 관측되지 않은 실행을
실행하지 않았다고 단정하지 않습니다. 그룹 간 차이는 작업 난이도 차이가 포함된 관측값이며 인과적인
위임 오버헤드 측정이 아닙니다. Worker API 시간은 generation residual에서 제외합니다. 추가 API 호출은 없습니다.

Piston은 별도 LLM API 호출이 아니므로 위 Gemini worker 통계와 구분합니다.
개별 Trace Timeline의 `code_execution.piston` 이벤트에서 실행 결과 유형, exit code,
HTTP 포함 경과 시간(ms)을 확인할 수 있습니다. Runtime config의 Search & Tools에서
`CODE_EXECUTION_MODE`와 `CODE_EXECUTION_MAX_CALLS`(기본 2, 범위 1–16)를 변경할 수 있으며,
주소는 봇 시작 시 `PISTON_API_URL`로만 설정합니다. 실행 시도 상한은 Piston과 Gemini 위임 계산에
공통 적용되며 native 코드 실행과는 별개입니다.
