import json

import httpx
import pytest
from openai import AsyncOpenAI

from hina_bot.ai.reference_context_blocks import read_reference_context
from hina_bot.ai.request_assembly import TARGET_HISTORY_POLICY
from hina_bot.ai.runtime_llm import LLM
from hina_bot.core.config import Settings
from hina_bot.core.memory_context import CURRENT_CONTEXT_PROVENANCE
from hina_bot.core.routing import Scope
from hina_bot.core.store import Store


@pytest.mark.asyncio
async def test_bot_interactions_only_filters_provider_payload_even_if_broad_context_is_supplied():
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
        web_search_backend="off",
        external_context_policy="bot_interactions_only",
    ), client=client)
    store = Store.create(":memory:")
    scope = Scope(1, 10, 100)
    store.set_note(scope.realm, "SERVER-NOTE")
    store.set_note(scope.user_note, "MY-NOTE")
    store.add(scope, 1, "my-old-direct", "hina-old-reply")
    store.add(scope, 10, "OLDER-COPY-OF-REQUEST", "OLDER-COPY-OF-REPLY",
              context_provenance={"assistant_message_ids": ["13"]})
    store.add(scope, 11, "OWN-STORED-REQUEST", "OWN-STORED-REPLY")

    channel_context = [
        {
            "message_id": "10",
            "role": "user",
            "user_id": "100",
            "author_user_id": "100",
            "direct_trigger": True,
            "content": "MY-DIRECT",
        },
        {
            "message_id": "11",
            "role": "user",
            "user_id": "100",
            "author_user_id": "100",
            "direct_trigger": False,
            "content": "MY-AMBIENT",
        },
        {
            "message_id": "12",
            "role": "user",
            "user_id": "200",
            "author_user_id": "200",
            "direct_trigger": True,
            "content": "OTHER-DIRECT",
            "reply_to_message_id": "11",
            "reply_target_user_id": "100",
        },
        {
            "message_id": "13",
            "role": "assistant",
            "reply_target_user_id": "100",
            "content": "HINA-TO-ME",
            "reply_to_message_id": "10",
        },
        {
            "message_id": "14",
            "role": "assistant",
            "reply_target_user_id": "200",
            "content": "HINA-TO-OTHER",
            "reply_to_message_id": "16",
        },
        {
            "message_id": "15",
            "role": "user",
            "user_id": "200",
            "author_user_id": "200",
            "direct_trigger": True,
            "context_kind": "target_user_history",
            "content": "TARGET-HISTORY",
        },
        {
            "message_id": "16",
            "role": "user",
            "user_id": "200",
            "author_user_id": "200",
            "direct_trigger": False,
            "context_kind": "target_user_history",
            "content": "TARGET-AMBIENT-HISTORY",
        },
    ]
    public_context = [
        {
            "source": "guild:1:channel:20:user:100",
            "user_id": "100",
            "summary": "MY-PUBLIC-MEMORY",
        },
        {
            "source": "guild:1:channel:20:user:200",
            "user_id": "200",
            "summary": "OTHER-PUBLIC-MEMORY",
        },
    ]

    try:
        await llm.answer(
            store,
            scope,
            "현재 사용자",
            "히나야 지금 뭐해?",
            public_context=public_context,
            channel_context=channel_context,
        )
        payload = calls[-1]
        reference = read_reference_context([*payload["input"][0]["content"], *payload["input"][-1]["content"]])

        serialized = json.dumps(reference, ensure_ascii=False)
        assert "MY-DIRECT" in serialized
        assert "HINA-TO-ME" in serialized
        assert "OTHER-DIRECT" in serialized
        assert "HINA-TO-OTHER" in serialized
        assert "MY-NOTE" in serialized
        assert "MY-PUBLIC-MEMORY" in serialized
        assert "TARGET-HISTORY" in serialized
        rows = {row["message_id"]: row for row in reference["channel_recent_messages"]}
        assert "reply_to_message_id" not in rows["12"]
        assert "reply_target_user_id" not in rows["12"]
        assert rows["13"]["reply_to_message_id"] == "10"
        assert "reply_to_message_id" not in rows["14"]
        assert rows["13"]["reply_target_user_id"] == "100"
        assert "OLDER-COPY-OF-REQUEST" not in serialized
        assert "OLDER-COPY-OF-REPLY" not in serialized
        assert "OWN-STORED-REQUEST" in serialized
        assert "OWN-STORED-REPLY" in serialized
        assert TARGET_HISTORY_POLICY.strip() in payload["instructions"]
        # The admin-written server note is not member conversation (#449 decision 17).
        assert "SERVER-NOTE" in serialized

        for blocked in (
            "MY-AMBIENT",
            "TARGET-AMBIENT-HISTORY",
            "OTHER-PUBLIC-MEMORY",
        ):
            assert blocked not in serialized
        assert payload["input"][-1]["content"][-1]["text"] == "히나야 지금 뭐해?"

        provenance = CURRENT_CONTEXT_PROVENANCE.get()
        assert provenance is not None
        assert provenance["egress_policy"] == "bot_interactions_only"
        assert provenance["egress"]["adapter"] == {
            "policy": "bot_interactions_only",
            "channel_input": 7,
            "channel_allowed": 5,
            "channel_blocked": 2,
            "public_input": 2,
            "public_allowed": 1,
            "public_blocked": 1,
        }
        assert provenance["egress"]["provider_boundary"]["channel_blocked"] == 0
        assert provenance["egress"]["provider_boundary"]["public_blocked"] == 0
        assert {row["message_id"] for row in provenance["sources"] if row.get("message_id")} == {
            "1", "10", "11", "12", "13", "14", "15",
        }
        assert not any("content" in row for row in provenance["sources"])

        store.add(scope, 2, "current question", "current answer")
        stored = store.history(scope)[-1]
        persisted = json.loads(stored["context_provenance"])
        assert persisted["egress"]["adapter"]["channel_blocked"] == 2
        assert persisted["egress"]["adapter"]["public_blocked"] == 1
    finally:
        await llm.close()
        store.close()
