import hashlib
import json
import logging
import sqlite3
from contextlib import contextmanager, nullcontext
from pathlib import Path

from .admin_commands import (
    AdminCommand,
    claim_next_admin_command,
    finish_admin_command,
    mark_interrupted_admin_commands,
)
from .conversation_repository import ConversationRepository
from .conversation_session import DEFAULT_HISTORY_TURNS
from .db_connections import open_existing
from .db_schema import initialize_connection, require_current
from .memory_annotations import MemoryAnnotation
from .memory_items import (
    MemoryDisclosure,
    MemoryItem,
    MemoryKind,
    RelationshipEvidence,
)
from .memory_repository import MemoryRepository
from .pending_audio import (
    DiskPendingAudioStore,
    NullPendingAudioStore,
    PendingAudioStore,
    pending_audio_root,
)
from .pending_visuals import (
    DiskPendingVisualStore,
    NullPendingVisualStore,
    PendingVisualStore,
    pending_visual_root,
)
from .routing import Scope
from .scope_overrides import memory_mode_capabilities, resolve_scope_chain
from .server_memory_repository import ServerMemoryRepository
from .settings_repository import SettingsRepository

log = logging.getLogger("hina")


class SharedSummaryConflict(RuntimeError):
    """A summary response no longer describes the state read before its request."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__("Shared summary input changed during LLM request")


class Store:
    """Compatibility facade and transaction coordinator for the runtime SQLite connection.

    Calls remain synchronous on the event-loop thread. Conversation and memory SQL
    live in repositories; batch commits and cross-table purges remain coordinated here.
    """

    def __init__(
        self,
        db: sqlite3.Connection,
        history_turns: int = DEFAULT_HISTORY_TURNS,
        pending_visuals: PendingVisualStore | None = None,
        *,
        pending_audio: PendingAudioStore | None = None,
        raw_retention_turns: int = 1000,
    ):
        """Take ownership of an already prepared connection; performs no SQL."""
        if not isinstance(db, sqlite3.Connection):
            raise TypeError("Use open_existing() or create() with a path")
        self.db = db
        # User photos wait here for memory extraction; every deletion path below must
        # also clear them (#472). The default stores nothing.
        self.pending_visuals = (
            pending_visuals if pending_visuals is not None else NullPendingVisualStore()
        )
        self.pending_audio = pending_audio if pending_audio is not None else NullPendingAudioStore()
        self.settings = SettingsRepository(db)
        self._conversations = ConversationRepository(db, history_turns, raw_retention_turns)
        self._atomic_memory_batch_open = False
        self._server_extractions = set()
        self._pending_server_sources = {}
        self._server_memories = ServerMemoryRepository(
            db, subject_readable=lambda uid: memory_mode_capabilities(self.user_memory_mode(uid))[0],
            author_writable=lambda scope: memory_mode_capabilities(self.memory_mode(scope))[1],
        )
        self._memories = MemoryRepository(
            db, user_name=lambda scope: self.user_name(scope),
            write_context=lambda: self._memory_write(),
        )

    @classmethod
    def open_existing(cls, path: str, history_turns: int = DEFAULT_HISTORY_TURNS, *, raw_retention_turns: int = 1000):
        db = open_existing(path)
        try:
            require_current(db, ('store', 'settings'))
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA secure_delete=ON')
            return cls(
                db, history_turns, DiskPendingVisualStore(pending_visual_root(path)),
                pending_audio=DiskPendingAudioStore(pending_audio_root(path)),
                raw_retention_turns=raw_retention_turns,
            )
        except BaseException:
            db.close()
            raise

    @classmethod
    def create(cls, path: str, history_turns: int = DEFAULT_HISTORY_TURNS, *, raw_retention_turns: int = 1000):
        """Explicit bootstrap for a new file or isolated test DB.

        Existing files must be prepared with the backed-up preparation CLI first.
        """
        path = str(path)
        if path != ':memory:':
            path = str(Path(path).expanduser())
        if path != ':memory:' and Path(path).exists():
            return cls.open_existing(path, history_turns, raw_retention_turns=raw_retention_turns)
        if path != ':memory:':
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            # Refuse to overwrite a file created by another process.
            with Path(path).open('xb'):
                pass
        db = sqlite3.connect(path)
        db.row_factory = sqlite3.Row
        try:
            initialize_connection(db, ('store', 'settings'))
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA secure_delete=ON')
            pending = (
                DiskPendingVisualStore(pending_visual_root(path)) if path != ':memory:' else None
            )
            pending_audio = (
                DiskPendingAudioStore(pending_audio_root(path)) if path != ':memory:' else None
            )
            return cls(db, history_turns, pending, pending_audio=pending_audio,
                       raw_retention_turns=raw_retention_turns)
        except BaseException:
            db.close()
            raise

    @property
    def history_turns(self) -> int:
        return self._conversations.history_turns

    @history_turns.setter
    def history_turns(self, value: int):
        if not 1 <= value <= self._conversations.raw_retention_turns:
            raise ValueError("history_turns must fit within raw_retention_turns")
        self._conversations.history_turns = value

    def close(self):
        try:
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            # A checkpoint failure must not prevent the connection from closing during shutdown.
            pass
        finally:
            self.db.close()

    def note(self, key: str) -> str:
        return self.settings.note(key)

    def mark_interrupted_admin_commands(self) -> int:
        """Fail interrupted commands on the Store connection; never retry them."""
        return mark_interrupted_admin_commands(self.db)

    def claim_next_admin_command(self) -> AdminCommand | None:
        """Commit a claim before dispatch, outside any memory extraction batch."""
        return claim_next_admin_command(self.db)

    def finish_admin_command(
        self, command_id: int, *, result: dict | None = None,
        error_type: str = "", error_message: str = "",
    ) -> None:
        """Record completion separately from the dispatched action's own commits."""
        return finish_admin_command(
            self.db, command_id, result=result,
            error_type=error_type, error_message=error_message,
        )

    def set_note(self, key: str, text: str):
        return self.settings.set_note(key, text)

    def user_name(self, scope: Scope) -> str:
        return self._conversations.user_name(scope)

    def observe_guild_channel(
        self,
        guild_id: int,
        guild_name: str,
        channel_id: int,
        channel_name: str,
    ):
        """Persist the latest observed human-readable guild and channel names."""
        guild_name = str(guild_name)[:100]
        channel_name = str(channel_name)[:100]
        if not guild_name or not channel_name:
            return
        with self.db:
            self.db.execute(
                """INSERT INTO guild_metadata(guild_id,name,updated_at)
                   VALUES (?,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(guild_id) DO UPDATE SET
                       name=excluded.name,
                       updated_at=CURRENT_TIMESTAMP
                   WHERE guild_metadata.name<>excluded.name""",
                (str(guild_id), guild_name),
            )
            self.db.execute(
                """INSERT INTO channel_metadata(channel_id,guild_id,name,updated_at)
                   VALUES (?,?,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(channel_id) DO UPDATE SET
                       guild_id=excluded.guild_id,
                       name=excluded.name,
                       updated_at=CURRENT_TIMESTAMP
                   WHERE channel_metadata.guild_id<>excluded.guild_id
                      OR channel_metadata.name<>excluded.name""",
                (str(channel_id), str(guild_id), channel_name),
            )

    def latest_conversation_reset_cutoff(self) -> int:
        return self._conversations.latest_conversation_reset_cutoff()

    def history(self, scope: Scope):
        return self._conversations.history(scope)

    def personal_history(self, scope: Scope, allowed_scopes=()):
        if self.memory_mode(scope) not in {"normal", "read_only"}:
            return []
        sources = [
            source for source in allowed_scopes
            if self.memory_mode(source) in {"normal", "read_only"}
            and self.chat_log_enabled(source)
        ]
        return self._conversations.personal_history(scope, sources)

    def personal_public_candidates(self, user_id, guild_id, *, since, exclude_channel_id=None):
        return self._conversations.personal_public_candidates(
            user_id, guild_id, since=since, exclude_channel_id=exclude_channel_id,
        )

    def dm_owner_history_sources(self, user_id, *, since, allowed_guild_ids=(), recent_only=True):
        """Admit the owner's locally retained guild exchanges for a private DM only."""
        sources = []
        for source in self._conversations.dm_owner_guild_candidates(user_id, since=since):
            if (allowed_guild_ids and source.guild_id not in allowed_guild_ids
                    or self.memory_mode(source) not in {"normal", "read_only"}
                    or not self.chat_log_enabled(source)):
                continue
            sources.append(source)
            if recent_only and len(sources) >= self.history_turns:
                break
        return sources

    def _dm_owner_retained_scopes(self, scope, *, include_guilds, allowed_guild_ids, channel_ids):
        if (scope.guild_id is not None or self.memory_mode(scope) not in {"normal", "read_only"}
                or not self.chat_log_enabled(scope)):
            return []
        sources = [scope]
        if include_guilds:
            sources.extend(self.dm_owner_history_sources(
                scope.user_id, since=None, allowed_guild_ids=allowed_guild_ids, recent_only=False,
            ))
        if channel_ids is not None:
            sources = [source for source in sources if source.channel_id in channel_ids]
        return sources

    def dm_owner_history_page(
        self, scope: Scope, *, include_guilds, allowed_guild_ids, channel_ids,
        lower, upper, oldest, query, limit,
    ):
        """Read only current DM and authorized retained owner guild turns, never archives."""
        sources = self._dm_owner_retained_scopes(
            scope, include_guilds=include_guilds, allowed_guild_ids=allowed_guild_ids,
            channel_ids=channel_ids,
        )
        return self._conversations.dm_owner_history_page(
            scope, sources, lower=lower, upper=upper, oldest=oldest, query=query, limit=limit,
        )

    def dm_owner_history_counts(
        self, scope, *, include_guilds, allowed_guild_ids, channel_ids,
        lower, upper, query, group_by, offset_seconds,
    ):
        sources = self._dm_owner_retained_scopes(
            scope, include_guilds=include_guilds, allowed_guild_ids=allowed_guild_ids,
            channel_ids=channel_ids,
        )
        return self._conversations.dm_owner_history_counts(
            scope, sources, lower=lower, upper=upper, query=query,
            group_by=group_by, offset_seconds=offset_seconds,
        )

    def guild_retained_search_candidates(self, scope, *, channel_ids, **filters):
        """Locators only; the Discord adapter must verify current access and live text."""
        if self.memory_mode(scope) not in {"normal", "read_only"} or not self.chat_log_enabled(scope):
            raise ValueError("Local history is disabled")
        sources = [
            source for source in self._conversations.guild_retained_search_scopes(scope, channel_ids)
            if self.memory_mode(source) in {"normal", "read_only"} and self.chat_log_enabled(source)
        ]
        return self._conversations.guild_retained_search_candidates(
            scope, sources=sources, **filters,
        )

    def interaction_history(self, scope: Scope) -> dict | None:
        from .interaction_chronology import read_history

        if self.memory_mode(scope) in {'off', 'write_only'} or not self.chat_log_enabled(scope):
            return None
        return read_history(self.db, scope.conversation)

    def latest_turn_at(self, user_id: int | str) -> str | None:
        return self._conversations.latest_turn_at(user_id)

    def interaction_candidates(self, scope: Scope, *, accessible, oldest, lower, upper):
        from .interaction_history_candidates import candidates

        return candidates(self.db, scope, accessible=accessible, oldest=oldest,
                          lower=lower, upper=upper)

    def chat_history_records(self, scope: Scope, message_ids):
        return self._conversations.chat_history_records(scope, message_ids)

    def assistant_delivery_origin(self, scope: Scope, delivery_id: int):
        return self._conversations.assistant_delivery_origin(scope, delivery_id)

    def assistant_delivery_links(self, scope: Scope, message_ids):
        return self._conversations.assistant_delivery_links(scope, message_ids)

    def chat_history_reply_metadata(self, scope: Scope, message_ids):
        return self._conversations.chat_history_reply_metadata(scope, message_ids)

    @staticmethod
    def _memory_batch_source_hash(rows) -> str:
        """Fingerprint the exact turns approved by the LLM before committing."""
        fields = (
            "id", "message_id", "content", "reply", "exportable",
            "memory_context", "context_provenance",
        )
        values = [[row[key] for key in fields] for row in rows]
        encoded = json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()

    def _memory_write(self):
        """Avoid inner sqlite3 context-manager commits during an atomic memory batch."""
        return nullcontext() if self._atomic_memory_batch_open else self.db

    @contextmanager
    def atomic_memory_batch(self, scope: Scope, pending, *, expected_cursor: int):
        """Commit items, reconciliation, cursor and journal in exactly one transaction.

        The external LLM request must finish before entry. All writes within this context
        use _memory_write; a failed/stale batch is fully rolled back without partial items.
        """
        if not pending:
            raise ValueError("Cannot commit an empty memory batch")
        if self._atomic_memory_batch_open or self.db.in_transaction:
            raise RuntimeError("A conflicting SQLite transaction is already active")
        first_id = int(pending[0]["id"])
        last_id = int(pending[-1]["id"])
        expected_cursor = int(expected_cursor)
        signature = self._memory_batch_source_hash(pending)
        self.db.execute("BEGIN IMMEDIATE")
        self._atomic_memory_batch_open = True
        try:
            row = self.db.execute(
                "SELECT through_id FROM memory_extraction_cursors WHERE scope=?",
                (scope.conversation,),
            ).fetchone()
            active_cursor = int(row["through_id"]) if row is not None else 0
            if active_cursor != expected_cursor:
                raise RuntimeError("Memory extraction cursor changed during LLM request")
            current = self.db.execute(
                """SELECT * FROM turns WHERE scope=? AND id>?
                   ORDER BY id LIMIT ?""",
                (scope.conversation, expected_cursor, len(pending)),
            ).fetchall()
            if self._memory_batch_source_hash(current) != signature:
                raise RuntimeError("Memory extraction source turns changed during LLM request")

            yield
            self.save_memory_extraction_cursor(scope, last_id)
            self.db.execute(
                """INSERT INTO memory_extraction_batches(
                    scope, start_id, through_id, source_hash
                ) VALUES (?,?,?,?)""",
                (scope.conversation, first_id, last_id, signature),
            )
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        finally:
            self._atomic_memory_batch_open = False

    def memory_extraction_cursor(self, scope: Scope) -> int:
        row = self.db.execute(
            "SELECT through_id FROM memory_extraction_cursors WHERE scope=?",
            (scope.conversation,),
        ).fetchone()
        if row is not None:
            return int(row["through_id"])
        with self._memory_write():
            self.db.execute(
                """INSERT OR IGNORE INTO memory_extraction_cursors(
                       scope,realm,user_id,through_id
                   ) VALUES (?,?,?,0)""",
                (scope.conversation, scope.realm, str(scope.user_id)),
            )
        return 0

    def pending_memory_extraction(self, scope: Scope, *, limit: int | None = None):
        through = self.memory_extraction_cursor(scope)
        sql = "SELECT * FROM turns WHERE scope=? AND id>? ORDER BY id"
        params: tuple[object, ...] = (scope.conversation, through)
        if limit is not None:
            sql += " LIMIT ?"
            params += (int(limit),)
        return self.db.execute(sql, params).fetchall()

    def stale_memory_extraction_scopes(
        self,
        *,
        min_pending: int = 2,
        stale_after_seconds: int = 8 * 60 * 60,
        limit: int = 32,
    ) -> list[Scope]:
        """Return oldest scopes whose structured-memory tail has gone stale."""

        minimum = max(1, int(min_pending))
        maximum = max(1, int(limit))
        modifier = f"-{max(0, int(stale_after_seconds))} seconds"
        rows = self.db.execute(
            """SELECT t.scope,t.realm,t.user_id,
                      COUNT(*) AS pending_turns,
                      MIN(t.created_at) AS oldest_created_at
               FROM turns t
               LEFT JOIN memory_extraction_cursors c ON c.scope=t.scope
               WHERE t.id > COALESCE(c.through_id,0)
               GROUP BY t.scope,t.realm,t.user_id
               HAVING COUNT(*) >= ?
                  AND MIN(t.created_at) <= datetime('now', ?)
               ORDER BY oldest_created_at,t.scope
               LIMIT ?""",
            (minimum, modifier, maximum),
        ).fetchall()

        scopes: list[Scope] = []
        for row in rows:
            parts = str(row["scope"]).split(":")
            if len(parts) != 6 or parts[2] != "channel" or parts[4] != "user":
                continue
            try:
                if parts[0] == "guild":
                    guild_id: int | None = int(parts[1])
                elif parts[0] == "dm":
                    guild_id = None
                else:
                    continue
                channel_id = int(parts[3])
                user_id = int(row["user_id"])
            except (TypeError, ValueError):
                continue
            scopes.append(Scope(guild_id, channel_id, user_id))
        return scopes

    def memory_extraction_evidence(
        self,
        scope: Scope,
        *,
        before_id: int,
        limit: int = 4,
    ):
        """Return recent turns before the current extraction batch in chronological order."""

        rows = self.db.execute(
            """SELECT * FROM turns
               WHERE scope=? AND id<?
               ORDER BY id DESC LIMIT ?""",
            (scope.conversation, int(before_id), max(0, int(limit))),
        ).fetchall()
        return list(reversed(rows))

    def save_memory_extraction_cursor(self, scope: Scope, through: int):
        with self._memory_write():
            self.db.execute(
                """INSERT INTO memory_extraction_cursors(scope,realm,user_id,through_id,updated_at)
                   VALUES (?,?,?,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(scope) DO UPDATE SET
                       realm=excluded.realm,
                       user_id=excluded.user_id,
                       through_id=excluded.through_id,
                       updated_at=CURRENT_TIMESTAMP""",
                (scope.conversation, scope.realm, str(scope.user_id), int(through)),
            )

    def seen(self, message_id: int):
        return self._conversations.seen(message_id)

    def add(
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
        return self._conversations.add(
            scope,
            message_id,
            content,
            reply,
            name=name,
            memory_context=memory_context,
            context_provenance=context_provenance,
        )

    @contextmanager
    def track_server_turn(self, scope, message_id):
        """Track withdrawal during preflight, generation and multipart delivery."""
        key = (scope.guild_id, scope.channel_id, message_id)
        if key in self._pending_server_sources:
            yield
            return
        state = {"user": scope.user_id, "keys": [key],
                 "withdrawn": scope.guild_id is not None and self.server_memory_opted_out(scope.guild_id, scope.user_id)}
        self._pending_server_sources[key] = state
        try:
            yield
        finally:
            for source_key in state["keys"]:
                self._pending_server_sources.pop(source_key, None)

    def track_server_delivery(self, scope, message_id, reply_id):
        state = self._pending_server_sources.get((scope.guild_id, scope.channel_id, message_id))
        if state is not None:
            key = (scope.guild_id, scope.channel_id, reply_id)
            self._pending_server_sources[key] = state
            state["keys"].append(key)

    def record_completed_turn(
        self, scope: Scope, message_id: int, content: str, reply: str, *, name: str = "",
        memory_context=None, context_provenance=None,
    ):
        """Commit a delivered turn and its eligible public projection together."""
        if self.db.in_transaction:
            raise RuntimeError("A conflicting SQLite transaction is already active")
        values = self._conversations.turn_values(
            scope, message_id, content, reply, name=name, memory_context=memory_context,
            context_provenance=context_provenance,
        )
        self.db.execute("BEGIN IMMEDIATE")
        try:
            state = self._pending_server_sources.get((scope.guild_id, scope.channel_id, message_id))
            if state and state["withdrawn"]:
                provenance = json.loads(values[-1] or "{}")
                provenance["source_trigger_kind"] = "withdrawn"
                values = (*values[:-1], json.dumps(provenance, ensure_ascii=False))
            self._conversations.write_turn(scope, values)
            from .interaction_chronology import observe_completed

            observe_completed(self.db, scope.conversation, scope.realm,
                              str(scope.user_id), message_id, values[-1])
            self._conversations.write_shared_call(scope, message_id, name, content)
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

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
        return self._conversations.add_failed_turn(
            scope,
            message_id,
            content,
            name=name,
            reply=reply,
            status=status,
            stage=stage,
            reply_delivered=reply_delivered,
            error_type=error_type,
            error_fingerprint=error_fingerprint,
        )

    def add_memory_item(
        self,
        scope: Scope,
        content: str,
        *,
        kind: MemoryKind | str,
        disclosure: MemoryDisclosure | str,
        source_message_ids=(),
        confidence: float = 1.0,
        relationship_evidence: RelationshipEvidence | dict | None = None,
        user_name: str | None = None,
    ) -> int:
        return self._memories.add_memory_item(
            scope,
            content,
            kind=kind,
            disclosure=disclosure,
            source_message_ids=source_message_ids,
            confidence=confidence,
            relationship_evidence=relationship_evidence,
            user_name=user_name,
        )

    def memory_items(
        self,
        user_id: int | str,
        *,
        origin_realm: str | None = None,
        include_superseded: bool = False,
    ):
        return self._memories.memory_items(
            user_id,
            origin_realm=origin_realm,
            include_superseded=include_superseded,
        )

    def memory_item(self, item_id: int) -> MemoryItem | None:
        return self._memories.memory_item(item_id)

    def memory_item_edit_history(self, item_id: int):
        return self._memories.memory_item_edit_history(item_id)

    def revise_memory_item(
        self,
        item_id: int,
        *,
        expected_revision: int,
        content: str,
        kind: MemoryKind | str,
        disclosure: MemoryDisclosure | str,
        confidence: float,
        relationship_evidence: RelationshipEvidence | dict | None = None,
        admin_command_id: int | None = None,
    ) -> MemoryItem:
        return self._memories.revise_memory_item(
            item_id,
            expected_revision=expected_revision,
            content=content,
            kind=kind,
            disclosure=disclosure,
            confidence=confidence,
            relationship_evidence=relationship_evidence,
            admin_command_id=admin_command_id,
        )

    def retract_memory_item(
        self,
        item_id: int,
        *,
        expected_revision: int,
    ) -> MemoryItem:
        return self._memories.retract_memory_item(item_id, expected_revision=expected_revision)

    def delete_memory_item(self, item_id: int, *, expected_revision: int) -> None:
        self._memories.delete_memory_item(item_id, expected_revision=expected_revision)

    def memory_annotation(self, item_id: int) -> MemoryAnnotation | None:
        return self._memories.memory_annotation(item_id)

    def memory_annotations(self, item_ids) -> dict[int, MemoryAnnotation]:
        return self._memories.memory_annotations(item_ids)

    def upsert_memory_annotation(self, annotation: MemoryAnnotation) -> None:
        self._memories.upsert_memory_annotation(annotation)

    def reconfirm_memory_annotation(self, item_id: int, observed_at: str) -> bool:
        return self._memories.reconfirm_memory_annotation(item_id, observed_at)

    def reinforce_memory_annotation(
        self, scope: Scope, *, target_item_id: int, evidence_item_id: int
    ) -> bool:
        return self._memories.reinforce_memory_annotation(
            scope, target_item_id=target_item_id, evidence_item_id=evidence_item_id
        )

    def record_memory_usage(self, usages) -> int:
        return self._memories.record_memory_usage(usages)

    def set_admin_memory_annotation(
        self, item_id: int, *, expected_revision: int, fields: dict[str, object]
    ) -> MemoryAnnotation:
        return self._memories.set_admin_memory_annotation(
            item_id, expected_revision=expected_revision, fields=fields
        )

    def memory_reconciliation_candidates(self, scope: Scope, *, limit: int = 24):
        return self._memories.memory_reconciliation_candidates(scope, limit=limit)

    def add_memory_reconciliation_proposal(
        self,
        scope: Scope,
        *,
        new_memory_item_id: int,
        target_memory_item_id: int,
        relation: str,
        confidence: float,
        source_message_ids=(),
    ) -> int | None:
        return self._memories.add_memory_reconciliation_proposal(
            scope,
            new_memory_item_id=new_memory_item_id,
            target_memory_item_id=target_memory_item_id,
            relation=relation,
            confidence=confidence,
            source_message_ids=source_message_ids,
        )

    def memory_reconciliation_proposal_id(
        self,
        *,
        new_memory_item_id: int,
        target_memory_item_id: int,
        relation: str,
    ) -> int | None:
        return self._memories.memory_reconciliation_proposal_id(
            new_memory_item_id=new_memory_item_id,
            target_memory_item_id=target_memory_item_id,
            relation=relation,
        )

    def memory_reconciliation_proposals(self, user_id: int | str):
        return self._memories.memory_reconciliation_proposals(user_id)

    def apply_memory_reconciliation_proposal(
        self,
        proposal_id: int,
        *,
        min_confidence: float = 0.95,
    ) -> str:
        return self._memories.apply_memory_reconciliation_proposal(
            proposal_id, min_confidence=min_confidence,
        )

    def add_server_memory(self, guild_id: int, **proposal) -> int:
        """Persist one grounded community memory; NEVER pass unchecked model trust."""
        return self._server_memories.add_verified(guild_id, **proposal)

    def server_memory_candidates(
        self, scope: Scope, *, readable_channel_ids, member_user_ids,
        related_user_ids=(), limit: int = 100,
    ) -> list[dict]:
        """Server read is admin-scoped; the speaker's personal mode is irrelevant.

        The caller must supply live Discord membership/permission results.
        This API is not called by responses until the P4 reader is released.
        """
        if scope.guild_id is None:
            return []
        admin_mode = str(self.memory_mode_chain(scope)["effective"])
        if not memory_mode_capabilities(admin_mode)[0]:
            return []
        return self._server_memories.visible_items(
            scope, readable_channel_ids=readable_channel_ids,
            member_user_ids=member_user_ids, related_user_ids=related_user_ids,
            limit=limit,
        )

    def server_memory_opted_out(self, guild_id: int, user_id: int) -> bool:
        return self._server_memories.opted_out(guild_id, user_id)

    def set_server_memory_opt_out(self, guild_id: int, user_id: int, enabled: bool) -> int:
        removed = self._server_memories.set_opt_out(guild_id, user_id, enabled)
        if enabled:
            for (guild, _, _), state in self._pending_server_sources.items():
                if guild == guild_id and state["user"] == user_id:
                    state["withdrawn"] = True
        return removed

    def forget_server_memory_source(
        self, guild_id: int | None, channel_id: int, message_id: int
    ) -> int:
        """Hard-delete any item depending on a deleted source message."""
        state = self._pending_server_sources.get((guild_id, channel_id, message_id))
        if state is not None:
            state["withdrawn"] = True
        with self.db:
            from .interaction_chronology import withdraw_source

            withdraw_source(self.db, guild_id, channel_id, message_id)
            if guild_id is None:
                self.db.execute(
                    """UPDATE turns SET context_provenance=json_set(
                           CASE WHEN json_valid(context_provenance) THEN context_provenance ELSE '{}' END,
                           '$.source_trigger_kind','withdrawn')
                       WHERE realm='dm:' || user_id AND scope=realm || ':channel:' || ? || ':user:' || user_id
                       AND (message_id=? OR EXISTS (
                           SELECT 1 FROM json_each(CASE WHEN json_valid(context_provenance)
                           THEN json_extract(context_provenance,'$.assistant_message_ids') END) WHERE value=?))""",
                    (str(channel_id), str(message_id), str(message_id)),
                )
                return 0
            return self._server_memories.delete_message(guild_id, channel_id, message_id)

    def forget(self, scope: Scope):
        """Delete this user's automatically accumulated memory in the current realm."""
        with self.db:
            if scope.guild_id is not None:
                self._server_memories.forget_contributor(scope.guild_id, scope.user_id)
            for table in (
                "turns",
                "shared_calls",
                "shared_summaries",
                "interaction_chronology",
                "memory_extraction_cursors",
            ):
                self.db.execute(f"DELETE FROM {table} WHERE realm=? AND user_id=?",
                                (scope.realm, str(scope.user_id)))
            for table in ("memory_item_edit_history", "memory_item_annotations"):
                self.db.execute(
                    f"""DELETE FROM {table}
                       WHERE memory_item_id IN (
                           SELECT id FROM memory_items WHERE origin_realm=? AND user_id=?
                       )""",
                    (scope.realm, str(scope.user_id)),
                )
            self.db.execute(
                "DELETE FROM memory_items WHERE origin_realm=? AND user_id=?",
                (scope.realm, str(scope.user_id)),
            )
            self.db.execute(
                "DELETE FROM memory_reconciliation_proposals WHERE origin_realm=? AND user_id=?",
                (scope.realm, str(scope.user_id)),
            )
        self._discard_pending_visuals("discard_user", scope.realm, str(scope.user_id))

    def _discard_pending_visuals(self, operation: str, *args) -> None:
        """Clear both pending media stores after DB commits; failures remain independent."""
        for kind, pending in (("visual", self.pending_visuals), ("audio", self.pending_audio)):
            try:
                getattr(pending, operation)(*args)
            except Exception as exc:  # noqa: BLE001 - never fail a committed purge
                log.warning("Pending %s cleanup failed (%s, op=%s)",
                            kind, type(exc).__name__, operation)

    def discard_pending_visuals_for_message(self, channel_id, message_id) -> None:
        """Drop any pending media of a Discord message its author deleted."""
        try:
            row = self.db.execute(
                "SELECT realm,user_id FROM turns WHERE message_id=? AND scope LIKE ?",
                (str(message_id), f"%:channel:{int(channel_id)}:user:%"),
            ).fetchone()
        except (sqlite3.Error, ValueError) as exc:
            log.warning("Pending visual lookup failed (%s)", type(exc).__name__)
            return
        if row is not None:
            self._discard_pending_visuals(
                "discard_messages", row["realm"], str(channel_id), row["user_id"],
                [str(message_id)],
            )

    def pending_visual_keys(self) -> set[tuple[str, str, str, str]]:
        """``(realm, channel_id, user_id, message_id)`` of turns awaiting extraction.

        Both media stores use this set to sweep orphaned/committed turns.
        """
        rows = self.db.execute(
            """SELECT t.realm,t.scope,t.user_id,t.message_id FROM turns t
               LEFT JOIN memory_extraction_cursors c ON c.scope=t.scope
               WHERE t.id>COALESCE(c.through_id,0)"""
        ).fetchall()
        keys = set()
        for row in rows:
            fields = str(row["scope"]).split(":")
            # {realm kind}:{id}:channel:{channel id}:user:{user id}
            if len(fields) == 6 and fields[2] == "channel" and fields[4] == "user":
                keys.add((row["realm"], fields[3], str(row["user_id"]), str(row["message_id"])))
        return keys

    @staticmethod
    def _rowcount(cursor) -> int:
        return max(0, int(cursor.rowcount or 0))

    def purge_channel_memory(self, scope: Scope) -> int:
        """Delete automatic persistent memory for every user in one channel."""
        prefix = scope.channel + ":user:%"
        deleted = 0
        with self.db:
            if scope.guild_id is not None:
                deleted += self._server_memories.purge_channel(scope.guild_id, scope.channel_id)
            for table in (
                "turns",
                "shared_calls",
                "shared_summaries",
                "interaction_chronology",
                "memory_extraction_cursors",
            ):
                cursor = self.db.execute(f"DELETE FROM {table} WHERE scope LIKE ?", (prefix,))
                deleted += self._rowcount(cursor)
            # A public memory elsewhere in the realm may quote a duplicate purged here (#471).
            quoting_targets = self._memories.reinforced_targets_of_channel(
                scope.realm, scope.channel_id
            )
            for table in ("memory_item_edit_history", "memory_item_annotations"):
                self.db.execute(
                    f"""DELETE FROM {table}
                       WHERE memory_item_id IN (
                           SELECT id FROM memory_items
                           WHERE origin_realm=? AND origin_channel_id=?
                       )""",
                    (scope.realm, str(scope.channel_id)),
                )
            cursor = self.db.execute(
                "DELETE FROM memory_items WHERE origin_realm=? AND origin_channel_id=?",
                (scope.realm, str(scope.channel_id)),
            )
            deleted += self._rowcount(cursor)
            cursor = self.db.execute(
                """DELETE FROM memory_reconciliation_proposals
                   WHERE origin_realm=? AND origin_channel_id=?""",
                (scope.realm, str(scope.channel_id)),
            )
            deleted += self._rowcount(cursor)
            self._memories.release_reinforced_evidence(quoting_targets)
        self._discard_pending_visuals("discard_channel", scope.realm, str(scope.channel_id))
        return deleted

    def purge_realm_memory(self, scope: Scope) -> int:
        """Delete automatic persistent memory in a guild/realm, preserving manual notes."""
        deleted = 0
        with self.db:
            if scope.guild_id is not None:
                deleted += self._server_memories.purge_guild(scope.guild_id)
            for table in (
                "turns",
                "shared_calls",
                "shared_summaries",
                "interaction_chronology",
                "memory_extraction_cursors",
            ):
                cursor = self.db.execute(f"DELETE FROM {table} WHERE realm=?", (scope.realm,))
                deleted += self._rowcount(cursor)
            for table in ("memory_item_edit_history", "memory_item_annotations"):
                self.db.execute(
                    f"""DELETE FROM {table}
                       WHERE memory_item_id IN (
                           SELECT id FROM memory_items WHERE origin_realm=?
                       )""",
                    (scope.realm,),
                )
            cursor = self.db.execute(
                "DELETE FROM memory_items WHERE origin_realm=?",
                (scope.realm,),
            )
            deleted += self._rowcount(cursor)
            cursor = self.db.execute(
                "DELETE FROM memory_reconciliation_proposals WHERE origin_realm=?",
                (scope.realm,),
            )
            deleted += self._rowcount(cursor)
        self._discard_pending_visuals("discard_realm", scope.realm)
        return deleted

    def purge_all_memory(self) -> int:
        """Delete all automatic persistent memory while preserving notes and configuration."""
        deleted = 0
        with self.db:
            deleted += self._server_memories.purge_all()
            self.db.execute("DELETE FROM memory_item_edit_history")
            self.db.execute("DELETE FROM memory_item_annotations")
            for table in (
                "turns",
                "shared_calls",
                "shared_summaries",
                "interaction_chronology",
                "memory_items",
                "memory_extraction_cursors",
                "memory_reconciliation_proposals",
            ):
                cursor = self.db.execute(f"DELETE FROM {table}")
                deleted += self._rowcount(cursor)
        self._discard_pending_visuals("discard_all")
        return deleted

    def shared_summary(self, scope):
        return self._conversations.shared_summary(scope)

    def pending_shared(self, scope):
        return self._conversations.pending_shared(scope)

    def shared_summary_snapshot(self, scope):
        """Read one coherent input, releasing the transaction before the LLM await."""
        if self.db.in_transaction:
            raise RuntimeError("A conflicting SQLite transaction is already active")
        self.db.execute("BEGIN")
        try:
            previous = self._conversations.shared_summary_row(scope)
            through = previous["through_id"] if previous is not None else 0
            pending = self._conversations.shared_calls_after(
                scope, through, limit=self.history_turns,
            )
            self.db.commit()
            return previous, pending
        except BaseException:
            self.db.rollback()
            raise

    def commit_shared_summary(self, scope, pending, *, expected_summary, text):
        """Validate the exact input and commit the result/cursor under one write lock."""
        if self.db.in_transaction:
            raise RuntimeError("A conflicting SQLite transaction is already active")
        if not pending:
            raise ValueError("Cannot commit an empty shared summary batch")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if self._conversations.shared_summary_row(scope) != expected_summary:
                raise SharedSummaryConflict("summary_changed")
            through = expected_summary["through_id"] if expected_summary is not None else 0
            current = self._conversations.shared_calls_after(scope, through, limit=len(pending))
            if [dict(row) for row in current] != [dict(row) for row in pending]:
                raise SharedSummaryConflict("source_changed")
            self._conversations.write_shared_summary(
                scope, pending[-1]["name"], text, pending[-1]["id"],
            )
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def public_candidates(self, user_id: int, guild_id: int | None = None):
        return self._conversations.public_candidates(user_id, guild_id)

    def public_context(self, allowed_scopes):
        return self._conversations.public_context(allowed_scopes)

    def emoji_rows(self):
        return self.settings.emoji_rows()

    def add_emoji(self, alias, emoji_id, description, source_guild_id=None):
        return self.settings.add_emoji(alias, emoji_id, description, source_guild_id)

    def edit_emoji(self, alias, description):
        return self.settings.edit_emoji(alias, description)

    def remove_emoji(self, alias):
        return self.settings.remove_emoji(alias)

    def memory_mode_override(self, key: str) -> str | None:
        return self.settings.memory_mode_override(key)

    def memory_mode_chain(self, scope: Scope) -> dict[str, str | None]:
        overrides = {
            "global": self.memory_mode_override("global"),
            scope.channel: self.memory_mode_override(scope.channel),
        }
        if scope.guild_id is not None:
            overrides[scope.realm] = self.memory_mode_override(scope.realm)
        return resolve_scope_chain(overrides, scope, default="normal")

    @staticmethod
    def _user_memory_key(user_id: int | str) -> str:
        user = int(user_id)
        if user <= 0:
            raise ValueError("Invalid Discord user id")
        return f"user:{user}"

    def cross_scope_opt_in(self, user_id: int | str) -> bool:
        key = "config:personal_memory_cross_scope:" + self._user_memory_key(user_id)
        return self.settings.note(key) == "on"

    def set_cross_scope_opt_in(self, user_id: int | str, enabled: bool) -> None:
        key = "config:personal_memory_cross_scope:" + self._user_memory_key(user_id)
        self.settings.set_note(key, "on" if enabled else "")

    def user_memory_mode(self, user_id: int | str) -> str:
        """The owner's global read/write preference, independent of admin scope rules."""
        return self.memory_mode_override(self._user_memory_key(user_id)) or "normal"

    def set_user_memory_mode(self, user_id: int | str, mode: str) -> None:
        if mode not in {"normal", "read_only", "off"}:
            raise ValueError("Invalid user memory preference")
        self.set_memory_mode_override(
            self._user_memory_key(user_id), None if mode == "normal" else mode
        )

    def memory_mode(self, scope: Scope) -> str:
        """Intersect administrator policy and the current speaker's preference."""
        admin = memory_mode_capabilities(str(self.memory_mode_chain(scope)["effective"]))
        owner = memory_mode_capabilities(self.user_memory_mode(scope.user_id))
        flags = (admin[0] and owner[0], admin[1] and owner[1])
        return {
            (True, True): "normal",
            (True, False): "read_only",
            (False, True): "write_only",
            (False, False): "off",
        }[flags]

    def set_memory_mode_override(self, key: str, mode: str | None):
        return self.settings.set_memory_mode_override(key, mode)

    def memory_mode_overrides(self) -> dict[str, str]:
        return self.settings.memory_mode_overrides()

    def chat_log_mode_override(self, key: str) -> str | None:
        return self.settings.chat_log_mode_override(key)

    def chat_log_mode_chain(self, scope: Scope) -> dict[str, str | None]:
        overrides = {
            "global": self.chat_log_mode_override("global"),
            scope.channel: self.chat_log_mode_override(scope.channel),
        }
        if scope.guild_id is not None:
            overrides[scope.realm] = self.chat_log_mode_override(scope.realm)
        return resolve_scope_chain(overrides, scope, default="on")

    def chat_log_enabled(self, scope: Scope) -> bool:
        return self.chat_log_mode_chain(scope)["effective"] == "on"

    def set_chat_log_mode_override(self, key: str, mode: str | None):
        return self.settings.set_chat_log_mode_override(key, mode)

    def chat_log_mode_overrides(self) -> dict[str, str]:
        return self.settings.chat_log_mode_overrides()
