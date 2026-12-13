"""Internal locators for explicit owner-only interaction lookup. No raw text projection."""

import json

from .routing import Scope

MAX_CANDIDATES = 24


def _delivery_ids(raw):
    if not isinstance(raw, list):
        return ()
    return tuple(dict.fromkeys(
        int(value) for value in raw[:4]
        if isinstance(value, str) and value.isascii() and value.isdecimal()
        and len(value) <= 19 and 0 < int(value) < 2**63
    ))


def _scope(value, owner):
    try:
        parts = value.split(":")
        if len(parts) != 6 or parts[2] != "channel" or parts[4] != "user":
            return None
        if parts[0] == "guild":
            guild_id = int(parts[1])
        elif parts[0] == "dm" and parts[1] == str(owner):
            guild_id = None
        else:
            return None
        scope = Scope(guild_id, int(parts[3]), owner)
        return scope if scope.conversation == value else None
    except (ValueError, TypeError, AttributeError):
        return None


def candidates(db, scope, *, accessible, oldest, lower, upper):
    """Return at most 24 locators, including older reset-era completed turns.

    Candidate scope/author claims are local hints only: the Discord adapter must
    verify actual membership, visibility, author, trigger and delivery before use.
    """
    direction = "ASC" if oldest else "DESC"
    if not accessible:
        boundary = "scope=?"
        params = (scope.conversation,)
    elif scope.guild_id is not None:
        boundary = "realm=? AND (scope=? OR exportable=1)"
        params = (scope.realm, scope.conversation)
    else:
        boundary = "(scope=? OR (realm LIKE 'guild:%' AND exportable=1))"
        params = (scope.conversation,)
    results = {}
    excluded = set()
    more = False
    sources = [("turns", "")]
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='conversation_debug_archive' AND type='table'").fetchone():
        sources.append(("conversation_debug_archive", " AND record_type='turn'"))
    for table, extra in sources:
        rows = db.execute(
            f"""SELECT scope, message_id, context_provenance, exportable FROM {table}
                WHERE user_id=? AND {boundary}{extra}
                AND length(message_id) BETWEEN 1 AND 19
                AND message_id NOT GLOB '*[^0-9]*'
                AND CAST(message_id AS INTEGER)>? AND CAST(message_id AS INTEGER)<?
                ORDER BY CAST(message_id AS INTEGER) {direction}, scope LIMIT ?""",
            (str(scope.user_id), *params, lower, upper, MAX_CANDIDATES + 1),
        ).fetchall()
        more |= len(rows) > MAX_CANDIDATES
        for value, mid, raw, public in rows[:MAX_CANDIDATES]:
            origin = _scope(value, scope.user_id)
            if origin is None:
                continue
            mid = int(mid)
            key = (value, mid)
            try:
                data = json.loads(raw or "{}")
            except (ValueError, TypeError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            kind = data.get("source_trigger_kind")
            if kind in ("withdrawn", "bot"):
                excluded.add(key)
                results.pop(key, None)
                continue
            if key in excluded or key in results:
                continue
            if origin.conversation != scope.conversation and not public:
                continue
            results[key] = (origin, mid, _delivery_ids(data.get("assistant_message_ids")), kind)
    # A retained endpoint may outlive pruning. Its original public visibility was
    # not stored in v5, so only use endpoints of this exact conversation.
    row = db.execute(
        """SELECT first_message_id,last_message_id,first_delivery_ids,last_delivery_ids
           FROM interaction_chronology WHERE scope=? AND user_id=?""",
        (scope.conversation, str(scope.user_id)),
    ).fetchone()
    if row:
        for mid, raw in ((row[0], row[2]), (row[1], row[3])):
            key = (scope.conversation, mid)
            if lower < mid < upper and key not in excluded and key not in results:
                results[key] = (scope, mid, _delivery_ids(json.loads(raw)), "endpoint")
    ordered = sorted(results.values(), key=lambda item: item[1], reverse=not oldest)
    return ordered[:MAX_CANDIDATES], more or len(ordered) > MAX_CANDIDATES
