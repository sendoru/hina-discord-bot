"""Conversation SQL with separate prompt limits and cursor-protected retention."""

import json
import logging
import sqlite3

from .conversation_session import DEFAULT_HISTORY_TURNS
from .interaction_context import CURRENT_INTERACTION_CONTEXT
from .memory_context import CURRENT_CONTEXT_PROVENANCE, CURRENT_MEMORY_CONTEXT
from .observability import current_turn_id
from .routing import Scope

log = logging.getLogger("hina")


class ConversationRepository:
    """Standalone methods retain commits; write_* helpers borrow a caller transaction."""

    def __init__(
        self, db: sqlite3.Connection, history_turns: int = DEFAULT_HISTORY_TURNS,
        raw_retention_turns: int = 1000,
    ):
        if not 1 <= history_turns <= raw_retention_turns <= 100000:
            raise ValueError("Expected 1 <= history_turns <= raw_retention_turns <= 100000")
        self.db = db
        self.history_turns = history_turns
        self.raw_retention_turns = raw_retention_turns

    def _prune(self, table, scope, *, cursor_table=None):
        """Borrow the insert transaction; fixed internal table names only.

        Each table has its own ID space. Missing cursors protect all successful inputs.
        No cursor initialization/advancement, memory deletion or archive is performed here.
        """
        processed = (
            f"AND id <= COALESCE((SELECT through_id FROM {cursor_table} WHERE scope=?),0)"
            if cursor_table else ""
        )
        params = (scope.conversation,)
        if cursor_table:
            params += (scope.conversation,)
        self.db.execute(
            f"DELETE FROM {table} WHERE id IN (SELECT id FROM {table} "
            f"WHERE scope=? {processed} AND id < COALESCE("
            f"(SELECT id FROM {table} WHERE scope=? ORDER BY id DESC LIMIT 1 OFFSET ?),0) "
            "ORDER BY id LIMIT 1000)",
            params + (scope.conversation, self.raw_retention_turns - 1),
        )
        if cursor_table:
            count = self.db.execute(
                f"SELECT COUNT(*) FROM {table} WHERE scope=?", (scope.conversation,),
            ).fetchone()[0]
            # Report the first overflow and every target-sized increase, without identifiers.
            if count > self.raw_retention_turns and (count - 1) % self.raw_retention_turns == 0:
                log.warning(
                    "Protected conversation backlog exceeds retention target: table=%s "
                    "retained=%d target=%d; inspect with hina-retention-report",
                    table, count, self.raw_retention_turns,
                )

    def user_name(self, scope: Scope) -> str:
        """Return the latest observed human-readable name for this scoped user."""
        for sql in (
            "SELECT name FROM turns WHERE scope=? AND name<>'' ORDER BY id DESC LIMIT 1",
            "SELECT name FROM shared_calls WHERE scope=? AND name<>'' ORDER BY id DESC LIMIT 1",
            "SELECT name FROM shared_summaries WHERE scope=? AND name<>'' LIMIT 1",
            "SELECT name FROM conversation_identity_names WHERE scope=? LIMIT 1",
        ):
            row = self.db.execute(sql, (scope.conversation,)).fetchone()
            if row is not None and str(row[0] or "").strip():
                return str(row[0])[:100]
        return ""

    def latest_conversation_reset_cutoff(self) -> int:
        """Bound automatic Discord history backfill after an offline reset."""
        if self.db.execute(
            """SELECT 1 FROM sqlite_master WHERE type='table'
               AND name='conversation_reset_epochs'"""
        ).fetchone() is None:
            return 0
        row = self.db.execute(
            "SELECT cutoff_message_id FROM conversation_reset_epochs "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return int(row[0]) if row is not None else 0

    def latest_turn_at(self, user_id: int | str) -> str | None:
        """When this user last completed a turn with Hina in any space (session gaps)."""
        row = self.db.execute(
            "SELECT MAX(created_at) FROM turns WHERE user_id=?", (str(user_id),)
        ).fetchone()
        return str(row[0]) if row is not None and row[0] else None

    def history(self, scope: Scope):
        return list(reversed(self.db.execute(
            "SELECT * FROM turns WHERE scope=? ORDER BY id DESC LIMIT ?",
            (scope.conversation, self.history_turns)).fetchall()))

    def personal_history(self, scope: Scope, allowed_scopes):
        """Newest completed owner turns across the current and authorized source scopes.

        Guild answers require the capture-public projection as well as live authorization.
        The owner's DM can read their own retained exchanges regardless of capture visibility.
        """
        allowed = list(dict.fromkeys(
            source.conversation for source in allowed_scopes
            if source.guild_id is not None and source.user_id == scope.user_id
            and (scope.guild_id is None or source.guild_id == scope.guild_id)
            and source.conversation != scope.conversation
        ))
        capture_public = """
                    AND EXISTS (SELECT 1 FROM shared_calls c
                        WHERE c.scope=t.scope AND c.message_id=t.message_id
                        AND c.user_id=t.user_id AND c.realm=t.realm)""" if scope.guild_id is not None else ""
        rows = self.db.execute(
            """SELECT t.* FROM turns t WHERE t.user_id=? AND (
                t.scope=? OR (
                    t.scope IN (SELECT value FROM json_each(?))
                    """ + capture_public + """
                )
            ) ORDER BY julianday(t.created_at) DESC,t.id DESC LIMIT ?""",
            (str(scope.user_id), scope.conversation, json.dumps(allowed), self.history_turns),
        ).fetchall()
        return list(reversed(rows))

    def personal_public_candidates(
        self, user_id: int, guild_id: int | None, *, since: str | None,
        exclude_channel_id: int | None = None,
    ) -> list[Scope]:
        """Find sources with retained completed, capture-public owner turns, not summaries."""
        return self._personal_guild_candidates(
            user_id, guild_id, since=since, exclude_channel_id=exclude_channel_id, public_only=True,
        )

    def dm_owner_guild_candidates(self, user_id: int, *, since: str | None) -> list[Scope]:
        """Find retained guild exchanges by owner, without a capture-public requirement."""
        return self._personal_guild_candidates(
            user_id, None, since=since, exclude_channel_id=None, public_only=False,
        )

    def _personal_guild_candidates(
        self, user_id: int, guild_id: int | None, *, since: str | None,
        exclude_channel_id: int | None, public_only: bool,
    ) -> list[Scope]:
        conditions = ["t.user_id=?", "t.realm LIKE 'guild:%'"]
        params: list[object] = [str(user_id)]
        if since is not None:
            conditions.append("julianday(t.created_at)>=julianday(?)")
            params.append(since)
        if guild_id is not None:
            conditions.append("t.realm=?")
            params.append(f"guild:{guild_id}")
            if exclude_channel_id is not None:
                conditions.append("t.scope<>?")
                params.append(f"guild:{guild_id}:channel:{exclude_channel_id}:user:{user_id}")
        if public_only:
            conditions.append(
                "EXISTS (SELECT 1 FROM shared_calls c WHERE c.scope=t.scope "
                "AND c.message_id=t.message_id AND c.user_id=t.user_id AND c.realm=t.realm)"
            )
        rows = self.db.execute(
            "SELECT scope FROM (SELECT t.scope,julianday(t.created_at) AS completed_at,t.id, "
            "ROW_NUMBER() OVER (PARTITION BY t.scope ORDER BY julianday(t.created_at) DESC,t.id DESC) AS rank "
            "FROM turns t WHERE " + " AND ".join(conditions) + ") "
            "WHERE rank=1 ORDER BY completed_at DESC,id DESC",
            params,
        ).fetchall()
        return [
            Scope(int(row["scope"].split(":")[1]), int(row["scope"].split(":")[3]), user_id)
            for row in rows
        ]

    @staticmethod
    def _retained_owner_scopes(scope, sources):
        if scope.guild_id is not None:
            raise ValueError("Owner history requires a DM destination")
        return {
            source.conversation: source for source in sources
            if source.user_id == scope.user_id
            and (source.guild_id is not None or source.conversation == scope.conversation)
        }

    # Apply the same retained-record selection to lookup, count and source revalidation.
    _RETAINED_FILTER = """message_id=CAST(CAST(message_id AS INTEGER) AS TEXT)
        AND COALESCE(json_extract(CASE WHEN json_valid(context_provenance)
            THEN context_provenance ELSE '{}' END, '$.source_trigger_kind'), '')
            NOT IN ('withdrawn','bot')"""
    _OWNER_RANGE = """user_id=? AND scope IN (SELECT value FROM json_each(?))
        AND CAST(message_id AS INTEGER)>? AND CAST(message_id AS INTEGER)<?"""

    def dm_owner_history_page(self, scope, sources, *, lower, upper, oldest, query, limit):
        """Project only retained exchange text and source labels; no internal prompt or archive."""
        allowed = self._retained_owner_scopes(scope, sources)
        if not allowed or lower >= upper:
            return []
        conditions = ""
        params = [str(scope.user_id), json.dumps(list(allowed)), lower, upper]
        if query:
            self.db.create_function("hina_history_casefold", 1, str.casefold, deterministic=True)
            conditions = """AND (instr(hina_history_casefold(content), ?) > 0
                                 OR instr(hina_history_casefold(reply), ?) > 0)"""
            params.extend((query, query))
        direction = "ASC" if oldest else "DESC"
        rows = self.db.execute(
            f"""SELECT scope, message_id, name, content, reply, created_at FROM turns
                WHERE {self._OWNER_RANGE} AND {self._RETAINED_FILTER} {conditions}
                ORDER BY CAST(message_id AS INTEGER) {direction} LIMIT ?""",
            (*params, limit),
        ).fetchall()
        return [(allowed[row["scope"]], row) for row in rows]

    def dm_owner_history_counts(
        self, scope, sources, *, lower, upper, query, group_by, offset_seconds,
    ):
        """Aggregate stored halves using the user-message date for both halves of a turn."""
        allowed = self._retained_owner_scopes(scope, sources)
        if not allowed or lower >= upper:
            return []
        self.db.create_function(
            "hina_history_count", 2, lambda value, needle: value.casefold().count(needle),
            deterministic=True,
        )
        day = ("strftime('%Y-%m-%d', ((CAST(message_id AS INTEGER) >> 22) + "
               "1420070400000) / 1000.0 + ?, 'unixepoch')") if 'day' in group_by else "''"
        scope_expr = "scope" if "channel" in group_by or "guild" in group_by else "''"
        params = [offset_seconds] if 'day' in group_by else []
        counts = ("hina_history_count(content, ?) AS user_hits, "
                  "hina_history_count(reply, ?) AS reply_hits") if query else "1 AS user_hits, 1 AS reply_hits"
        if query:
            params.extend((query, query))
        rows = self.db.execute(
            f"""WITH eligible AS (
                SELECT {scope_expr} AS origin, {day} AS day, {counts}
                FROM turns WHERE {self._OWNER_RANGE} AND {self._RETAINED_FILTER}
            )
            SELECT origin, day, COUNT(*) AS exchange_count,
                   SUM(user_hits>0) AS user_message_count, SUM(reply_hits>0) AS assistant_message_count,
                   SUM(user_hits+reply_hits) AS occurrence_count
            FROM eligible WHERE user_hits>0 OR reply_hits>0
            GROUP BY origin, day""",
            (*params, str(scope.user_id), json.dumps(list(allowed)), lower, upper),
        ).fetchall()
        return [(allowed.get(row["origin"]), row) for row in rows]

    def guild_retained_search_scopes(self, scope, channel_ids):
        if scope.guild_id is None:
            return []
        rows = self.db.execute(
            """SELECT DISTINCT t.scope, t.user_id, c.value AS cid
               FROM turns t JOIN json_each(?) c
                 ON t.scope=t.realm || ':channel:' || c.value || ':user:' || t.user_id
               WHERE t.realm=?""",
            (json.dumps(list(map(str, channel_ids))), scope.realm),
        ).fetchall()
        return [
            Scope(scope.guild_id, int(row["cid"]), int(row["user_id"]))
            for row in rows if row["user_id"].isascii() and row["user_id"].isdecimal()
            and 0 < int(row["user_id"]) < 2**63
            and str(int(row["user_id"])) == row["user_id"]
        ]

    def guild_retained_search_candidates(
        self, scope, *, sources, lower, upper, oldest, query, authors, bot_id, limit,
    ):
        """Search retained text to find IDs, never project stored text into a guild reply."""
        allowed = {source.conversation: str(source.channel_id) for source in sources
                   if source.guild_id == scope.guild_id}
        if scope.guild_id is None or not allowed or lower >= upper:
            return []
        self.db.create_function("hina_history_casefold", 1, str.casefold, deterministic=True)
        direction = "ASC" if oldest else "DESC"
        # Match on the stored input/reply, then expose only candidate IDs. A reply
        # may be split into multiple delivered messages; each must be fetched and
        # independently matched. No archive, arbitrary channel, or synthetic ID.
        rows = self.db.execute(
            f"""WITH retained AS (
                SELECT t.message_id, t.content, t.reply, t.user_id, t.context_provenance, c.value AS cid
                FROM turns t JOIN json_each(?) c ON t.scope=c.key
                WHERE t.realm=?
                    AND {self._RETAINED_FILTER}
                AND CAST(t.message_id AS INTEGER)<?
            ), candidates AS (
                SELECT cid, message_id AS mid, user_id AS author, message_id AS origin,
                       user_id AS owner
                FROM retained WHERE instr(hina_history_casefold(content), ?) > 0
                UNION ALL
                SELECT cid, CAST(j.value AS TEXT), ?, message_id, user_id
                FROM retained, json_each(CASE WHEN json_valid(context_provenance)
                     THEN context_provenance ELSE '{{}}' END, '$.assistant_message_ids') j
                WHERE instr(hina_history_casefold(reply), ?) > 0 AND j.type IN ('text','integer')
                  AND CAST(j.value AS INTEGER)>CAST(message_id AS INTEGER)
            )
            SELECT DISTINCT cid, mid, author, origin, owner FROM candidates
            WHERE mid=CAST(CAST(mid AS INTEGER) AS TEXT)
                AND CAST(mid AS INTEGER)>? AND CAST(mid AS INTEGER)<?
                AND (? OR author IN (SELECT value FROM json_each(?)))
            ORDER BY CAST(mid AS INTEGER) {direction}, CAST(origin AS INTEGER) {direction}
            LIMIT ?""",
            (json.dumps(allowed), scope.realm, upper, query, str(bot_id),
             query, lower, upper, authors is None, json.dumps(list(map(str, authors or ()))), limit),
        ).fetchall()
        return rows

    def chat_history_records(self, scope: Scope, message_ids):
        """Read bounded source records; callers must verify live access before disclosure.

        This is deliberately separate from automatic history and does not restore archived turns.
        Only successful exchanges are eligible. Debug prompts and internal metadata never leave
        this repository; delivery IDs and the history-derived flag are explicitly projected.
        """
        ids = list(dict.fromkeys(str(value) for value in message_ids))
        if len(ids) > 100 or any(
            not value.isascii() or not value.isdecimal() or not 0 < int(value) < 2**63
            for value in ids
        ):
            raise ValueError("Expected at most 100 Discord message IDs")
        if not ids:
            return []
        placeholders = ','.join('?' for _ in ids)
        # Scope strings are generated by Scope, never by the model. Guild lookups may include
        # different authors in this exact channel; DMs remain restricted to their owner.
        condition = "realm=? AND scope=(? || user_id)"
        params = (scope.realm, scope.channel + ':user:', *ids)
        fields = "user_id,name,message_id,content,reply,created_at,context_provenance"
        sources = [("sqlite", "turns", "")]
        if self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='conversation_debug_archive'"
        ).fetchone():
            sources.append(("archive", "conversation_debug_archive", " AND record_type='turn'"))
        result = []
        for source, table, extra in sources:
            rows = self.db.execute(
                f"SELECT {fields} FROM {table} WHERE {condition} "
                f"AND message_id IN ({placeholders}){extra} LIMIT 100", params,
            ).fetchall()
            for row in rows:
                if scope.guild_id is None and row['user_id'] != str(scope.user_id):
                    continue
                try:
                    provenance = json.loads(row['context_provenance'] or '{}')
                except (ValueError, TypeError):
                    provenance = {}
                if not isinstance(provenance, dict):
                    provenance = {}
                delivery = provenance.get('assistant_message_ids', [])
                result.append({
                    key: row[key] for key in (
                        'user_id', 'name', 'message_id', 'content', 'reply', 'created_at',
                    )
                } | {
                    'source': source,
                    'history_derived': bool(provenance.get('history_lookup')),
                    'assistant_message_ids': [
                        str(value) for value in delivery[:4]
                        if isinstance(value, str) and value.isascii() and value.isdecimal()
                    ] if isinstance(delivery, list) else [],
                })
        return result

    def seen(self, message_id: int):
        return self.db.execute("SELECT 1 FROM turns WHERE message_id=?",
                               (str(message_id),)).fetchone() is not None

    def _assistant_deliveries(self, scope: Scope, ids):
        placeholders = ",".join("?" for _ in ids)
        return self.db.execute(
            "SELECT j.value AS reply_id,t.message_id,t.user_id,t.context_provenance FROM turns t, "
            "json_each(CASE WHEN json_valid(t.context_provenance) "
            "THEN t.context_provenance ELSE '{}' END,'$.assistant_message_ids') j "
            "WHERE t.realm=? AND t.scope=(? || t.user_id) "
            f"AND CAST(j.value AS TEXT) IN ({placeholders}) "
            "AND j.type IN ('text','integer') "
            "AND (t.user_id=? OR ?)", (
                scope.realm, scope.channel + ":user:", *ids,
                str(scope.user_id), scope.guild_id is not None,
            ),
        )

    def assistant_delivery_origin(
        self, scope: Scope, delivery_id: int,
    ) -> tuple[int, int, set[str]] | None:
        """Return the trigger ID, author and sibling delivery IDs of a retained turn."""
        matches = {}
        for row in self._assistant_deliveries(scope, [str(delivery_id)]):
            provenance = json.loads(row["context_provenance"])
            deliveries = provenance.get("assistant_message_ids")
            if not isinstance(deliveries, list):
                continue
            if provenance.get("source_trigger_kind") == "withdrawn":
                return None
            try:
                trigger_id = int(row["message_id"])
                author_id = int(row["user_id"])
            except (ValueError, TypeError):
                return None
            siblings = {str(value) for value in deliveries if type(value) in (int, str)}
            matches[trigger_id] = (trigger_id, author_id, siblings)
            if len(matches) > 1:
                return None
        return next(iter(matches.values()), None)

    def assistant_delivery_links(self, scope: Scope, message_ids):
        """Resolve retained deliveries to their originating turn in this channel."""
        ids = list(dict.fromkeys(str(value) for value in message_ids))
        if not ids:
            return {}
        result = {}
        ambiguous = set()
        for row in self._assistant_deliveries(scope, ids):
            delivery = str(row["reply_id"])
            origin = str(row["message_id"] or "")
            author = str(row["user_id"] or "")
            provenance = json.loads(row["context_provenance"])
            if (
                provenance.get("source_trigger_kind") == "withdrawn"
                or not isinstance(provenance.get("assistant_message_ids"), list)
                or not (origin.isdecimal() and delivery.isdecimal() and author.isdecimal())
                or not 0 < int(origin) < int(delivery)
                or not int(author)
            ):
                ambiguous.add(delivery)
                continue
            link = (origin, author, bool(provenance.get("source_implicit_channel_reply")))
            if result.setdefault(delivery, link) != link:
                ambiguous.add(delivery)
        return {delivery: link for delivery, link in result.items() if delivery not in ambiguous}

    def chat_history_reply_metadata(self, scope: Scope, message_ids):
        """Recover content-free provenance for delivered history-derived assistant messages."""
        ids = list(dict.fromkeys(str(value) for value in message_ids))
        if len(ids) > 100:
            raise ValueError('Expected at most 100 message IDs')
        if not ids:
            return {}
        rows = self._assistant_deliveries(scope, ids)
        result = {}
        for row in rows:
            provenance = json.loads(row['context_provenance'])
            history = provenance.get('history_lookup')
            if isinstance(history, dict) and history:
                result[str(row['reply_id'])] = history
        return result

    def add(
        self, scope, message_id, content, reply, *, name="", memory_context=None,
        context_provenance=None,
    ):
        values = self.turn_values(
            scope, message_id, content, reply, name=name, memory_context=memory_context,
            context_provenance=context_provenance,
        )
        with self.db:
            self.write_turn(scope, values)

    def turn_values(
        self,
        scope: Scope,
        message_id: int,
        content: str,
        reply: str,
        *,
        name: str = "",
        memory_context=None,
        context_provenance=None,
    ):
        # Legacy code chained this bit through the personal summary to prevent a mixed
        # summary from becoming public. Structured extraction tracks provenance per turn,
        # so the retained column can now represent capture visibility directly.
        exportable = scope.public_at_capture
        if memory_context is None:
            memory_context = CURRENT_MEMORY_CONTEXT.get()
            CURRENT_MEMORY_CONTEXT.set(())
        encoded_context = (
            json.dumps(list(memory_context), ensure_ascii=False, separators=(",", ":"))
            if memory_context
            else ""
        )
        if context_provenance is None:
            context_provenance = CURRENT_CONTEXT_PROVENANCE.get()
            CURRENT_CONTEXT_PROVENANCE.set(None)
        # P4's contribution consent depends on whether the user directly addressed
        # Hina. Persist the routing decision; do not infer it from message text later.
        interaction = CURRENT_INTERACTION_CONTEXT.get() or {}
        trigger = interaction.get("trigger_kind") if isinstance(interaction, dict) else None
        if trigger in ("explicit", "implicit"):
            context_provenance = {
                **(context_provenance if isinstance(context_provenance, dict) else {}),
                "source_trigger_kind": (
                    "bot" if (interaction.get("speaker") or {}).get("is_bot") else trigger
                ),
            }
        if trigger == "implicit" and interaction.get("implicit_channel_reply"):
            context_provenance["source_implicit_channel_reply"] = True
        encoded_provenance = (
            json.dumps(context_provenance, ensure_ascii=False, separators=(",", ":"))
            if context_provenance
            else ""
        )
        return (
            scope.conversation, scope.realm, str(scope.user_id), str(name or "")[:100],
            str(message_id), content, reply, int(exportable), current_turn_id(),
            encoded_context, encoded_provenance,
        )

    def write_turn(self, scope, values):
        """Insert and prune on the caller's transaction, using already encoded values."""
        self.db.execute(
            "INSERT INTO turns(scope,realm,user_id,name,message_id,content,reply,exportable,"
            "turn_id,memory_context,context_provenance) VALUES (?,?,?,?,?,?,?,?,?,?,?)", values,
        )
        self._prune("turns", scope, cursor_table="memory_extraction_cursors")

    def add_failed_turn(
        self,
        scope: Scope,
        message_id: int,
        content: str,
        *,
        name: str = "",
        reply: str = "",
        status: str,
        stage: str,
        reply_delivered: bool,
        error_type: str = "",
        error_fingerprint: str = "",
    ):
        """Persist a failed exchange for observability without feeding memory pipelines."""
        with self.db:
            self.db.execute(
                """INSERT INTO failed_turns(
                       scope,realm,user_id,name,message_id,content,reply,turn_id,
                       status,stage,reply_delivered,error_type,error_fingerprint
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    scope.conversation,
                    scope.realm,
                    str(scope.user_id),
                    str(name or "")[:100],
                    str(message_id),
                    content,
                    reply,
                    current_turn_id(),
                    str(status),
                    str(stage),
                    int(bool(reply_delivered)),
                    str(error_type or ""),
                    str(error_fingerprint or ""),
                ),
            )
            self._prune("failed_turns", scope)

    def write_shared_call(self, scope, message_id, name, content):
        if scope.guild_id is None or not scope.public_at_capture:
            return
        self.db.execute("INSERT OR IGNORE INTO shared_calls "
                        "(scope,realm,user_id,message_id,name,content) VALUES (?,?,?,?,?,?)",
                        (scope.conversation, scope.realm, str(scope.user_id), str(message_id),
                         name[:100], content))
        self._prune("shared_calls", scope, cursor_table="shared_summaries")

    def shared_summary(self, scope):
        row = self.db.execute("SELECT text,through_id FROM shared_summaries WHERE scope=?",
                              (scope.conversation,)).fetchone()
        return (row[0], row[1]) if row else ("", 0)

    def shared_summary_row(self, scope):
        row = self.db.execute("SELECT * FROM shared_summaries WHERE scope=?",
                              (scope.conversation,)).fetchone()
        return dict(row) if row is not None else None

    def shared_calls_after(self, scope, through, *, limit=None):
        sql = "SELECT * FROM shared_calls WHERE scope=? AND id>? ORDER BY id"
        params = (scope.conversation, through)
        if limit is not None:
            sql += " LIMIT ?"
            params += (limit,)
        return self.db.execute(sql, params).fetchall()

    def pending_shared(self, scope):
        return self.shared_calls_after(scope, self.shared_summary(scope)[1])

    def write_shared_summary(self, scope, name, text, through):
        """Write on the caller's transaction; never commit an enclosing guard."""
        self.db.execute("INSERT OR REPLACE INTO shared_summaries VALUES (?,?,?,?,?,?)",
                        (scope.conversation, scope.realm, str(scope.user_id), name,
                         text[:1500], through))

    def public_candidates(self, user_id: int, guild_id: int | None = None):
        # Server queries include all speakers in this guild. DM queries include only its owner.
        condition, value = (("realm=?", f"guild:{guild_id}") if guild_id is not None
                            else ("user_id=?", str(user_id)))
        rows = self.db.execute(
            "SELECT scope, user_id, MAX(id) AS recent FROM shared_calls WHERE " + condition +
            " GROUP BY scope,user_id ORDER BY recent DESC LIMIT 30", (value,)).fetchall()
        return [Scope(int(r["scope"].split(":")[1]), int(r["scope"].split(":")[3]),
                      int(r["user_id"])) for r in rows]

    def public_context(self, allowed_scopes):
        context = []
        for source in allowed_scopes[:4]:
            rows = self.db.execute("SELECT * FROM shared_calls WHERE scope=? ORDER BY id DESC LIMIT 2",
                                   (source.conversation,)).fetchall()
            context.append({"source": source.conversation, "user_id": str(source.user_id),
                            "name": rows[0]["name"] if rows else "",
                            "summary": self.shared_summary(source)[0],
                            "recent_user_messages": [r["content"] for r in reversed(rows)]})
        return context

