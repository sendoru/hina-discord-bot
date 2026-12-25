"""Private DM lookup of completed, locally retained owner exchanges."""

import secrets
from datetime import UTC, datetime

import discord

from hina_bot.ai.local_tools import LocalToolError
from hina_bot.ai.prompts import load_prompt

OWNER_KEYS = {
    "mode", "query", "start_at", "end_at", "channel_ids", "sort_order",
    "cursor", "before_message_id", "include_before_reset", "interaction_limit",
}


def _boundary(at):
    # Snowflakes have millisecond precision; round an exact fractional
    # millisecond boundary up for both inclusive starts and exclusive ends.
    return (discord.utils.time_snowflake(at, high=True) + 1
            if at.microsecond % 1000 else discord.utils.time_snowflake(at))


def _filters(lookup, args):
    if set(args) - OWNER_KEYS or args.get("mode", "owner") != "owner":
        raise LocalToolError("invalid_arguments")
    query = args.get("query", "")
    order = args.get("sort_order", "desc")
    limit = args.get("interaction_limit", 6)
    if (not isinstance(query, str) or len(query) > 200
            or order not in ("asc", "desc")
            or type(limit) is not int or not 1 <= limit <= 6
            or ("interaction_limit" in args and limit > 5)
            or args.get("include_before_reset", False) is not False
            or any(key in args and args[key] is None for key in (
                "start_at", "end_at", "channel_ids", "before_message_id", "cursor"))):
        raise LocalToolError("invalid_arguments")
    start = lookup._timestamp(args.get("start_at"))
    end = lookup._timestamp(args.get("end_at"))
    if start is not None and end is not None and start >= end:
        raise LocalToolError("invalid_arguments")
    channel_ids = lookup._ids(args.get("channel_ids"))
    filters = {"query": query.strip().casefold(), "sort_order": order,
               "start_at": start, "end_at": end, "channel_ids": channel_ids,
               "interaction_limit": limit}
    if "cursor" in args:
        cursor = args["cursor"]
        if not isinstance(cursor, str) or len(cursor) > 64 or "before_message_id" in args:
            raise LocalToolError("invalid_cursor")
        saved = lookup.owner_cursors.get(cursor)
        if saved is None or any(
            key in args and value != saved["filters"][key] for key, value in filters.items()
        ):
            raise LocalToolError("invalid_cursor")
        return saved["filters"], saved["lower"], saved["upper"]
    lower, upper = 0, lookup.message.id
    if start is not None:
        lower = max(lower, _boundary(start) - 1)
    if end is not None:
        upper = min(upper, _boundary(end))
    if "before_message_id" in args:
        upper = min(upper, lookup._ids([args["before_message_id"]])[0])
    return filters, lower, upper


