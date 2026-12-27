import logging
import re
from contextvars import ContextVar
from datetime import timedelta

import discord

from hina_bot.core.channel_context_config import CHANNEL_CONTEXT_SETTINGS
from hina_bot.core.routing import trigger_text

from .forward_context import message_context_text
from .vision import message_has_visual

log = logging.getLogger("hina")
TARGET_CONTEXT = ContextVar("target_context", default=())
TARGET_PROFILE_QUERY = re.compile(
    r"(?:누구(?:야|지|인지)?|누군지|어떤\s*(?:사람|애|분|유저)|어떤\s*(?:거|것)\s*같|"
    r"(?:어떻게|뭐라고)\s*생각|성격|인상|평가|평판)",
    re.IGNORECASE,
)
TARGET_HISTORY_QUERY = re.compile(
    r"(?:채팅|대화|메시지|발언|기록|로그).{0,18}(?:읽|봐|보자|훑|분석|요약|찾|확인|살펴)|"
    r"(?:읽|훑|분석|요약|살펴|확인).{0,18}(?:채팅|대화|메시지|발언|기록|로그)",
    re.IGNORECASE,
)
TARGET_RECENT_QUERY = re.compile(
    r"(?:아까|방금|최근).{0,18}(?:뭐|무슨|어떤)?\s*(?:말|얘기|메시지|발언).{0,12}(?:했|하|해|였)|"
    r"(?:뭐라고|무슨\s*말(?:을)?).{0,12}(?:했|하|해)(?:어|지|니|나|는지)?",
    re.IGNORECASE,
)

def _retrieval_limits(mode, settings=None):
    keys = {
        "history": f"channel_target_{mode}_lookup_messages",
        "days": f"channel_target_{mode}_lookup_days",
        "messages": f"channel_target_{mode}_context_max_messages",
        "chars": f"channel_target_{mode}_context_max_chars",
    }
    return {
        name: getattr(settings, key) if settings is not None else CHANNEL_CONTEXT_SETTINGS[key].default
        for name, key in keys.items()
    }



def direct_history_trigger(
    message, bot_id, *, dm_always_reply=False, call_prefixes=('히나야',),
    always_reply_channel_ids=frozenset(),
):
    """Use the same routing evidence for preflight and on-demand history retrieval."""
    return trigger_text(
        message, bot_id, dm_always_reply, call_prefixes, always_reply_channel_ids,
    ) is not None


def retrieval_mode(text: str) -> str | None:
    """Choose request-scoped lookup depth; a bare mention is never sufficient."""
    if TARGET_PROFILE_QUERY.search(text) or TARGET_HISTORY_QUERY.search(text):
        return "deep"
    if TARGET_RECENT_QUERY.search(text):
        return "basic"
    return None


def targets(message, bot_id):
    rows, seen = [], set()
    for user in getattr(message, "mentions", ()):
        uid = getattr(user, "id", None)
        if uid is None or uid in seen or uid in {bot_id, message.author.id} or getattr(user, "bot", False):
            continue
        seen.add(uid)
        rows.append({
            "user_id": int(uid),
            "name": getattr(user, "display_name", getattr(user, "name", ""))[:100],
        })
        if len(rows) == 2:
            return rows
    return rows


async def collect(
    message,
    bot_id,
    text,
    *,
    visibility_mode: str = "all",
    call_prefixes: tuple[str, ...] = ("히나야",),
    always_reply_channel_ids: frozenset[int] = frozenset(),
    settings=None,
):
    if visibility_mode not in {"all", "direct", "off"}:
        raise ValueError("visibility_mode must be all, direct, or off")
    mode = retrieval_mode(text)
    if visibility_mode == "off" or getattr(message, "guild", None) is None or mode is None:
        return []
    selected = targets(message, bot_id)
    if not selected or not hasattr(message.channel, "history"):
        return []
    if hasattr(message.channel, "permissions_for"):
        p = message.channel.permissions_for(message.author)
        if not (getattr(p, "view_channel", True) and getattr(p, "read_message_history", True)):
            return []

    limits = _retrieval_limits(mode, settings)
    if not limits["messages"] or not limits["chars"]:
        return []
    chosen = {row["user_id"]: row for row in selected}
    found = {row["user_id"]: [] for row in selected}
    sizes = {row["user_id"]: 0 for row in selected}
    after = message.created_at - timedelta(days=limits["days"])
    try:
        async for old in message.channel.history(
            limit=limits["history"],
            before=message,
            after=after,
            oldest_first=False,
        ):
            uid = getattr(getattr(old, "author", None), "id", None)
            if uid not in chosen or getattr(old, "webhook_id", None) is not None:
                continue
            direct_trigger = direct_history_trigger(
                old,
                bot_id,
                call_prefixes=call_prefixes,
                always_reply_channel_ids=always_reply_channel_ids,
            )
            if visibility_mode == "direct" and not direct_trigger:
                continue
            text_value = message_context_text(old).strip()
            has_visual = message_has_visual(old)
            if ((not text_value and not has_visual)
                    or len(found[uid]) >= limits["messages"]
                    or sizes[uid] >= limits["chars"]):
                continue
            remaining = limits["chars"] - sizes[uid]
            truncated = len(text_value) > remaining
            text_value = text_value[:remaining]
            sizes[uid] += len(text_value)
            found[uid].append({
                "message_id": str(getattr(old, "id", "")),
                "at": old.created_at.isoformat() if getattr(old, "created_at", None) else "",
                "content": text_value,
                **({"truncated": True} if truncated else {}),
                "direct_trigger": direct_trigger,
                **({"has_visual": True} if has_visual else {}),
            })
            if all(len(found[x]) >= limits["messages"]
                   or sizes[x] >= limits["chars"] for x in chosen):
                break
    except discord.HTTPException as exc:
        log.warning("Target context lookup failed (%s)", type(exc).__name__)
        return []

    return [{
        "user_id": str(row["user_id"]),
        "name": row["name"],
        "channel_id": str(getattr(message.channel, "id", "")),
        "retrieval_mode": mode,
        "explicit_history_request": bool(TARGET_HISTORY_QUERY.search(text)),
        "sampled_messages": list(reversed(found[row["user_id"]])),
    } for row in selected if found[row["user_id"]]]
