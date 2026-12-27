import asyncio
import logging
import sqlite3
from contextvars import ContextVar

import discord

from hina_bot.core.channel_context_config import CHANNEL_CONTEXT_SETTINGS
from hina_bot.core.routing import trigger_text

from .audio import message_has_audio
from .forward_context import message_context_text
from .vision import message_has_visual

log = logging.getLogger("hina")

REPLY_CONTEXT = ContextVar("reply_context", default=())
MAX_REPLY_CHAIN_MESSAGES = CHANNEL_CONTEXT_SETTINGS["channel_reply_lookup_depth"].default
_REPLY_LOOKUP_TIMEOUT = 3


def _row(target, bot_id: int, current_author_id: int | None) -> dict | None:
    content = message_context_text(target).strip()
    author = getattr(target, "author", None)
    user_id = getattr(author, "id", None)
    has_visual = message_has_visual(target)
    has_audio = message_has_audio(target)
    if (not content and not has_visual and not has_audio) or author is None or user_id is None:
        return None

    own_bot = user_id == bot_id and getattr(target, "webhook_id", None) is None
    other_bot = bool(getattr(author, "bot", False)) or getattr(target, "webhook_id", None) is not None
    role = "assistant" if own_bot else ("bot" if other_bot else "user")
    created_at = getattr(target, "created_at", None)
    return {
        "message_id": str(getattr(target, "id", "")),
        "user_id": str(user_id),
        "author_user_id": str(user_id),
        "reply_target_user_id": None,
        "direct_trigger": None,
        **({"has_visual": True} if has_visual else {}),
        **({"has_audio": True} if has_audio else {}),
        "name": str(getattr(author, "display_name", getattr(author, "name", "")))[:100],
        "content": content[:4000],
        "truncated": len(content) > 4000,
        "role": role,
        "context_kind": "replied_message",
        "reference_strength": "explicit_reply",
        "provenance_class": (
            "conversation" if own_bot or user_id == current_author_id else "reference_material"
        ),
        "at": created_at.isoformat() if created_at is not None else "",
    }


def _same_channel_reference(reference, channel_id, guild_id):
    return (
        getattr(reference, "type", discord.MessageReferenceType.default)
        == discord.MessageReferenceType.default
        and getattr(reference, "channel_id", None) == channel_id
        and getattr(reference, "guild_id", None) in (None, guild_id)
    )


def message_trigger_kind(message, bot_id, prefixes, *, triggered):
    if not triggered:
        return None
    explicit = bool(getattr(message.author, "bot", False)) or (
        trigger_text(message, bot_id, prefixes=prefixes) is not None
    )
    return "explicit" if explicit else "implicit"


def recent_reply_metadata(message, channel_id, guild_id):
    """Read Discord reply metadata without fetching or guessing an addressee."""
    reference = getattr(message, "reference", None)
    if reference is None or not _same_channel_reference(reference, channel_id, guild_id):
        return {}
    message_id = getattr(reference, "message_id", None)
    if type(message_id) is not int or not 0 < message_id < message.id:
        return {}
    target = getattr(reference, "resolved", None) or getattr(reference, "cached_message", None)
    target_id = None
    if (
        getattr(target, "id", None) == message_id
        and getattr(getattr(target, "channel", None), "id", None) == channel_id
        and getattr(getattr(target, "guild", None), "id", None) == guild_id
    ):
        target_id = getattr(getattr(target, "author", None), "id", None)
    return {"reply_to_message_id": message_id, "reply_target_user_id": target_id}


def _mark_reference_derived(rows):
    references = []
    for row in rows:
        if row["provenance_class"] == "reference_material":
            references.append(row)
        elif row["role"] == "assistant" and references:
            sources = references[-2:]
            row.update(
                provenance_class="reference_derived",
                reference_source_ids=[source["message_id"] for source in sources],
                reference_source_author_ids=[source["author_user_id"] for source in sources],
            )


