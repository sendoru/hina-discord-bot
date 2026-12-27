import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from hina_bot.core.config import Settings
from hina_bot.core.routing import Scope
from hina_bot.core.store import Store
from hina_bot.discord.reply_context import REPLY_CONTEXT
from hina_bot.discord.target_context import TARGET_CONTEXT
from hina_bot.discord.target_recent import TargetAwareRecentMessages
from hina_bot.discord.web_bot import HinaClient


class ContextBudgetTests(unittest.TestCase):
    def setUp(self):
        self.store = Store.create(":memory:")

    def tearDown(self):
        self.store.close()

    def test_cross_user_hina_replies_remain_available_with_target_metadata(self):
        recent = TargetAwareRecentMessages(limit=40, budget=6000, store=self.store)
        user_a = Scope(1, 10, 100)
        user_b = Scope(1, 10, 200)

        recent.add(user_a, 1, "A", "히나야 A의 질문", direct_trigger=True)
        recent.add(
            user_a, 2, "히나", "A에게 한 답변", role="assistant",
            author_user_id=99, reply_target_user_id=100,
            capture_turn_provenance=True,
        )
        recent.add(user_b, 3, "B", "히나야 B의 질문", direct_trigger=True)
        recent.add(
            user_b, 4, "히나", "B에게 한 답변", role="assistant",
            author_user_id=99, reply_target_user_id=200,
            capture_turn_provenance=True,
        )

        rows = recent.context(user_b, 99)
        self.assertEqual(
            [row["content"] for row in rows],
            ["히나야 A의 질문", "A에게 한 답변", "히나야 B의 질문", "B에게 한 답변"],
        )
        answer_to_a = next(row for row in rows if row["content"] == "A에게 한 답변")
        self.assertEqual(answer_to_a["reply_target_user_id"], "100")
        self.assertEqual(answer_to_a["context_kind"], "channel_ambient")

    def test_busy_channel_keeps_same_speaker_thread_and_some_ambient_chat(self):
        recent = TargetAwareRecentMessages(limit=40, budget=6000, store=self.store)
        speaker = Scope(1, 10, 200)
        other = Scope(1, 10, 300)

        recent.add(speaker, 1, "B", "히나야 메이드복 입은 거 보고 싶어", direct_trigger=True)
        recent.add(
            speaker, 2, "히나", "그런 옷을 입어 달라는 건 좀 곤란해.", role="assistant",
            author_user_id=99, reply_target_user_id=200,
            capture_turn_provenance=True,
        )
        recent.add(speaker, 3, "B", "장난 아닌데", reply_to_message_id=2)
        recent.add(
            speaker, 4, "히나", "그래도 지금은 싫어.", role="assistant",
            author_user_id=99, reply_target_user_id=200,
            capture_turn_provenance=True,
        )
        for message_id in range(5, 21):
            recent.add(other, message_id, "다른 사람", f"끼어든 짧은 채팅 {message_id}")

        rows = recent.context(speaker, 99)
        contents = [row["content"] for row in rows]
        kinds = [row.get("context_kind") for row in rows]

        self.assertIn("히나야 메이드복 입은 거 보고 싶어", contents)
        self.assertIn("장난 아닌데", contents)
        self.assertIn("그래도 지금은 싫어.", contents)
        self.assertIn("speaker_thread", kinds)
        self.assertIn("channel_ambient", kinds)
        self.assertLessEqual(len(rows), 18)

    def test_busy_channel_caps_ambient_text_without_clipping_speaker_thread(self):
        recent = TargetAwareRecentMessages(limit=40, budget=6000, store=self.store)
        speaker = Scope(1, 10, 200)
        other = Scope(1, 10, 300)

        recent.add(speaker, 100, "B", "S" * 2500, direct_trigger=True)
        for message_id in range(101, 107):
            recent.add(other, message_id, "다른 사람", "A" * 1000)

        rows = recent.context(speaker, 999)
        speaker_chars = sum(
            len(row["content"])
            for row in rows
            if row.get("context_kind") == "speaker_thread"
        )
        ambient_chars = sum(
            len(row["content"])
            for row in rows
            if row.get("context_kind") == "channel_ambient"
        )

        self.assertEqual(speaker_chars, 2500)
        self.assertLessEqual(ambient_chars, 2000)
        self.assertGreater(ambient_chars, 0)
        self.assertLessEqual(sum(len(row["content"]) for row in rows), 6000)

    def test_long_hina_reply_does_not_crowd_out_its_own_trigger(self):
        recent = TargetAwareRecentMessages(limit=40, budget=6000, store=self.store)
        speaker = Scope(1, 10, 200)
        other = Scope(1, 10, 300)
        recent.add(speaker, 99, "B", "히나야 아까 행사 얘기", direct_trigger=True)
        recent.add(
            speaker, 100, "히나", "A" * 3000, role="assistant",
            author_user_id=99, reply_target_user_id=200, reply_to_message_id=99,
        )
        for message_id in range(101, 112):
            recent.add(other, message_id, "다른 사람", "A" * 1000)
        for message_id in range(112, 122):
            recent.add(speaker, message_id, "B", "B" * 1000, reply_target_user_id=300)

        rows = recent.context(speaker, 999)
        assert [row["message_id"] for row in rows if row["context_kind"] == "speaker_thread"] == [99, 100]
        assert any(row["context_kind"] == "channel_ambient" for row in rows)
        assert any(row["context_kind"] == "speaker_related" for row in rows)
        assert sum(len(row["content"]) for row in rows) <= 6000

    def test_cross_user_assistant_tone_remains_attributed_in_busy_context(self):
        recent = TargetAwareRecentMessages(limit=40, budget=6000, store=self.store)
        user_a = Scope(1, 10, 100)
        user_b = Scope(1, 10, 200)
        other = Scope(1, 10, 300)

        recent.add(user_b, 1, "B", "내 얘기는 기억해 줘")
        recent.add(
            user_b, 2, "히나", "응, 그 얘기 말이지.", role="assistant",
            author_user_id=99, reply_target_user_id=200,
            capture_turn_provenance=True,
        )
        for message_id in range(3, 13):
            recent.add(other, message_id, "다른 사람", f"주변 대화 {message_id}")
        recent.add(
            user_a, 13, "히나", "A한테만 한 날 선 답변", role="assistant",
            author_user_id=99, reply_target_user_id=100,
            capture_turn_provenance=True,
        )

        rows = recent.context(user_b, 99)
        contents = [row["content"] for row in rows]
        self.assertIn("내 얘기는 기억해 줘", contents)
        self.assertIn("응, 그 얘기 말이지.", contents)
        self.assertIn("A한테만 한 날 선 답변", contents)
        row = next(item for item in rows if item["content"] == "A한테만 한 날 선 답변")
        self.assertEqual(row["reply_target_user_id"], "100")
        self.assertEqual(row["context_kind"], "channel_ambient")

    def test_all_channel_context_sources_share_one_budget(self):
        recent = TargetAwareRecentMessages(
            limit=30, budget=100, reply_max_chars=40, target_basic_max_chars=30,
            store=self.store,
        )
        scope = Scope(1, 10, 200)
        recent.add(scope, 1, "B", "현재 채널 문맥 A" * 8, direct_trigger=True)
        recent.add(scope, 2, "B", "현재 채널 문맥 B" * 8, direct_trigger=True)

        reply_token = REPLY_CONTEXT.set(({
            "message_id": "90",
            "context_kind": "replied_message",
            "user_id": "300",
            "name": "답장 대상",
            "content": "명시적으로 답장한 메시지" * 6,
            "role": "user",
        },))
        target_token = TARGET_CONTEXT.set(({
            "user_id": "400",
            "name": "언급 대상",
            "sampled_messages": [{
                "message_id": "80",
                "at": "2026-09-14T16:00:00+09:00",
                "content": "대상 사용자의 예전 발언" * 8,
            }],
        },))
        try:
            rows = recent.context(scope, 99)
        finally:
            TARGET_CONTEXT.reset(target_token)
            REPLY_CONTEXT.reset(reply_token)

        self.assertLessEqual(sum(len(row["content"]) for row in rows), 100)
        self.assertLessEqual(len(rows), 18)
        self.assertTrue(any(row.get("context_kind") == "replied_message" for row in rows))
        self.assertTrue(any(row.get("context_kind") == "target_user_history" for row in rows))
        self.assertTrue(any(row.get("context_kind") == "speaker_thread" for row in rows))
        assert {row["context_kind"]: len(row["content"]) for row in rows} == {
            "replied_message": 40, "target_user_history": 30, "speaker_thread": 30,
        }

        # No hidden reservation for later lanes if higher priority consumes the shared cap.
        recent.reply_max_chars = 100
        recent.target_basic_max_chars = 100
        reply_token = REPLY_CONTEXT.set(({
            "message_id": "90", "context_kind": "replied_message",
            "content": "x" * 100, "role": "user",
        },))
        try:
            rows = recent.context(scope, 99)
        finally:
            REPLY_CONTEXT.reset(reply_token)
        assert [row["context_kind"] for row in rows] == ["replied_message"]


