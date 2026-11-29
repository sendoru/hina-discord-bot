"""Read-only usage aggregation over retained logical request telemetry."""

import json
import re
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from itertools import chain
from zoneinfo import ZoneInfo

from .timeutils import parse_local_time

PERIODS = ("7", "14", "28", "90")
DIMENSIONS = {
    "user_id": "User",
    "model": "Model",
    "provider": "API provider",
    "operation": "Purpose",
    "space": "Location",
    "guild": "Server",
    "channel": "Channel",
}
METRICS = {
    "calls": "API requests",
    "turns": "Linked turns",
    "input_tokens": "Input tokens",
    "output_tokens": "Output tokens",
}
UNKNOWN = "Unknown / system"
TOTALS = """
    COUNT(*) AS calls, COUNT(DISTINCT turn_id) AS turns,
    SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens,
    COUNT(*) - COUNT(turn_id) AS unlinked_calls,
    COUNT(input_tokens) AS input_known, COUNT(output_tokens) AS output_known,
    COUNT(CASE WHEN user_id = 'Unknown / system' THEN 1 END) AS unattributed
"""
CHANNEL = re.compile(r"(?:^|:)channel:([0-9]+)(?:$|:)")


def usage_dates(period: str, start: str, end: str, today: date) -> tuple[date, date]:
    if period in PERIODS:
        return today - timedelta(days=int(period) - 1), today
    if period != "custom":
        raise ValueError("Select a supported period.")
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        raise ValueError("Enter a start and end date for a custom period.") from None
    if not 0 <= (last - first).days < 366:
        raise ValueError("Select an ordered date range of at most 366 days.")
    return first, last


def _text(value):
    return value if isinstance(value, str) and value else None


def _tokens(value):
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def _calls(usage, timezone):
    seen = set()
    for row in usage:
        requested_model = _text(row.get("model"))
        if not requested_model or not (at := parse_local_time(_text(row.get("at")) or "", "UTC")):
            continue
        provider = _text(row.get("provider")) or UNKNOWN
        request_id = _text(row.get("usage_request_id"))
        generation = _text(row.get("generation_id"))
        if request_id:
            key = ("request", request_id)
        elif generation and provider == "openrouter":
            key = ("generation", generation)
        else:
            key = ("legacy", json.dumps(row, sort_keys=True, ensure_ascii=False))
        if key in seen:
            continue
        seen.add(key)
        operation = _text(row.get("operation")) or UNKNOWN
        actual_model = _text(row.get("actual_model"))
        model = actual_model or f"{requested_model} (requested)"
        input_tokens = row.get("input_tokens")
        output_tokens = row.get("output_tokens")
        if operation.startswith("decision.") and "decision_request_ms" in row:
            # Historical Decision telemetry wrote an aggregate output zero even when omitted.
            output_tokens = row.get("decision_output_tokens")
        if input_tokens is None:
            input_tokens = row.get("provider_input_tokens")
        if output_tokens is None:
            output_tokens = row.get("provider_output_tokens")
        yield (
            at.astimezone(timezone).date().isoformat(), at.isoformat(), _text(row.get("turn_id")),
            model, provider, operation, _tokens(input_tokens), _tokens(output_tokens),
        )


def build_usage(snapshot, repository, *, first, last, filters, sort, timezone):
    first_day, last_day = first.isoformat(), last.isoformat()
    rows = [row for row in _calls(snapshot.usage, ZoneInfo(timezone))
            if first_day <= row[0] <= last_day]
    owners = repository.usage_turn_owners(sorted({row[2] for row in rows if row[2]}))
    spaces = {}
    for row in chain(snapshot.exchanges, snapshot.events):
        kind = row.get("scope")
        if kind in ("dm", "guild") and (turn_id := _text(row.get("turn_id"))):
            spaces[turn_id] = kind
    names = {}
    normalized = []
    for row in rows:
        turn_id = row[2]
        owner = owners.get(turn_id, {})
        realm = owner.get("realm", "")
        channel = CHANNEL.search(owner.get("scope", ""))
        user = owner.get("user_id") or UNKNOWN
        if owner.get("name"):
            names[user] = owner["name"]
        space = realm.split(":", 1)[0] if realm.startswith(("dm:", "guild:")) else spaces.get(turn_id, UNKNOWN)
        guild = realm.removeprefix("guild:") if realm.startswith("guild:") else UNKNOWN
        normalized.append((*row, user, space, guild, channel[1] if channel else UNKNOWN))

    clauses = []
    arguments = []
    for dimension in DIMENSIONS:
        values = filters.get(dimension, [])
        if values:
            clauses.append(f"{dimension} IN (SELECT value FROM json_each(?))")
            arguments.append(json.dumps(values))
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    sort = sort if sort in METRICS else "calls"

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("""
            CREATE TABLE requests (
                day TEXT, at TEXT, turn_id TEXT, model TEXT, provider TEXT, operation TEXT,
                input_tokens INTEGER, output_tokens INTEGER,
                user_id TEXT, space TEXT, guild TEXT, channel TEXT
            )
        """)
        db.executemany("INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", normalized)
        observed = {row[0] for row in db.execute("SELECT DISTINCT day FROM requests")}
        coverage = dict(db.execute("SELECT MIN(at) AS first, MAX(at) AS last FROM requests").fetchone())
        totals = dict(db.execute(f"SELECT {TOTALS} FROM requests{where}", arguments).fetchone())
        daily_matches = {
            row["day"]: dict(row)
            for row in db.execute(f"SELECT day, {TOTALS} FROM requests{where} GROUP BY day", arguments)
        }
        groups = {
            dimension: [dict(row) for row in db.execute(
                f"SELECT {dimension} AS key, {TOTALS} FROM requests{where} "
                f"GROUP BY {dimension} ORDER BY {sort if dimension == 'user_id' else 'calls'} DESC, key",
                arguments,
            )]
            for dimension in ("user_id", "model", "operation")
        }
        options = {
            dimension: sorted(set(filters.get(dimension, [])) | {
                row[0] for row in db.execute(f"SELECT DISTINCT {dimension} FROM requests")
            })
            for dimension in DIMENSIONS
        }

    day_count = (last - first).days + 1
    daily = []
    for offset in range(day_count):
        day = (first + timedelta(days=offset)).isoformat()
        daily.append(daily_matches.get(day, {
            "day": day,
            "calls": 0 if day in observed else None,
            "input_tokens": 0 if day in observed else None,
            "output_tokens": 0 if day in observed else None,
            "input_known": 0,
            "output_known": 0,
        }))
    if not observed:
        totals["calls"] = totals["turns"] = None
    elif not totals["calls"]:
        totals["input_tokens"] = totals["output_tokens"] = 0
    else:
        # A window with only unlinked calls has no observed turn count.
        if not totals["turns"]:
            totals["turns"] = None

    return {
        "totals": totals, "daily": daily, "groups": groups, "options": options, "names": names,
        "coverage": coverage, "observed_days": len(observed), "day_count": day_count,
    }
