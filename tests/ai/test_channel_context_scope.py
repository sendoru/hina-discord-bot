import json

import httpx
import pytest
from openai import AsyncOpenAI

from hina_bot.ai.information_pipeline import LLM
from hina_bot.ai.reference_context_blocks import read_reference_context
from hina_bot.core.config import Settings
from hina_bot.core.memory_context import CURRENT_CONTEXT_PROVENANCE
from hina_bot.core.routing import Scope
from hina_bot.core.store import Store


def _response():
    return {
        "id": "resp_test",
        "object": "response",
        "created_at": 0,
        "status": "completed",
        "model": "gpt-4.1-mini",
        "output": [{
            "type": "message",
            "id": "msg_test",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "응", "annotations": []}],
        }],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("message", [
    "이 채널에서 계속 얘기하자",
    "현재 방의 대화만 요약해 줘",
    "이 서버에서 최근 무슨 얘기가 있었어?",
])
@pytest.mark.parametrize("use_memory", [True, False])
async def test_channel_wording_does_not_filter_authorized_public_context(message, use_memory):
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json=_response())

    client = AsyncOpenAI(
        api_key="test-not-a-real-key",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    llm = LLM(Settings(discord_token="test", openai_api_key="test"), client=client)
    store = Store.create(":memory:")
    scope = Scope(1, 10, 100, True)
    public_context = [{
        "source": "guild:1:channel:20:user:100",
        "user_id": "100",
        "recent_exchanges": [{"user": "OTHER_CHANNEL_CALL", "hina": "OTHER_CHANNEL_REPLY"}],
    }, {
        "source": "guild:2:channel:20:user:100",
        "user_id": "100",
        "recent_exchanges": [{"user": "OTHER_GUILD_CALL"}],
    }, {
        "source": "guild:1:channel:20:user:200",
        "user_id": "200",
        "recent_exchanges": [{"user": "OTHER_USER_CALL"}],
    }]
    channel_context = [{
        "message_id": "20",
        "user_id": "200",
        "name": "다른 사용자",
        "content": "CURRENT_CHANNEL_RECENT",
        "role": "user",
        "direct_trigger": True,
    }]
    provenance_token = CURRENT_CONTEXT_PROVENANCE.set(None)
    try:
        store.set_note(scope.realm, "SERVER_NOTE_MARKER")
        store.set_note(scope.user_note, "USER_NOTE_MARKER")
        store.add(scope, 1, "CURRENT_CHANNEL_PERSONAL", "current reply")

        with_public = llm._routing_context_chars(
            store, scope, message, public_context=public_context,
            channel_context=channel_context, use_memory=use_memory,
        )
        without_public = llm._routing_context_chars(
            store, scope, message, public_context=[],
            channel_context=channel_context, use_memory=use_memory,
        )
        assert (with_public[0] > without_public[0]) is use_memory
        assert with_public[1] == without_public[1]

        await llm.answer(
            store, scope, "사용자", message,
            public_context=public_context, channel_context=channel_context,
            use_memory=use_memory,
        )

        payload = calls[-1]
        reference = read_reference_context(payload["input"][0]["content"])
        assert reference["server_note"] == ("SERVER_NOTE_MARKER" if use_memory else "")
        assert reference["user_note"] == ("USER_NOTE_MARKER" if use_memory else "")
        assert reference["public_server_context"] == (public_context[:1] if use_memory else [])
        assert reference["channel_recent_messages"][0]["content"] == "CURRENT_CHANNEL_RECENT"
        assert ("CURRENT_CHANNEL_PERSONAL" in json.dumps(
            reference["personal_recent_conversation"], ensure_ascii=False
        )) is use_memory
        decisions = CURRENT_CONTEXT_PROVENANCE.get()["decisions"]
        assert decisions["cross_channel_memory"] is use_memory
        assert "current_channel_only" not in decisions
    finally:
        CURRENT_CONTEXT_PROVENANCE.reset(provenance_token)
        await llm.close()
        store.close()
