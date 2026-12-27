"""Regression coverage: a Discord Forward is one message before a separate follow-up.

The original author's identity is not included in Discord's MessageSnapshot. We only
use the forwarded text as attributed reference material, never as a live DM exchange.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from hina_bot.ai.egress_policy import filter_channel_context
from hina_bot.ai.vision import CURRENT_VISUAL_INPUTS
from hina_bot.core.config import Settings
from hina_bot.core.routing import Scope, trigger_text
from hina_bot.core.store import Store
from hina_bot.discord.chatlog_capture import set_capture_mode_override
from hina_bot.discord.forward_context import message_context_text, message_turn_text
from hina_bot.discord.reply_context import collect_reply_context
from hina_bot.discord.vision import (
    VisionFetchCache,
    VisionLimits,
    VisualContextRef,
    collect_visual_inputs,
    memory_visuals_for_turn,
    message_has_visual,
    rank_visual_context_refs,
)
from hina_bot.discord.web_bot import HinaClient

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 16
FORWARD_TEXT = "(네 옷자락을 손가락으로 꼭 쥐며) ...계속 있어 줄게."


def forwarded_message(message_id=71, *, content="", timestamp=None, snapshots=None):
    return NS(
        id=message_id,
        content=content,
        message_snapshots=[NS(content=FORWARD_TEXT)] if snapshots is None else snapshots,
        created_at=timestamp or datetime.now(UTC),
        author=NS(id=100, bot=False, display_name="danger", name="danger"),
        webhook_id=None,
        guild=NS(id=1, name="test-guild"),
        channel=NS(id=10, name="bug-report"),
        mentions=[],
        attachments=[],
        stickers=[],
        reference=NS(
            type=discord.MessageReferenceType.forward, channel_id=42, message_id=41,
        ),
    )


def image_attachment(name="forward.png"):
    return NS(
        content_type="image/png", filename=name, size=len(PNG),
        url=f"https://cdn.discordapp.com/attachments/42/123/{name}",
        read=AsyncMock(return_value=PNG),
    )


def image_snapshot(*, content="", attachment=None):
    return NS(
        content=content, attachments=[attachment or image_attachment()], embeds=[], stickers=[],
    )


@pytest.mark.asyncio
async def test_real_discord_snapshot_collects_all_supported_visual_sources():
    cdn = AsyncMock(return_value=PNG)
    attachment_url = "https://cdn.discordapp.com/attachments/42/123/forward.png"
    embed_url = "https://media.discordapp.net/external/test.png"
    snapshot = discord.MessageSnapshot(
        state=NS(http=NS(get_from_cdn=cdn)),
        data={
            "type": 0,
            "content": "<:test:123>",
            "timestamp": "2026-12-26T00:00:00+00:00",
            "edited_timestamp": None,
            "attachments": [{
                "id": "123", "filename": "forward.png", "size": len(PNG),
                "url": attachment_url, "proxy_url": attachment_url, "content_type": "image/png",
            }],
            "embeds": [{"type": "image", "image": {
                "url": "https://example.org/test.png", "proxy_url": embed_url,
            }}],
            "sticker_items": [{"id": "456", "name": "test sticker", "format_type": 1}],
        },
    )
    message = forwarded_message(snapshots=[snapshot])
    assert message_has_visual(message)
    cdn.assert_not_awaited()
    downloader = AsyncMock(return_value=PNG)
    embed_downloader = AsyncMock(return_value=PNG)
    visuals = await collect_visual_inputs(
        message, downloader=downloader, embed_downloader=embed_downloader,
    )
    assert [v.source for v in visuals] == ["attachment", "emoji", "sticker", "embed"]
    assert all(v.forwarded and v.context_kind == "current_message" for v in visuals)
    assert all(v.message_id == "71" and v.author_user_id == "100" for v in visuals)
    assert all("원 작성자 확인 불가" in v.label(1) and "전달자 danger" in v.label(1)
               for v in visuals)
    assert all(v.input_url() == v.data_url() for v in visuals)
    assert all("[Discord 전달 메시지" in v.message_content for v in visuals)
    cdn.assert_awaited_once_with(attachment_url)
    embed_downloader.assert_awaited_once_with(embed_url)
    assert downloader.await_count == 2
    assert memory_visuals_for_turn(visuals, user_id=100, message_id=71) == []


@pytest.mark.asyncio
async def test_forward_uses_shared_quotas_and_excludes_only_forwarded_photos_from_memory():
    own = image_attachment("own.png")
    forwarded = image_attachment("forward.png")
    extra = image_attachment("over-quota.png")
    message = forwarded_message(snapshots=[
        image_snapshot(attachment=forwarded), image_snapshot(attachment=extra),
    ])
    message.attachments = [own]
    visuals = await collect_visual_inputs(
        message, limits=VisionLimits(attachments=2, max_total_bytes=2 * len(PNG)),
    )
    assert [(v.name, v.forwarded) for v in visuals] == [
        ("own.png", False), ("forward.png", True),
    ]
    assert len(memory_visuals_for_turn(visuals, user_id=100, message_id=71)) == 1
    extra.read.assert_not_awaited()


@pytest.mark.asyncio
async def test_forward_emoji_only_is_not_downloaded_in_passive_context():
    old = forwarded_message(snapshots=[NS(content="<:test:123>")])
    assert message_has_visual(old)
    assert not message_has_visual(old, include_inline_emojis=False)
    current = NS(id=72, content="히나야", channel=NS(id=10), attachments=[], stickers=[])
    downloader = AsyncMock(return_value=PNG)
    visuals = await collect_visual_inputs(
        current, context_refs=[VisualContextRef("71", "speaker_related")],
        fetched_messages={"71": old}, downloader=downloader,
    )
    assert visuals == []
    downloader.assert_not_awaited()


@pytest.mark.asyncio
async def test_forward_visual_cache_preserves_forward_label_and_relabels_context():
    attachment = image_attachment()
    target = forwarded_message(snapshots=[image_snapshot(attachment=attachment)])
    channel = NS(id=10, fetch_message=AsyncMock(return_value=target))
    current = NS(id=72, content="히나야", channel=channel, attachments=[], stickers=[])
    cache = VisionFetchCache()
    first = await collect_visual_inputs(
        current, context_refs=[VisualContextRef("71", "speaker_thread", "same_speaker")],
        cache=cache,
    )
    second = await collect_visual_inputs(
        current, context_refs=[VisualContextRef("71", "reply_origin_source", "prior_explicit_reply")],
        cache=cache,
    )
    assert first[0].forwarded and second[0].forwarded
    assert second[0].context_kind == "reply_origin_source"
    assert second[0].reference_strength == "prior_explicit_reply"
    channel.fetch_message.assert_awaited_once_with(71)
    attachment.read.assert_awaited_once()


def test_forward_projection_preserves_source_boundary_and_ordinary_content():
    message = forwarded_message()
    context = message_context_text(message)
    assert FORWARD_TEXT in context
    assert context.startswith("[Discord 전달 메시지")
    assert "원 작성자 확인 불가" in context
    assert message.content == ""  # The source message itself remains untouched.

    mixed = forwarded_message(content="여기 봐줘")
    assert message_context_text(mixed).startswith("여기 봐줘\n\n[Discord 전달 메시지")
    ordinary = NS(content="일반 메시지")
    assert message_context_text(ordinary) == "일반 메시지"
    empty = NS(content="", message_snapshots=[NS(content="")])
    assert message_context_text(empty) == ""


@pytest.fixture
async def client():
    store = Store.create(":memory:")
    bot = HinaClient(
        Settings(
            discord_token="test",
            openai_api_key="test",
            external_context_policy="full",
            cooldown=0,
        ),
        store=store,
        llm=NS(close=AsyncMock()),
    )
    bot._connection.user = NS(id=99, display_name="히나")
    try:
        yield bot, store
    finally:
        await bot.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("image_only", [False, True])
async def test_forward_only_previous_message_is_available_to_followup_in_full_mode(client, image_only):
    bot, store = client
    forwarded = forwarded_message(
        message_id=71, snapshots=[image_snapshot()] if image_only else None,
    )
    channel = NS(id=10, name="bug-report", fetch_message=AsyncMock(return_value=forwarded))
    forwarded.channel = channel
    followup = NS(id=72, content="히나 오류 낫어요", channel=channel)

    # First message is forwarded without a call prefix; the next message calls Hina.
    await bot.on_message(forwarded)
    scope = Scope(1, 10, 100)
    rows = bot.recent.context(scope, followup.id)

    assert store.chat_log_enabled(scope)
    assert len(rows) == 1
    assert rows[0]["message_id"] == 71
    assert rows[0]["context_kind"] == "speaker_related"
    assert rows[0]["direct_trigger"] is False
    if image_only:
        assert rows[0]["content"] == "" and rows[0]["has_visual"] is True
        visuals = await collect_visual_inputs(followup, context_refs=rank_visual_context_refs(rows))
        assert [(v.message_id, v.forwarded) for v in visuals] == [("71", True)]
        channel.fetch_message.assert_awaited_once_with(71)
    else:
        assert FORWARD_TEXT in rows[0]["content"]
    assert len(filter_channel_context(rows, scope.user_id, "full")) == 1
    assert filter_channel_context(rows, scope.user_id, "bot_interactions_only") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("image_only", [False, True])
async def test_forward_only_message_is_excluded_by_direct_capture(client, image_only):
    bot, store = client
    set_capture_mode_override(store, "global", "direct")
    await bot.on_message(forwarded_message(snapshots=[image_snapshot()] if image_only else None))
    assert bot.recent.context(Scope(1, 10, 100), 72) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("image_only", [False, True])
async def test_forward_only_message_hydrates_after_restart(client, image_only):
    bot, _ = client
    old = forwarded_message(
        timestamp=datetime.now(UTC) - timedelta(seconds=20),
        snapshots=[image_snapshot()] if image_only else None,
    )
    class Channel:
        id = 10
        name = "bug-report"

        def history(self, **kwargs):
            async def rows():
                yield old
            return rows()

    current = NS(id=72, created_at=datetime.now(UTC), channel=Channel())
    scope = Scope(1, 10, 100)

    assert bot.recent.needs_hydration(scope)
    await bot.hydrate_recent_history(current, scope)

    rows = bot.recent.context(scope, current.id)
    assert len(rows) == 1
    assert rows[0]["context_kind"] == "speaker_related"
    if image_only:
        assert rows[0]["content"] == "" and rows[0]["has_visual"] is True
    else:
        assert FORWARD_TEXT in rows[0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("image_only", [False, True])
async def test_explicit_reply_to_forward_uses_snapshot_instead_of_empty_content(image_only):
    original = forwarded_message(message_id=71, snapshots=[image_snapshot()] if image_only else None)
    reference = NS(id=10)
    original.channel = reference
    reply = NS(
        id=72,
        guild=original.guild,
        channel=reference,
        reference=NS(channel_id=10, message_id=71, resolved=original),
    )

    rows = await collect_reply_context(reply, bot_id=99)
    assert len(rows) == 1
    assert rows[0]["context_kind"] == "replied_message"
    assert rows[0]["author_user_id"] == "100"
    if image_only:
        assert rows[0]["content"] == "" and rows[0]["has_visual"] is True
        visuals = await collect_visual_inputs(
            reply, context_refs=rank_visual_context_refs(rows), fetched_messages={"71": original},
        )
        assert [(v.message_id, v.context_kind, v.forwarded) for v in visuals] == [
            ("71", "replied_message", True),
        ]
    else:
        assert FORWARD_TEXT in rows[0]["content"]


def test_forward_snapshot_is_used_only_after_call_routing():
    forward = forwarded_message()
    # Forwarded text (including its own possible bot mentions) is not a trigger.
    assert trigger_text(forward, 99) is None
    forward.guild = None  # DM_ALWAYS_REPLY does not apply to guild messages.
    assert trigger_text(forward, 99, dm_always_reply=True) == ""
    assert message_turn_text(forward, "") == message_context_text(forward)
    assert FORWARD_TEXT in message_turn_text(forward, "")
    assert forward.content == ""

    forward.content = "히나야"  # A bare prefix is intentionally omitted from LLM text.
    assert message_turn_text(forward, trigger_text(forward, 99)) == message_context_text(
        forwarded_message()
    )
    forward.content = "히나야 이거 봐"
    assert message_turn_text(forward, trigger_text(forward, 99)).startswith(
        "히나야 이거 봐\n\n[Discord 전달 메시지"
    )
    plain = NS(content="", message_snapshots=[])
    assert message_turn_text(plain, "") == ""
    assert message_turn_text(plain, "히나야") == "히나야"


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot_mode", ["text", "image", "mixed"])
@pytest.mark.parametrize(
    ("content", "dm_always_reply", "guild"),
    [
        ("", True, False), ("히나야", False, False), ("히나야 이거 봐", False, False),
        ("", False, True), ("히나야 이거 봐", False, True),
    ],
)
async def test_forward_in_current_turn_reaches_llm_instead_of_fixed_reply(
    content, dm_always_reply, guild, snapshot_mode,
):
    observed_visuals = []

    async def answer(*args, **kwargs):
        observed_visuals.extend(CURRENT_VISUAL_INPUTS.get())
        return "전달된 내용 확인했어."

    llm = NS(
        answer=AsyncMock(side_effect=answer),
        summarize=AsyncMock(),
        extract_structured_memory=AsyncMock(),
        summarize_shared=AsyncMock(),
        close=AsyncMock(),
    )
    store = Store.create(":memory:")
    store.set_memory_mode_override("global", "off")
    bot = HinaClient(
        Settings(
            discord_token="test",
            openai_api_key="test",
            dm_always_reply=dm_always_reply,
            always_reply_channel_ids=frozenset({10}) if guild and not content else frozenset(),
            cooldown=0,
        ),
        store=store,
        llm=llm,
    )
    bot._connection.user = NS(id=99, display_name="히나")
    bot.emoji_registry.catalog = AsyncMock(return_value=[])
    channel = MagicMock()
    channel.id = 10
    channel.send = AsyncMock(return_value=NS(id=1000, created_at=None))
    channel.fetch_message = AsyncMock()
    channel.typing.return_value.__aenter__ = AsyncMock(return_value=None)
    channel.typing.return_value.__aexit__ = AsyncMock(return_value=None)
    snapshot = (
        None if snapshot_mode == "text" else image_snapshot(
            content=FORWARD_TEXT if snapshot_mode == "mixed" else "",
        )
    )
    message = forwarded_message(content=content, snapshots=[snapshot] if snapshot else None)
    if not guild:
        message.guild = None
    else:
        message.guild.default_role = NS()
        channel.name = "bug-report"
    message.channel = channel
    message.author.guild_permissions = NS(manage_guild=False)

    try:
        await bot.on_message(message)
        llm.answer.assert_awaited_once()
        model_text = llm.answer.await_args.args[3]
        if snapshot_mode == "image":
            assert model_text == ("히나야 이거 봐" if content == "히나야 이거 봐" else "")
        else:
            assert FORWARD_TEXT in model_text
            assert "[Discord 전달 메시지 (Forward; 원 작성자 확인 불가)]" in model_text
            assert model_text.count(FORWARD_TEXT) == 1
            if content == "히나야 이거 봐":
                assert model_text.startswith(content + "\n\n")
            else:
                assert model_text.startswith("[Discord 전달 메시지")
        if snapshot_mode == "text":
            assert observed_visuals == []
        else:
            assert len(observed_visuals) == 1
            assert observed_visuals[0].forwarded
            assert observed_visuals[0].data == PNG
        channel.fetch_message.assert_not_awaited()
        channel.send.assert_awaited()
        assert channel.send.await_args.args[0] == "전달된 내용 확인했어."
        assert message.content == content
    finally:
        await bot.close()
