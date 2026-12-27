import json

import httpx
import pytest
from openai import AsyncOpenAI

from hina_bot.ai.runtime_llm import LLM
from hina_bot.core.config import Settings
from hina_bot.core.routing import Scope
from hina_bot.core.store import Store


@pytest.mark.asyncio
async def test_weather_followup_uses_prior_location_but_keeps_visible_message():
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "resp_test",
            "object": "response",
            "created_at": 0,
            "status": "completed",
            "model": "test-model",
            "output": [{
                "type": "message",
                "id": "msg_test",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "응.", "annotations": []}],
            }],
        })

    client = AsyncOpenAI(
        api_key="test-not-a-real-key",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    llm = LLM(Settings(discord_token="test", openai_api_key="test",
        model="test-model",
        usage_log_path="",
        web_search_backend="native",
    ), client=client)
    store = Store.create(":memory:")
    scope = Scope(None, 20, 100)
    store.add(scope, 1, "서울 내일 날씨 어때?", "확인해볼게.")
    try:
        await llm.answer(store, scope, "사용자", "그럼 모레는?")
        payload = calls[-1]
        assert payload["tool_choice"] == "auto"
        assert any(tool.get("type") == "web_search" for tool in payload["tools"])
        assert any(tool.get("type") == "code_interpreter" for tool in payload["tools"])
        assert payload["input"][-1]["content"][-1]["text"] == "그럼 모레는?"
    finally:
        await llm.close()
        store.close()