async def collect_reply_context(
    message,
    bot_id: int,
    *,
    allowed_author_id: int | set[int] | tuple[int, ...] | None = None,
    store=None,
    scope=None,
    fetched_messages: dict | None = None,
    excluded_ids: set[str] | None = None,
    lookup_depth: int = MAX_REPLY_CHAIN_MESSAGES,
) -> list[dict]:
    """Follow the current reply backwards through live messages in the same Discord channel."""
    reference = getattr(message, "reference", None)
    if reference is None:
        return []

    channel = message.channel
    channel_id = channel.id
    guild = getattr(message, "guild", None)
    guild_id = getattr(guild, "id", None)
    if not _same_channel_reference(reference, channel_id, guild_id):
        return []
    author = getattr(message, "author", None)
    author_id = getattr(author, "id", None)
    if scope is not None and (guild_id, channel_id, author_id) != (
        scope.guild_id, scope.channel_id, scope.user_id,
    ):
        return []
    permissions_for = getattr(channel, "permissions_for", None)
    if guild_id is not None and callable(permissions_for):
        permissions = permissions_for(author)
        if not (permissions.view_channel and permissions.read_message_history):
            message_id = getattr(reference, "message_id", None)
            if excluded_ids is not None and message_id is not None:
                excluded_ids.add(str(message_id))
            return []

    if scope is None:
        store = None

    allowed_ids = {allowed_author_id} if isinstance(allowed_author_id, int) else allowed_author_id
    fetch = getattr(channel, "fetch_message", None)
    seen = {message.id}
    rows = []
    target = message
    source_turn_id = None
    try:
        cutoff = store.latest_conversation_reset_cutoff() if store is not None else 0
    except sqlite3.Error as exc:
        log.warning("Reply chain reset lookup failed (%s)", type(exc).__name__)
        store = None
        cutoff = 0

    try:
        async with asyncio.timeout(_REPLY_LOOKUP_TIMEOUT):
            for depth in range(max(1, lookup_depth) if store is not None else 1):
                origin_author = None
                reference = getattr(target, "reference", None)
                if reference is not None:
                    if not _same_channel_reference(reference, channel_id, guild_id):
                        break
                    message_id = getattr(reference, "message_id", None)
                elif rows[-1]["role"] == "assistant":
                    origin = store.assistant_delivery_origin(scope, target.id)
                    if origin is None:
                        break
                    message_id, origin_author, deliveries = origin
                    if excluded_ids is not None:
                        excluded_ids.update(deliveries)
                else:
                    break

                if (
                    type(message_id) is not int
                    or not 0 < message_id < target.id
                    or message_id in seen
                ):
                    break
                seen.add(message_id)
                if excluded_ids is not None:
                    excluded_ids.add(str(message_id))
                # An explicitly selected pre-reset message remains a direct reply.
                # The reset cutoff still terminates automatic traversal past it.
                if depth and message_id <= cutoff:
                    break

                target = (
                    await fetch(message_id) if callable(fetch)
                    else getattr(reference, "resolved", None)
                )
                target_author = getattr(getattr(target, "author", None), "id", None)
                if (
                    getattr(target, "id", None) != message_id
                    or getattr(getattr(target, "channel", None), "id", None) != channel_id
                    or getattr(getattr(target, "guild", guild), "id", None) != guild_id
                    or (origin_author is not None and target_author != origin_author)
                    or (allowed_ids is not None and target_author not in allowed_ids)
                    or (scope is not None and guild_id is None and target_author not in {
                        author_id, bot_id,
                    })
                ):
                    break
                row = _row(target, bot_id, author_id)
                if row is None:
                    break
                if depth:
                    if origin_author is not None:
                        row.update(
                            context_kind="reply_origin_request",
                            reference_strength="prior_user_request",
                            provenance_class="conversation",
                        )
                    else:
                        row.update(
                            context_kind="reply_origin_source",
                            reference_strength="prior_explicit_reply",
                            audio_explicit_reference=bool(row.get("has_audio")),
                        )
                    if source_turn_id is not None:
                        row["source_turn_message_id"] = source_turn_id
                if depth:
                    rows[-1]["reply_to_message_id"] = str(message_id)
                    rows[-1]["reply_target_user_id"] = str(target_author)
                if row["role"] == "assistant":
                    source_turn_id = row["message_id"]
                rows.append(row)
                if fetched_messages is not None:
                    fetched_messages[row["message_id"]] = target
                if message_id <= cutoff:
                    break
    except (discord.HTTPException, sqlite3.Error, TimeoutError) as exc:
        log.warning("Reply context lookup failed (%s)", type(exc).__name__)

    rows.reverse()
    _mark_reference_derived(rows)
    return rows
