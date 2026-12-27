"""Exact aggregate of eligible retained owner exchanges, not Discord-wide statistics."""

from datetime import datetime

from hina_bot.ai.local_tools import LocalToolError
from hina_bot.ai.prompts import load_prompt

from .owner_history_lookup import _boundary

GROUPS = ("none", "day", "guild", "channel", "day_guild", "day_channel")
_FIELDS = ("exchange_count", "user_message_count", "assistant_message_count", "occurrence_count")


def count_owner_history(lookup, args, *, max_groups):
    if (set(args) - {"mode", "start_at", "end_at", "query", "channel_ids",
                     "group_by", "include_before_reset"}
            or not {"start_at", "end_at"} <= set(args)
            or args.get("include_before_reset", False) is not False):
        raise LocalToolError("invalid_arguments")
    start, end = lookup._timestamp(args["start_at"]), lookup._timestamp(args["end_at"])
    query, group_by = args.get("query", ""), args.get("group_by", "none")
    if (start is None or end is None or start >= end or not isinstance(query, str)
            or len(query) > 200 or group_by not in GROUPS
            or ("channel_ids" in args and args["channel_ids"] is None)):
        raise LocalToolError("invalid_arguments")
    if lookup.scope.guild_id is not None:
        raise LocalToolError("unsupported_scope")
    lookup._visibility(lookup.message.channel)
    if lookup.store.memory_mode(lookup.scope) not in {"normal", "read_only"}:
        raise LocalToolError("permission_denied")
    channels = lookup._ids(args.get("channel_ids"))
    query = query.casefold()
    cutoff = lookup.store.latest_conversation_reset_cutoff()
    lower, upper = max(0, cutoff, _boundary(start) - 1), min(lookup.message.id, _boundary(end))
    tz = datetime.fromisoformat(args["start_at"]).tzinfo
    offset = int(datetime.fromisoformat(args["start_at"]).utcoffset().total_seconds())
    records = lookup.store.dm_owner_history_counts(
        lookup.scope, include_guilds=getattr(lookup.settings, "public_memory_in_dm", False),
        allowed_guild_ids=getattr(lookup.settings, "allowed_guild_ids", ()),
        channel_ids=channels, lower=lower, upper=upper, query=query,
        group_by=group_by, offset_seconds=offset,
    )
    totals = dict.fromkeys(_FIELDS, 0)
    groups = {}
    for source, row in records:
        for field in _FIELDS:
            totals[field] += row[field]
        if group_by != "none":
            key = (
                row["day"],
                str(source.guild_id or "") if source is not None else "",
                str(source.channel_id) if source is not None and "channel" in group_by else "",
            )
            groups[key] = groups.get(key, dict.fromkeys(_FIELDS, 0))
            for field in _FIELDS:
                groups[key][field] += row[field]

    def counts(values):
        return {
            **values, "message_count": values["user_message_count"] + values["assistant_message_count"],
            "occurrence_count": values["occurrence_count"] if query else None,
        }

    reset_clipped = cutoff >= _boundary(start)
    end_clipped = _boundary(end) > lookup.message.id
    complete = not reset_clipped and not end_clipped
    return {
        "backend": "owner_retained", "status": "partial", "history_completeness": "partial",
        "complete": complete, "groups_complete": complete and len(groups) <= max_groups,
        "stop_reason": "range_clipped" if not complete else "retained_range_exhausted",
        **counts(totals),
        "group_by": group_by, "day_timezone": str(tz),
        "groups": [
            {**({"day": day} if day else {}),
             **({"guild_id": guild or None} if "guild" in group_by or "channel" in group_by else {}),
             **({"channel_id": channel} if channel else {}), **counts(values)}
            for (day, guild, channel), values in sorted(groups.items())[:max_groups]
        ],
        "range": {
            "start_at": args["start_at"], "end_at": args["end_at"],
            "channel_ids": list(map(str, channels)) if channels else None,
            "after_message_id": str(lower), "before_message_id": str(upper),
            "include_before_reset": False, "reset_clipped": reset_clipped,
            "end_clipped": end_clipped,
        },
        "contains_before_reset": False,
        "exactness": "retained_eligible_exchanges_nonoverlapping_casefolded_substring",
        "notice": load_prompt("owner_history_count_result.md", section="integration").strip(),
    }
