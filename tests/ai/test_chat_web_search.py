import json
from dataclasses import replace

import httpx
import pytest
from openai import AsyncOpenAI

from hina_bot.ai.information_pipeline import LLM
from hina_bot.ai.reference_context_blocks import read_reference_context
from hina_bot.ai.request_assembly import (
    LIVE_INFORMATION_POLICY,
    WEB_SEARCH_POLICY,
    WORLD_FACT_DETAIL_POLICY,
    WORLD_WEB_SEARCH_POLICY,
)
from hina_bot.core.config import Settings
from hina_bot.core.lore import LoreIndex
from hina_bot.core.routing import Scope
from hina_bot.core.store import Store


def web_tools(payload):
    return [tool for tool in payload.get("tools", ()) if tool.get("type") == "web_search"]


def code_interpreter_tools(payload):
    return [
        tool for tool in payload.get("tools", ())
        if tool.get("type") == "code_interpreter"
    ]


def assert_openai_code_interpreter(payload):
    assert code_interpreter_tools(payload) == [{
        "type": "code_interpreter",
        "container": {"type": "auto"},
    }]


def assert_code_only(payload):
    assert web_tools(payload) == []
    assert_openai_code_interpreter(payload)
    assert payload["tool_choice"] == "auto"


def assert_auto_web_with_code(payload):
    assert web_tools(payload) == [{"type": "web_search", "search_context_size": "low"}]
    assert_openai_code_interpreter(payload)
    assert payload["tool_choice"] == "auto"


@pytest.fixture
async def chat_llm():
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
    # Static lore lookup (v1) feeds the local-evidence check exercised here.
    llm = LLM(Settings(discord_token="test", openai_api_key="test", model="test-model", summary_every=2,
                       usage_log_path="", web_search_backend="native", rag_mode="full"), client=client)
    llm.lore = LoreIndex([])
    yield llm, calls
    await llm.close()


