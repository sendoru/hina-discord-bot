"""Build bounded structural metadata for the current Discord message."""

from __future__ import annotations

_MAX_MENTIONS = 12


def _identity(user, bot_id: int, *, include_name: bool = True) -> dict:
    user_id = str(getattr(user, "id", "") or "")
    is_self = user_id == str(bot_id)
    return {
        "user_id": user_id,
        "name": (
            str(getattr(user, "display_name", getattr(user, "name", "")) or "")[:100]
            if include_name or is_self
            else ""
        ),
        "is_bot": bool(getattr(user, "bot", False)),
        "is_self": is_self,
    }


def build_interaction_context(
    message,
    bot_id: int,
    replied=(),
    *,
    include_mention_names: bool = True,
    trigger_kind: str | None = None,
) -> dict:
    """Return only Discord-known structure; semantic roles stay model-owned."""
    author = getattr(message, "author", None)
    mentions = []
    seen = set()
    for user in getattr(message, "mentions", ()) or ():
        user_id = str(getattr(user, "id", "") or "")
        if not user_id or user_id in seen:
            continue
        seen.add(user_id)
        mentions.append(
            _identity(user, bot_id, include_name=include_mention_names)
        )
        if len(mentions) >= _MAX_MENTIONS:
            break

    self_identity = next(
        (dict(item) for item in mentions if item["is_self"]),
        {
            "user_id": str(bot_id),
            "name": "",
            "is_bot": True,
            "is_self": True,
        },
    )

    reply_target = None
    for row in replied or ():
        user_id = str(row.get("author_user_id") or row.get("user_id") or "")
        if not user_id:
            continue
        reply_target = {
            "user_id": user_id,
            "name": str(row.get("name") or "")[:100],
            "role": str(row.get("role") or "user"),
            "is_self": user_id == str(bot_id),
        }
        break

    context = {
        "speaker": _identity(author, bot_id) if author is not None else None,
        "self": self_identity,
        "mentions": mentions,
        "reply_target": reply_target,
    }
    if trigger_kind is not None:
        context["trigger_kind"] = trigger_kind

    # Guild messages (including threads) carry their live channel name. Do not
    # derive a channel label from a DM recipient or an unavailable channel.
    if getattr(message, "guild", None) is not None:
        channel_name = getattr(getattr(message, "channel", None), "name", None)
        if isinstance(channel_name, str) and channel_name.strip():
            context["channel_name"] = channel_name[:100]
    return context


__all__ = ["build_interaction_context"]