class UnifiedPersonalHistoryTests(unittest.TestCase):
    def setUp(self):
        self.store = Store.create(":memory:", history_turns=12)
        self.now = datetime(2026, 11, 22, 11, 31, tzinfo=UTC)
        self.since = (self.now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")

    def tearDown(self):
        self.store.close()

    def add_call(self, guild, channel, user, message_id, text, reply="응", *, minutes, public=True):
        scope = Scope(guild, channel, user, public)
        self.store.record_completed_turn(scope, message_id, text, reply, name=f"user-{user}")
        at = (self.now - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
        with self.store.db:
            self.store.db.execute("UPDATE turns SET created_at=? WHERE message_id=?", (at, str(message_id)))
        return scope

    def test_scope_and_capture_privacy(self):
        current = self.add_call(1, 10, 100, 201, "현재 채널", minutes=4, public=False)
        own = self.add_call(1, 20, 100, 202, "다른 채널", minutes=5)
        self.add_call(1, 20, 100, 203, "공개 전 기록", minutes=6, public=False)
        other_user = self.add_call(1, 30, 200, 204, "다른 사용자", minutes=3)
        other_guild = self.add_call(2, 40, 100, 205, "다른 서버", minutes=2)
        private = self.add_call(1, 50, 100, 206, "비공개 채널", minutes=1, public=False)
        dm = self.add_call(None, 90, 100, 207, "DM", minutes=0, public=False)
        sources = self.store.personal_public_candidates(100, 1, since=self.since, exclude_channel_id=10)
        self.assertEqual([source.channel_id for source in sources], [20])
        # Even mistaken authorizations cannot cross owner, realm, or capture boundary.
        sources += [private, other_user, other_guild, dm, own]
        self.assertEqual([r["content"] for r in self.store.personal_history(current, sources)],
                         ["다른 채널", "현재 채널"])
        self.assertEqual([r["content"] for r in self.store.personal_history(dm, sources)],
                         ["공개 전 기록", "다른 채널", "다른 서버", "비공개 채널", "DM"])
        self.store.set_chat_log_mode_override(own.channel, "off")
        self.assertEqual([r["content"] for r in self.store.personal_history(current, sources)], ["현재 채널"])
        self.store.set_chat_log_mode_override(own.channel, "on")
        self.store.set_memory_mode_override(own.channel, "off")
        self.assertEqual([r["content"] for r in self.store.personal_history(current, sources)], ["현재 채널"])
        self.store.set_memory_mode_override(current.channel, "off")
        self.assertEqual(self.store.personal_history(current, sources), [])

    def test_global_turn_budget_no_per_channel_quota_or_truncation(self):
        self.store.history_turns = 7
        for i in range(8):
            self.add_call(1, 10 + i, 100, 400 + i, f"channel-{i}", minutes=20-i)
        for i in range(3):
            self.add_call(1, 17, 100, 500 + i, "x" * 1100, minutes=5-i)
        dm = Scope(None, 90, 100)
        sources = self.store.personal_public_candidates(100, None, since=self.since)
        self.assertEqual(len(sources), 8)
        rows = self.store.personal_history(dm, sources)
        self.assertEqual(len(rows), 7)
        self.assertEqual([r["message_id"] for r in rows], ["404", "405", "406", "407", "500", "501", "502"])
        self.assertEqual(len(rows[-1]["content"]), 1100)
        self.assertEqual(len({r["scope"] for r in rows}), 4)
        self.store.history_turns = 12
        self.assertEqual(len(self.store.personal_history(dm, sources)), 11)

    def test_dm_owner_sources_keep_private_history_but_respect_read_policies(self):
        dm = self.add_call(None, 90, 100, 201, "current DM", minutes=1, public=False)
        private = self.add_call(1, 20, 100, 202, "private", minutes=2, public=False)
        read_only = self.add_call(1, 30, 100, 203, "read only", minutes=3, public=False)
        off = self.add_call(1, 40, 100, 204, "memory off", minutes=4, public=False)
        no_chatlog = self.add_call(1, 50, 100, 205, "chatlog off", minutes=5, public=False)
        self.add_call(2, 60, 100, 206, "disallowed guild", minutes=6, public=False)
        self.add_call(1, 20, 200, 207, "other owner", minutes=7, public=False)
        self.add_call(None, 91, 100, 208, "other DM", minutes=8, public=False)
        stale = self.add_call(1, 70, 100, 209, "past day", minutes=1500, public=False)
        self.store.set_memory_mode_override(read_only.channel, "read_only")
        self.store.set_memory_mode_override(off.channel, "off")
        self.store.set_chat_log_mode_override(no_chatlog.channel, "off")
        sources = self.store.dm_owner_history_sources(100, since=self.since, allowed_guild_ids={1})
        self.assertEqual(sources, [private, read_only])
        self.assertEqual([r["content"] for r in self.store.personal_history(dm, sources)],
                         ["read only", "private", "current DM"])
        self.assertIn(stale, self.store.dm_owner_history_sources(100, since=None, allowed_guild_ids={1}))
        # A source's policy may change after candidate discovery. Recheck when reading.
        self.store.set_memory_mode_override(private.channel, "write_only")
        self.assertEqual([r["content"] for r in self.store.personal_history(dm, sources)],
                         ["read only", "current DM"])
        self.store.set_user_memory_mode(100, "off")
        self.assertEqual(self.store.dm_owner_history_sources(100, since=self.since), [])
        self.assertEqual(self.store.personal_history(dm, sources), [])

    def test_dm_owner_candidates_do_not_consume_budget_with_denied_sources(self):
        self.store.history_turns = 2
        first = self.add_call(1, 20, 100, 201, "first", minutes=15, public=False)
        second = self.add_call(1, 30, 100, 202, "second", minutes=10, public=False)
        for i in range(4):
            source = self.add_call(1, 40 + i, 100, 210 + i, "denied", minutes=i, public=False)
            self.store.set_memory_mode_override(source.channel, "off")
        sources = self.store.dm_owner_history_sources(100, since=self.since)
        self.assertEqual(sources, [second, first])
        self.assertEqual([r["content"] for r in self.store.personal_history(Scope(None, 90, 100), sources)],
                         ["first", "second"])

    def test_shared_session_and_full_exchange_character_budget(self):
        from hina_bot.core.conversation_session import budgeted_session_turns

        old = self.add_call(1, 10, 100, 301, "old", minutes=800)
        a = self.add_call(1, 20, 100, 302, "aaaa", minutes=420)
        b = self.add_call(1, 30, 100, 303, "bbbb", minutes=210)
        current = self.add_call(1, 40, 100, 304, "cccc", minutes=10)
        turns = self.store.personal_history(current, [old, a, b])
        self.assertEqual([r["content"] for r in budgeted_session_turns(turns, 30, gap_minutes=240, now=self.now)],
                         ["aaaa", "bbbb", "cccc"])
        self.assertEqual([r["content"] for r in budgeted_session_turns(turns, 10, now=self.now)],
                         ["bbbb", "cccc"])
        self.assertEqual(budgeted_session_turns(turns, 4, now=self.now), [])
        self.assertEqual(len(budgeted_session_turns(turns, 30, gap_minutes=0, now=self.now)), 4)

    def test_completion_order_uses_utc_not_timestamp_string_format(self):
        first = self.add_call(1, 10, 100, 201, "earlier", minutes=10)
        second = self.add_call(1, 20, 100, 202, "later", minutes=5)
        with self.store.db:
            self.store.db.execute("UPDATE turns SET created_at=? WHERE message_id='201'",
                                  ("2026-11-22T20:21:00+09:00",))
        self.assertEqual([scope.channel_id for scope in self.store.personal_public_candidates(
            100, 1, since=self.since)], [20, 10])
        self.assertEqual([row["content"] for row in self.store.personal_history(first, [second])],
                         ["earlier", "later"])

    def test_orphaned_public_calls_are_not_candidates(self):
        source = Scope(1, 10, 100, True)
        with self.store.db:
            self.store._conversations.write_shared_call(source, 123, "A", "orphan")
        self.assertEqual(self.store.personal_public_candidates(100, None, since=None), [])
        self.assertEqual(self.store.dm_owner_history_sources(100, since=None), [])


class FakeHistoryChannel:
    def __init__(self, messages):
        self.messages = messages

    def history(self, **kwargs):
        async def rows():
            for message in self.messages:
                yield message
        return rows()


class HydrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = Store.create(":memory:")
        self.llm = NS(close=AsyncMock())
        self.bot = HinaClient(Settings(discord_token="test", openai_api_key="test", cooldown=0), store=self.store, llm=self.llm)
        self.bot._connection.user = NS(id=99)

    async def asyncTearDown(self):
        await self.bot.close()

    @staticmethod
    def old_message(message_id, text, created_at, author_id=100, *, bot=False):
        return NS(
            id=message_id,
            content=text,
            created_at=created_at,
            author=NS(id=author_id, bot=bot, display_name=f"user-{author_id}"),
            webhook_id=None,
            mentions=[],
            guild=NS(id=1),
        )

    async def test_hydration_restores_old_hina_replies_as_shared_channel_context(self):
        now = datetime.now(UTC)
        channel = FakeHistoryChannel([
            self.old_message(1, "최근 사용자 발언", now - timedelta(minutes=3)),
            self.old_message(2, "누구에게 했는지 모르는 히나 답변", now - timedelta(minutes=2),
                             author_id=99, bot=True),
        ])
        current = NS(id=10, created_at=now, channel=channel)
        scope = Scope(1, 10, 200, True)

        await self.bot.hydrate_recent_history(current, scope)

        raw_rows = list(self.bot.recent.buffers[self.bot.recent._key(scope)])
        self.assertEqual(
            [row["content"] for row in raw_rows],
            ["최근 사용자 발언", "누구에게 했는지 모르는 히나 답변"],
        )
        self.assertEqual([row["role"] for row in raw_rows], ["user", "assistant"])


def test_related_context_caps_are_independent_and_preserve_explicit_context():
    recent = TargetAwareRecentMessages(
        limit=40, budget=6000, related_max_chars=1200, related_max_messages=6,
    )
    scope = Scope(1, 10, 100)
    recent.add(scope, 1, "A", "direct", trigger_kind="explicit", direct_trigger=True)
    for message_id in range(2, 12):
        recent.add(scope, message_id, "A", "x" * 200)
    rows = recent.context(scope, 99)
    related = [row for row in rows if row["context_kind"] == "speaker_related"]
    assert len(related) == 6
    assert sum(len(row["content"]) for row in related) == 1200
    assert len(rows) <= 18
    assert sum(len(row["content"]) for row in rows) <= 6000

    recent.related_max_chars = 0
    assert [row["content"] for row in recent.context(scope, 99)] == ["direct"]
    recent.related_max_chars = 1200
    recent.related_max_messages = 0
    assert [row["content"] for row in recent.context(scope, 99)] == ["direct"]


def test_implicit_side_delivery_remains_related_when_origin_is_outside_buffer():
    recent = TargetAwareRecentMessages()
    scope = Scope(1, 10, 100)
    recent.add(
        scope, 10, "Hina", "side response", role="assistant",
        author_user_id=99, reply_target_user_id=100, reply_to_message_id=5,
        source_implicit_channel_reply=True,
    )
    recent.add(
        scope, 11, "Hina", "direct response", role="assistant",
        author_user_id=99, reply_target_user_id=100, reply_to_message_id=6,
    )
    rows = recent.context(scope, 99, bot_user_id=99)
    assert [row["context_kind"] for row in rows] == ["speaker_related", "speaker_thread"]


@pytest.mark.parametrize("lane,kind", [
    ("thread", "speaker_thread"), ("related", "speaker_related"), ("ambient", "channel_ambient"),
])
def test_ordinary_lanes_have_hard_independent_caps(lane, kind):
    recent = TargetAwareRecentMessages(budget=1000, max_messages=10, **{
        f"{lane}_max_chars": 150, f"{lane}_max_messages": 2,
    })
    current = Scope(1, 10, 100)
    other = Scope(1, 10, 200)
    for mid in range(1, 6):
        recent.add(other if lane == "ambient" else current, mid, "user", "x" * 100,
                   direct_trigger=lane == "thread")
    rows = recent.context(current, 99)
    assert [row["context_kind"] for row in rows] == [kind, kind]
    assert [row["message_id"] for row in rows] == [4, 5]
    assert sum(len(row["content"]) for row in rows) == 150
    assert rows[0]["truncated"]
    setattr(recent, f"{lane}_max_chars", 1000)
    assert len(recent.context(current, 99)) == 2
    setattr(recent, f"{lane}_max_messages", 0)
    assert recent.context(current, 99) == []


def test_unused_shared_budget_does_not_raise_a_lane_cap_and_message_limit_is_shared():
    recent = TargetAwareRecentMessages(
        budget=1000, max_messages=3, thread_max_chars=300,
        related_max_chars=300, ambient_max_chars=300,
    )
    current = Scope(1, 10, 100)
    other = Scope(1, 10, 200)
    recent.add(current, 1, "A", "x" * 20, direct_trigger=True)
    recent.add(current, 2, "A", "y" * 200)
    recent.add(other, 3, "B", "z" * 300)
    recent.add(other, 4, "B", "z" * 300)
    rows = recent.context(current, 99)
    assert [row["message_id"] for row in rows] == [1, 2, 4]
    assert sum(len(row["content"]) for row in rows) == 520
    recent.max_messages = 2
    assert [row["message_id"] for row in recent.context(current, 99)] == [1, 2]
    recent.max_messages = 0
    assert recent.context(current, 99) == []


def test_related_config_is_not_limited_to_a_third_of_remaining_budget():
    recent = TargetAwareRecentMessages(budget=1000, related_max_chars=800)
    scope = Scope(1, 10, 100)
    recent.add(scope, 1, "A", "x" * 1000)
    assert len(recent.context(scope, 99)[0]["content"]) == 800
