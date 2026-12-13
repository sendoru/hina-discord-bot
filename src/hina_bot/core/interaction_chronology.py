"""Content-free endpoints of known completed interactions, scoped to the owner/channel."""

from datetime import UTC, datetime, timedelta
import json

_DISCORD_EPOCH = datetime(2015, 1, 1, tzinfo=UTC)


def _snowflake(value):
    try:
        if isinstance(value, bool):
            return None
        text = str(value)
        if not text.isascii() or not text.isdecimal() or len(text) > 19:
            return None
        mid = int(text)
        return mid if 2**22 <= mid < 2**63 else None
    except (TypeError, ValueError):
        return None


def _timestamp(mid):
    return (_DISCORD_EPOCH + timedelta(milliseconds=mid >> 22)).isoformat()


def observe_completed(db, scope, realm, user_id, message_id, provenance):
    """Borrow the completed-turn or offline migration transaction; no raw content copied."""
    mid = _snowflake(message_id)
    if mid is None:
        return
    try:
        data = json.loads(provenance or "{}")
    except (TypeError, ValueError):
        return
    if not isinstance(data, dict) or data.get("source_trigger_kind") not in ("explicit", "implicit"):
        return
    deliveries = data.get("assistant_message_ids")
    ids = sorted({str(value) for value in deliveries if _snowflake(value) is not None}) if isinstance(deliveries, list) else []
    encoded = json.dumps(ids, separators=(",", ":"))
    db.execute(
        """INSERT INTO interaction_chronology
           (scope,realm,user_id,first_message_id,last_message_id,first_delivery_ids,last_delivery_ids)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(scope) DO UPDATE SET
             first_delivery_ids=CASE WHEN excluded.first_message_id < first_message_id
               THEN excluded.first_delivery_ids ELSE first_delivery_ids END,
             last_delivery_ids=CASE WHEN excluded.last_message_id > last_message_id
               THEN excluded.last_delivery_ids ELSE last_delivery_ids END,
             first_message_id=min(first_message_id,excluded.first_message_id),
             last_message_id=max(last_message_id,excluded.last_message_id)""",
        (scope, realm, user_id, mid, mid, encoded, encoded),
    )


def read_history(db, scope):
    row = db.execute(
        "SELECT first_message_id,last_message_id FROM interaction_chronology WHERE scope=?", (scope,)
    ).fetchone()
    if row is None:
        return None
    return {
        "scope": "current_channel_or_dm",
        "first_known_interaction_at": _timestamp(row[0]),
        "last_known_interaction_at": _timestamp(row[1]),
        "history_completeness": "partial",
    }


def withdraw_source(db, guild_id, channel_id, message_id):
    """Conservatively invalidate a scope's endpoints if either supporting source is deleted."""
    mid = _snowflake(message_id)
    if mid is None:
        return
    prefix = f"guild:{guild_id}:channel:{channel_id}:user:%" if guild_id is not None else f"dm:%:channel:{channel_id}:user:%"
    db.execute(
        """DELETE FROM interaction_chronology WHERE scope LIKE ? AND (
             first_message_id=? OR last_message_id=? OR
             EXISTS (SELECT 1 FROM json_each(first_delivery_ids) WHERE value=?) OR
             EXISTS (SELECT 1 FROM json_each(last_delivery_ids) WHERE value=?))""",
        (prefix, mid, mid, str(mid), str(mid)),
    )
