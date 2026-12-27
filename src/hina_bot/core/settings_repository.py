"""Settings persistence on the connection owned and closed by Store.

Construction performs no SQL. Each write keeps its existing transaction boundary;
callers must not wrap unrelated settings writes in a memory extraction batch.
"""

import os
import sqlite3

from .config import (
    LEGACY_OPENROUTER_EFFORT_KEYS,
    migrate_openrouter_provider_json,
    migrate_openrouter_reasoning_rows,
)
from .retired_config import migrate_simplified_rows
from .scope_overrides import CHATLOG_CAPTURE_NOTE_PREFIX


class SettingsRepository:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def note(self, key: str) -> str:
        row = self.db.execute("SELECT text FROM notes WHERE scope=?", (key,)).fetchone()
        return row[0] if row else ""

    def set_note(self, key: str, text: str):
        with self.db:
            if text:
                self.db.execute("INSERT OR REPLACE INTO notes VALUES (?,?)", (key, text[:1500]))
            else:
                self.db.execute("DELETE FROM notes WHERE scope=?", (key,))

    def emoji_rows(self):
        return self.db.execute("SELECT * FROM emoji_registry ORDER BY alias").fetchall()

    def add_emoji(self, alias, emoji_id, description, source_guild_id=None):
        with self.db:
            self.db.execute("INSERT INTO emoji_registry VALUES (?,?,?,?)",
                            (alias, emoji_id, description, source_guild_id))

    def edit_emoji(self, alias, description):
        with self.db:
            return self.db.execute("UPDATE emoji_registry SET description=? WHERE alias=?",
                                   (description, alias)).rowcount > 0

    def remove_emoji(self, alias):
        with self.db:
            return self.db.execute("DELETE FROM emoji_registry WHERE alias=?", (alias,)).rowcount > 0

    def memory_mode_override(self, key: str) -> str | None:
        row = self.db.execute("SELECT mode FROM memory_modes WHERE scope=?", (key,)).fetchone()
        return row[0] if row else None

    def set_memory_mode_override(self, key: str, mode: str | None):
        if mode is not None and mode not in {"normal", "read_only", "write_only", "off"}:
            raise ValueError("Invalid memory mode")
        with self.db:
            if mode is None:
                self.db.execute("DELETE FROM memory_modes WHERE scope=?", (key,))
            else:
                self.db.execute("INSERT OR REPLACE INTO memory_modes VALUES (?,?)", (key, mode))

    def memory_mode_overrides(self) -> dict[str, str]:
        rows = self.db.execute("SELECT scope,mode FROM memory_modes ORDER BY scope").fetchall()
        return {row["scope"]: row["mode"] for row in rows}

    def chat_log_mode_override(self, key: str) -> str | None:
        row = self.db.execute("SELECT mode FROM chat_log_modes WHERE scope=?", (key,)).fetchone()
        return row[0] if row else None

    def set_chat_log_mode_override(self, key: str, mode: str | None):
        if mode is not None and mode not in {"on", "off"}:
            raise ValueError("Invalid chat log mode")
        with self.db:
            if mode is None:
                self.db.execute("DELETE FROM chat_log_modes WHERE scope=?", (key,))
            else:
                self.db.execute("INSERT OR REPLACE INTO chat_log_modes VALUES (?,?)", (key, mode))

    def chat_log_mode_overrides(self) -> dict[str, str]:
        rows = self.db.execute("SELECT scope,mode FROM chat_log_modes ORDER BY scope").fetchall()
        return {row["scope"]: row["mode"] for row in rows}

    def replace_chatlog_override(self, key, *, enabled, capture):
        """Commit the two representations of one unified mode together."""
        if (enabled, capture) not in {
            (None, None), ("off", "all"), ("on", "all"), ("on", "direct"),
        }:
            raise ValueError("Invalid unified chat log setting")
        if self.db.in_transaction:
            raise RuntimeError("A conflicting SQLite transaction is already active")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if enabled is None:
                self.db.execute("DELETE FROM chat_log_modes WHERE scope=?", (key,))
                self.db.execute("DELETE FROM notes WHERE scope=?", (CHATLOG_CAPTURE_NOTE_PREFIX + key,))
            else:
                self.db.execute("INSERT OR REPLACE INTO chat_log_modes VALUES (?,?)", (key, enabled))
                self.db.execute("INSERT OR REPLACE INTO notes VALUES (?,?)",
                                (CHATLOG_CAPTURE_NOTE_PREFIX + key, capture))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def note_rows(self, prefix: str):
        return self.db.execute(
            "SELECT scope,text FROM notes WHERE scope LIKE ? ORDER BY scope",
            (prefix + "%",),
        ).fetchall()

    def replace_startup_snapshot(self, rows: list[tuple[str, str]]) -> None:
        with self.db:
            self.db.execute("DELETE FROM runtime_config_startup")
            self.db.executemany(
                """INSERT INTO runtime_config_startup(key,value,captured_at)
                   VALUES (?,?,CURRENT_TIMESTAMP)""",
                rows,
            )

    def migrate_memory_read_mode(self) -> None:
        """Retire obsolete overrides and canonicalize old modes at bot startup."""
        old_modes = ('"legacy"', '"tiered"', '"tiered_shadow"', '"shadow"', '"decision_shadow"')
        with self.db:
            for table in ("runtime_config", "runtime_config_startup"):
                self.db.execute(
                    f"DELETE FROM {table} WHERE key IN ('memory_session_followup', 'context_input_mode')"
                )
                self.db.execute(
                    f"UPDATE {table} SET value=? WHERE key='personal_memory_read_mode' "
                    "AND trim(value) IN (?, ?, ?, ?, ?)",
                    ('"full"', *old_modes),
                )
                self.db.execute(
                    f"UPDATE {table} SET value=? WHERE key='rag_mode' AND trim(value) IN (?, ?)",
                    ('"full"', '"v1"', '"decision_shadow"'),
                )

    def migrate_openrouter_request_options(self, *, baseline: dict | None = None) -> None:
        """Upgrade persisted provider-only values once, keeping new rows and timestamps."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for table in ("runtime_config", "runtime_config_startup"):
                legacy = self.db.execute(
                    f"SELECT value FROM {table} WHERE key='openrouter_provider_preferences'"
                ).fetchone()
                if legacy is not None and self.db.execute(
                    f"SELECT 1 FROM {table} WHERE key='openrouter_request_options'"
                ).fetchone() is None:
                    self.db.execute(
                        f"UPDATE {table} SET key='openrouter_request_options',value=? "
                        "WHERE key='openrouter_provider_preferences'",
                        (migrate_openrouter_provider_json(legacy[0]),),
                    )
                self.db.execute(f"DELETE FROM {table} WHERE key='openrouter_provider_preferences'")
            tables = ("runtime_config_startup", "runtime_config")
            rows = [
                dict(self.db.execute(f"SELECT key,value FROM {table}").fetchall())
                for table in tables
            ]
            previous = [row.copy() for row in rows]
            migrate_openrouter_reasoning_rows(*rows, baseline=baseline)
            for table, timestamp, before, after in zip(
                tables, ("captured_at", "updated_at"), previous, rows, strict=True,
            ):
                for key in LEGACY_OPENROUTER_EFFORT_KEYS:
                    if key in before:
                        self.db.execute(f"DELETE FROM {table} WHERE key=?", (key,))
                key = "openrouter_request_options"
                if key in after and before.get(key) != after[key]:
                    self.db.execute(
                        f"INSERT INTO {table}(key,value,{timestamp}) VALUES (?,?,CURRENT_TIMESTAMP) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, after[key]),
                    )
            self.db.execute(
                "UPDATE OR IGNORE runtime_config_startup "
                "SET key='_openrouter_request_options_from_file' "
                "WHERE key='_openrouter_provider_preferences_from_file'"
            )
            self.db.execute(
                "DELETE FROM runtime_config_startup WHERE key='_openrouter_provider_preferences_from_file'"
            )

    def migrate_simplified_config(self, base) -> None:
        """Remove retired runtime rows and preserve the effective consolidated settings."""
        tables = ("runtime_config_startup", "runtime_config")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            rows = [dict(self.db.execute(f"SELECT key,value FROM {table}").fetchall()) for table in tables]
            before = [row.copy() for row in rows]
            migrate_simplified_rows(
                *rows, env=os.environ,
                baseline={key: getattr(base, key) for key in (
                    "gemini_store_scopes", "gemini_pdf_scope", "web_search_backend",
                )},
            )
            for table, timestamp, prior, current in zip(
                tables, ("captured_at", "updated_at"), before, rows, strict=True,
            ):
                for key in prior.keys() - current.keys():
                    self.db.execute(f"DELETE FROM {table} WHERE key=?", (key,))
                for key, value in current.items():
                    if prior.get(key) != value:
                        self.db.execute(
                            f"INSERT INTO {table}(key,value,{timestamp}) VALUES (?,?,CURRENT_TIMESTAMP) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (key, value),
                        )

    def runtime_values(self) -> dict[str, str]:
        rows = self.db.execute(
            "SELECT key,value FROM runtime_config ORDER BY key"
        ).fetchall()
        return {str(row["key"]): str(row["value"]) for row in rows}

    def set_runtime_value(self, attr: str, encoded: str | None) -> None:
        with self.db:
            if encoded is None:
                self.db.execute("DELETE FROM runtime_config WHERE key=?", (attr,))
            else:
                self.db.execute(
                    """INSERT INTO runtime_config(key,value,updated_at)
                       VALUES (?,?,CURRENT_TIMESTAMP)
                       ON CONFLICT(key) DO UPDATE SET
                           value=excluded.value, updated_at=CURRENT_TIMESTAMP""",
                    (attr, encoded),
                )

    def set_runtime_values(self, values: dict[str, str | None]) -> None:
        """Commit a coupled set of runtime overrides in one SQLite transaction."""
        with self.db:
            for attr, encoded in values.items():
                if encoded is None:
                    self.db.execute("DELETE FROM runtime_config WHERE key=?", (attr,))
                else:
                    self.db.execute(
                        """INSERT INTO runtime_config(key,value,updated_at)
                           VALUES (?,?,CURRENT_TIMESTAMP)
                           ON CONFLICT(key) DO UPDATE SET
                               value=excluded.value, updated_at=CURRENT_TIMESTAMP""",
                        (attr, encoded),
                    )

    def clear_runtime_values(self) -> int:
        """Delete only persisted runtime overrides, in one transaction."""
        with self.db:
            return int(self.db.execute("DELETE FROM runtime_config").rowcount)
