import json

import httpx
import pytest
from openai import AsyncOpenAI

from hina_bot.ai.information_pipeline import LLM
from hina_bot.ai.request_assembly import FINAL_OUTPUT_CHECK_POLICY
from hina_bot.core.admin_db import AdminDatabase
from hina_bot.core.config import Settings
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
async def test_final_output_check_is_last_even_after_dynamic_instruction():
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json=_response())

    client = AsyncOpenAI(
        api_key="test-not-a-real-key",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    admin = AdminDatabase.create(":memory:")
    llm = LLM(Settings(discord_token="test", openai_api_key="test"), client=client, admin_db=admin)
    llm.instructions.add("test", "동적 지침")
    llm.instructions.add("disabled", "비활성 지침")
    llm.instructions.set_enabled("disabled", False)
    dynamic = llm.instructions.active_text()
    store = Store.create(":memory:")
    scope = Scope(1, 10, 100, True)
    try:
        await llm.answer(store, scope, "사용자", "이 이미지나 스티커를 봐줘.")

        instructions = calls[-1]["instructions"]
        assert dynamic in instructions
        assert "[disabled]" not in instructions
        assert "[현재 시점]" in instructions
        assert instructions.index(dynamic) < instructions.index("[현재 시점]")
        assert instructions.index("[현재 기능 상태]") < instructions.index("[현재 시점]")
        assert instructions.endswith(FINAL_OUTPUT_CHECK_POLICY)
    finally:
        await llm.close()
        store.close()
