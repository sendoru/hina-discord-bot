"""One completion-time ordering for persisted exchanges and their live representations."""

from __future__ import annotations

from datetime import UTC, datetime

from hina_bot.core.memory_context import turn_context_provenance


def _timestamp(value) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _snowflake_id(value) -> int:
    value = str(value or "")
    return int(value) if value.isascii() and value.isdecimal() else 0


def assistant_delivery_ids(turn) -> tuple[str, ...]:
    ids = turn_context_provenance(turn).get("assistant_message_ids", [])
    if not isinstance(ids, list):
        return ()
    # An invalid or incomplete list is not proof that a whole stored reply is visible.
    if any(type(mid) not in (str, int) or not _snowflake_id(mid) for mid in ids):
        return ()
    if len(set(map(str, ids))) != len(ids):
        return ()
    return tuple(map(str, ids))


class PersonalHistoryOrder:
    """Stored exchanges use the snapshot order, including equal completion timestamps.

    A duplicate live request or delivery belongs to the same exchange. Unmatched
    live rows use their own message time, falling back to the Discord snowflake.
    Rows without either keep their original relative order after timed rows.
    """

    def __init__(self, turns):
        self._turns = {}
        self._live = {}
        for index, turn in enumerate(turns):
            timestamp = _timestamp(turn["created_at"])
            key = (timestamp if timestamp is not None else float("-inf"), 0, index)
            mid = str(turn["message_id"])
            self._turns[mid] = key
            self._live[("user", mid)] = (*key, 0)
            for part, delivery in enumerate(assistant_delivery_ids(turn), start=1):
                self._live[("assistant", delivery)] = (*key, part)

    def stored(self, turn, role="user"):
        return (*self._turns[str(turn["message_id"])], int(role == "assistant"))

    def live(self, row):
        mid = str(row.get("message_id") or "")
        match = self._live.get((row.get("role"), mid))
        if match is not None:
            return match
        timestamp = _timestamp(row.get("unix_time"))
        if timestamp is None:
            timestamp = _timestamp(row.get("at"))
        snowflake = _snowflake_id(mid)
        if timestamp is None and snowflake:
            timestamp = ((snowflake >> 22) + 1420070400000) / 1000
        return (timestamp if timestamp is not None else float("inf"), 1, snowflake, 0)
