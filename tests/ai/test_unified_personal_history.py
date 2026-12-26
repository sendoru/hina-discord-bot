import json

import httpx
import pytest
from openai import AsyncOpenAI

from hina_bot.ai.reference_context_blocks import read_reference_context
from hina_bot.ai.runtime_llm import LLM
from hina_bot.core.config import Settings
from hina_bot.core.lore import LoreIndex
from hina_bot.core.routing import Scope
from hina_bot.core.store import Store


@pytest.mark.asyncio
@pytest.mark.parametrize("dm,enabled", [(False, True), (True, True), (True, False)])
async def test_runtime_uses_one_authorized_history_snapshot(dm, enabled, monkeypatch):
    payloads = []

    def handler(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "resp_test", "object": "response", "created_at": 0,
            "status": "completed", "model": "test-model",
            "output": [{"type": "message", "id": "msg_test", "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "응.", "annotations": []}]}],
        })

    client = AsyncOpenAI(api_key="test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    llm = LLM(Settings(discord_token="test", openai_api_key="test", model="test-model",
                       usage_log_path="", chat_web_search=False, routing_classifier_mode="off",
                       public_memory_in_dm=enabled), client=client)
    llm.lore = LoreIndex([])
    store = Store.create(":memory:", history_turns=5)
    current = Scope(None if dm else 1, 10, 100)
    source = Scope(1, 20, 100, True)
    another = Scope(2, 30, 100, True)
    try:
        store.add(current, 100, "현재 채널 이전 대화", "이전 답변")
        store.record_completed_turn(source, 200, "저쪽 채널 질문", "저쪽 채널 답변")
        store.add(source, 250, "비공개일 때 질문", "비공개 답변")
        store.record_completed_turn(another, 300, "다른 서버 대화", "다른 서버 답변")
        private = Scope(2, 40, 100, False)
        store.record_completed_turn(
            private, 400, "비공개 스레드 질문", "비공개 스레드 답변",
            memory_context=[{"content": "unrelated-third-party-ambient-text"}],
        )
        other_owner = Scope(2, 40, 200, False)
        store.record_completed_turn(other_owner, 500, "타인의 비공개 대화", "타인의 답변")
        original = store.personal_history
        reads = []

        def history(*args):
            reads.append(args)
            return original(*args)

        monkeypatch.setattr(store, "personal_history", history)
        await llm.answer(store, current, "A", "그럼 왜?", history_sources=[source, another, private, other_owner])
        context = read_reference_context(payloads[-1]["input"][0]["content"])
        field = "conversation_history" if dm else "personal_recent_conversation"
        rows = context[field]
        expected = [current.conversation]
        if enabled:
            expected.append(source.conversation)
            if dm:
                expected.extend([source.conversation, another.conversation, private.conversation])
        assert [row["source"] for row in rows] == expected
        assert all(row["user_message"]["author_user_id"] == "100" for row in rows)
        assert all(row["assistant_reply"]["reply_target_user_id"] == "100" for row in rows)
        assert ("비공개일 때 질문" in str(rows)) is (dm and enabled)
        assert ("비공개 스레드 질문" in str(rows)) is (dm and enabled)
        assert "타인의 비공개 대화" not in str(rows)
        assert "unrelated-third-party-ambient-text" not in str(context)
        assert not context.get("public_server_context")
        assert len(reads) == 1
        assert rows[0]["scope_relation"] == "current_channel"
        if enabled:
            assert rows[1]["scope_relation"] == ("owner_guild_in_dm" if dm else "same_server_other_channel")
    finally:
        store.close()
        await client.close()