def _excerpt(text, budget, query):
    """Keep a literal hit visible even when the stored half must be truncated."""
    start = 0
    if query and budget and len(text) > budget and query not in text[:budget].casefold():
        folded = text.casefold()
        hit = folded.find(query)
        if hit >= 0:
            # Casefold can expand Unicode characters (e.g. ß -> ss).
            if len(folded) != len(text):
                remaining = hit
                for hit, char in enumerate(text):
                    remaining -= len(char.casefold())
                    if remaining < 0:
                        break
            start = min(len(text) - budget, max(0, hit - max(0, budget - len(query)) // 2))
    return text[start:start + budget], start


def _rows(lookup, scope, turn, remaining, query):
    mid = turn["message_id"]
    completed = datetime.fromisoformat(turn["created_at"])
    if completed.tzinfo is None:
        completed = completed.replace(tzinfo=UTC)
    fields = {
        "channel_id": str(scope.channel_id),
        "guild_id": str(scope.guild_id) if scope.guild_id is not None else None,
        "source_turn_message_id": mid, "source": "sqlite",
        "before_reset": False, "provenance_class": "reference_material",
    }
    content, reply = turn["content"], turn["reply"]
    # Keep both halves, even when a single long exchange must be shortened.
    user_max, reply_max = min(2000, len(content)), min(2000, len(reply))
    if user_max + reply_max > remaining:
        user_max = min(user_max, max(remaining // 2, remaining - reply_max))
        reply_max = min(reply_max, remaining - user_max)
    user_excerpt, user_offset = _excerpt(content, user_max, query)
    reply_excerpt, reply_offset = _excerpt(reply, reply_max, query)
    return [
        dict(fields, role="user", author_user_id=str(scope.user_id),
             author_name=turn["name"][:100], message_id=mid,
             at=discord.utils.snowflake_time(int(mid)).isoformat(),
             timestamp_basis="stored_message_id", content=user_excerpt, content_offset=user_offset,
             content_kind="stored_user_input", truncated=user_max < len(content)),
        dict(fields, role="assistant", author_user_id=str(lookup.bot_id),
             message_id=None, at=completed.isoformat(), timestamp_basis="turn_completed_at",
             content=reply_excerpt, content_offset=reply_offset, content_kind="stored_reply",
             truncated=reply_max < len(reply)),
    ]


def lookup_owner_history(lookup, args):
    filters, lower, upper = _filters(lookup, args)
    if lookup.scope.guild_id is not None:
        raise LocalToolError("unsupported_scope")
    lookup._visibility(lookup.message.channel)
    if lookup.store.memory_mode(lookup.scope) not in {"normal", "read_only"}:
        raise LocalToolError("permission_denied")

    # Recheck reset and source policies on every page, not just cursor creation.
    lower = max(lower, lookup.store.latest_conversation_reset_cutoff())
    upper = min(upper, lookup.message.id)
    oldest = filters["sort_order"] == "asc"
    limit = min(filters["interaction_limit"], lookup.MAX_ROWS // 2)
    candidates = lookup.store.dm_owner_history_page(
        lookup.scope, include_guilds=getattr(lookup.settings, "public_memory_in_dm", False),
        allowed_guild_ids=getattr(lookup.settings, "allowed_guild_ids", ()),
        channel_ids=filters["channel_ids"], lower=lower, upper=upper, oldest=oldest,
        query=filters["query"], limit=limit + 1,
    )
    chars_limit = min(lookup.MAX_CHARS_PER_CALL, lookup.MAX_CHARS_PER_REQUEST - lookup.returned_chars)
    rows, chars, accepted = [], 0, 0
    for scope, turn in candidates[:limit]:
        size = min(2000, len(turn["content"])) + min(2000, len(turn["reply"]))
        remaining = chars_limit - chars
        if remaining < 2 or (rows and size > remaining):
            break
        pair = _rows(lookup, scope, turn, remaining, filters["query"])
        rows.extend(pair)
        lookup.owner_locators[turn["message_id"]] = scope
        chars += sum(len(row["content"]) for row in pair)
        accepted += 1
    more = accepted < len(candidates)
    cursor = None
    if more and accepted:
        last = int(candidates[accepted - 1][1]["message_id"])
        cursor = secrets.token_urlsafe(18)
        lookup.owner_cursors[cursor] = {
            "filters": filters, "lower": last if oldest else lower,
            "upper": upper if oldest else last,
        }
    lookup.returned_chars += chars
    return {
        "backend": "owner_retained", "status": "partial", "history_completeness": "partial",
        "messages": rows, "sort_order": filters["sort_order"],
        "has_more": more, "next_cursor": cursor,
        "stop_reason": ("page_limit" if cursor else "budget_exhausted") if more
                       else "retained_range_exhausted",
        "range": {
            "before_message_id": str(upper), "after_message_id": str(lower),
            "include_before_reset": False, "contains_before_reset": False,
            "discord_messages_scanned": 0, "retained_exchanges_returned": accepted,
            "channel_ids": list(dict.fromkeys(row["channel_id"] for row in rows)),
            "start_at": filters["start_at"].isoformat() if filters["start_at"] else None,
            "end_at": filters["end_at"].isoformat() if filters["end_at"] else None,
        },
        "notice": load_prompt("owner_history_result.md", section="integration").strip(),
    }