@pytest.mark.asyncio
async def test_relation_question_requires_search_without_local_evidence(chat_llm):
    llm, calls = chat_llm
    store = Store.create(":memory:")
    try:
        await llm.answer(store, Scope(None, 20, 100), "사용자", "나기사 만나본 적 있어?")
        payload = calls[-1]
        assert_auto_web_with_code(payload)
        assert WEB_SEARCH_POLICY.strip() in payload["instructions"]
        assert WORLD_WEB_SEARCH_POLICY.strip() in payload["instructions"]
        assert WORLD_FACT_DETAIL_POLICY.strip() in payload["instructions"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_relation_question_still_searches_with_one_local_fact(chat_llm):
    llm, calls = chat_llm
    llm.lore = LoreIndex([{
        "id": "test.hina.nagisa.meeting",
        "lane": "canon",
        "fact_type": "fact_direct",
        "summary": "히나는 나기사와 특정 사건에서 직접 만난 적이 있다.",
        "keywords": ["나기사", "만남"],
        "subjects": ["히나", "나기사"],
        "knowledge": "direct_experience",
        "timeline": "테스트 사건",
    }])
    store = Store.create(":memory:")
    try:
        await llm.answer(store, Scope(None, 20, 100), "사용자", "나기사 만나본 적 있어?")
        payload = calls[-1]
        assert_auto_web_with_code(payload)
        reference = read_reference_context(payload["input"][0]["content"])
        assert reference["lore_reference"] == []
        assert "[검수된 정적 설정 자료" in payload["instructions"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_simple_fact_with_local_world_fact_gets_optional_web(chat_llm):
    llm, calls = chat_llm
    llm.lore = LoreIndex([{
        "id": "test.hina.weapon",
        "lane": "canon",
        "fact_type": "fact_direct",
        "summary": "히나의 기관총 이름은 종막의 디스트로이어다.",
        "keywords": ["무기", "총 이름", "종막의 디스트로이어"],
        "subjects": ["히나"],
        "knowledge": "self",
        "timeline": "상시",
    }])
    store = Store.create(":memory:")
    try:
        await llm.answer(store, Scope(None, 20, 100), "사용자", "총 이름 뭐야?")
        payload = calls[-1]
        assert_auto_web_with_code(payload)
        assert WEB_SEARCH_POLICY.strip() in payload["instructions"]
        assert WORLD_FACT_DETAIL_POLICY.strip() in payload["instructions"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_named_who_question_is_world_fact_not_self_identity(chat_llm):
    llm, calls = chat_llm
    store = Store.create(":memory:")
    try:
        await llm.answer(store, Scope(None, 20, 100), "사용자", "나기사 누구야?")
        payload = calls[-1]
        assert_auto_web_with_code(payload)
        assert WORLD_FACT_DETAIL_POLICY.strip() in payload["instructions"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_current_release_question_requires_search(chat_llm):
    llm, calls = chat_llm
    store = Store.create(":memory:")
    try:
        await llm.answer(store, Scope(None, 20, 100), "사용자", "한섭에 지금 어디까지 공개됐어?")
        payload = calls[-1]
        assert_auto_web_with_code(payload)
        assert LIVE_INFORMATION_POLICY.strip() in payload["instructions"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_clock_question_uses_runtime_context_with_optional_search(chat_llm):
    llm, calls = chat_llm
    store = Store.create(":memory:")
    try:
        await llm.answer(store, Scope(None, 20, 100), "사용자", "지금 몇 시야?")
        payload = calls[-1]
        assert_auto_web_with_code(payload)
        assert "Asia/Seoul" in payload["instructions"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_location_dependent_live_question_is_optional_without_default_location(chat_llm):
    llm, calls = chat_llm
    store = Store.create(":memory:")
    try:
        await llm.answer(store, Scope(None, 20, 100), "사용자", "지금 날씨 어때?")
        payload = calls[-1]
        assert web_tools(payload) == [{"type": "web_search", "search_context_size": "low"}]
        assert_openai_code_interpreter(payload)
        assert payload["tool_choice"] == "auto"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_default_location_still_uses_auto_with_classifier_off(chat_llm):
    llm, calls = chat_llm
    llm.settings = replace(llm.settings, runtime_default_location="서울")
    store = Store.create(":memory:")
    try:
        await llm.answer(store, Scope(None, 20, 100), "사용자", "지금 날씨 어때?")
        payload = calls[-1]
        assert_auto_web_with_code(payload)
        assert llm.settings.runtime_default_location in payload["instructions"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_public_schedule_countdown_requires_live_lookup(chat_llm):
    llm, calls = chat_llm
    store = Store.create(":memory:")
    try:
        await llm.answer(
            store, Scope(None, 20, 100), "사용자", "이번 추석 연휴 시작까지 며칠 남았어?"
        )
        payload = calls[-1]
        assert_auto_web_with_code(payload)
        assert LIVE_INFORMATION_POLICY.strip() in payload["instructions"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_ambiguous_current_fact_gets_optional_search_tool(chat_llm):
    llm, calls = chat_llm
    store = Store.create(":memory:")
    try:
        await llm.answer(store, Scope(None, 20, 100), "사용자", "오늘 뭐 먹지?")
        payload = calls[-1]
        assert web_tools(payload) == [{"type": "web_search", "search_context_size": "low"}]
        assert_openai_code_interpreter(payload)
        assert payload["tool_choice"] == "auto"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_self_identity_question_gets_optional_web(chat_llm):
    llm, calls = chat_llm
    store = Store.create(":memory:")
    try:
        await llm.answer(store, Scope(None, 20, 100), "사용자", "너 누구야?")
        payload = calls[-1]
        assert_auto_web_with_code(payload)
        assert WEB_SEARCH_POLICY.strip() in payload["instructions"]
        assert WORLD_FACT_DETAIL_POLICY.strip() not in payload["instructions"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_personal_memory_question_gets_optional_web(chat_llm):
    llm, calls = chat_llm
    store = Store.create(":memory:")
    try:
        await llm.answer(store, Scope(None, 20, 100), "사용자", "내 생일 기억하고 있어?")
        payload = calls[-1]
        assert_auto_web_with_code(payload)
        assert WEB_SEARCH_POLICY.strip() in payload["instructions"]
        assert WORLD_FACT_DETAIL_POLICY.strip() not in payload["instructions"]
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("routing_mode", ["fixed", "adaptive"])
async def test_general_chat_gets_optional_web_with_classifier_off(chat_llm, routing_mode):
    llm, calls = chat_llm
    llm.settings = replace(llm.settings, model_routing_mode=routing_mode)
    assert llm.semantic_model_router is None
    store = Store.create(":memory:")
    try:
        await llm.answer(store, Scope(None, 20, 100), "사용자", "오늘 좀 피곤하네")
        payload = calls[-1]
        assert_auto_web_with_code(payload)
        assert WEB_SEARCH_POLICY.strip() in payload["instructions"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_roleplay_now_question_gets_optional_web_with_classifier_off(chat_llm):
    llm, calls = chat_llm
    store = Store.create(":memory:")
    try:
        await llm.answer(store, Scope(None, 20, 100), "사용자", "지금 뭐해?")
        payload = calls[-1]
        assert_auto_web_with_code(payload)
    finally:
        store.close()


@pytest.mark.asyncio
async def test_web_search_can_be_disabled_in_settings(chat_llm):
    llm, calls = chat_llm
    llm.settings = replace(llm.settings, web_search_backend="off")
    store = Store.create(":memory:")
    try:
        await llm.answer(store, Scope(None, 20, 100), "사용자", "나기사 만나본 적 있어?")
        payload = calls[-1]
        assert_code_only(payload)
        assert WEB_SEARCH_POLICY.strip() not in payload["instructions"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_local_web_backend_replaces_native_search(chat_llm):
    llm, calls = chat_llm
    llm.settings = replace(llm.settings, web_search_backend="local", brave_search_api_key="test",
                           url_context_backend="local")
    store = Store.create(":memory:")
    try:
        await llm.answer(store, Scope(None, 20, 100), "사용자", "나기사 만나본 적 있어?")
        payload = calls[-1]
        assert not web_tools(payload)
        names = {tool.get("name") for tool in payload["tools"] if tool["type"] == "function"}
        assert {"search_web", "read_url"} <= names
        assert payload["tool_choice"] == "auto"
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("url_backend,expected", [("local", True), ("auto", True), ("off", False)])
async def test_url_tool_available_without_search_or_current_link(chat_llm, url_backend, expected):
    llm, calls = chat_llm
    llm.settings = replace(llm.settings, web_search_backend="off", url_context_backend=url_backend)
    store = Store.create(":memory:")
    try:
        await llm.answer(store, Scope(None, 20, 100), "사용자", "이게 뭘까?")
        payload = calls[-1]
        names = {tool.get("name") for tool in payload.get("tools", [])}
        assert ("read_url" in names) is expected
        assert not web_tools(payload)
        if expected:
            assert payload["tool_choice"] == "auto"
    finally:
        store.close()
