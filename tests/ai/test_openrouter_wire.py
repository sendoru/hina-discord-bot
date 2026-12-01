import json
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest

from hina_bot.ai import local_web_tools
from hina_bot.ai.audio import CURRENT_AUDIO_INPUTS, AudioInput
from hina_bot.ai.local_tools import (
    CURRENT_LOCAL_TOOLS,
    LocalToolError,
    LocalToolExecutor,
    LocalToolRegistry,
    LocalToolSpec,
    ToolRoundLimitError,
)
from hina_bot.ai.model_routing import fixed_model_plan
from hina_bot.ai.openrouter_capabilities import (
    catalog_model_slug,
    continuation_preferences,
    parameter_support,
)
from hina_bot.ai.output_repair import OutputRepair
from hina_bot.ai.provider_contract import operation_options
from hina_bot.ai.providers import OpenRouterClient, ProviderAPIError
from hina_bot.ai.request_assembly import LOCAL_WEB_SEARCH_REQUIRED_POLICY, URL_CONTEXT_POLICY
from hina_bot.ai.runtime_llm import LLM
from hina_bot.ai.semantic_model_routing import SemanticModelRouter
from hina_bot.ai.tool_protocol import RawToolProtocolError
from hina_bot.ai.usage import UsageLogger
from hina_bot.ai.vision import CURRENT_VISUAL_INPUTS, VisualInput
from hina_bot.core.config import Settings
from hina_bot.core.knowledge_ingest import KnowledgeIngestor
from hina_bot.core.routing import Scope
from hina_bot.core.store import Store

MODEL = "fixture/model"
GLM_TOOL_TEXT = (
    "<tool_call>read_url<arg_key>url</arg_key><arg_value>"
    "https://en.wikipedia.org/wiki/Erd%C5%91s%E2%80%93Ginzburg%E2%80%93Ziv_theorem"
    "</arg_value></tool_call>"
)


@pytest.fixture
def wire(monkeypatch):
    posts, gets, outputs = [], [], []

    async def transport(self, req):
        assert req.url.host == "openrouter.ai"
        if req.method == "GET":
            if req.url.path == "/api/v1/providers":
                assert "authorization" not in req.headers
                return httpx.Response(200, json={"data": [{"name": "Wafer", "slug": "wafer"}]})
            if req.url.path == "/api/v1/models":
                assert req.url.params["q"] == MODEL and "authorization" not in req.headers
                return httpx.Response(200, json={"data": [{"id": MODEL, "reasoning": {
                    "mandatory": False, "supported_efforts": ["low", "high"],
                }}]})
            assert req.url.path == "/api/v1/models/fixture/model/endpoints"
            assert "Authorization" not in req.headers
            gets.append(req.url)
            return httpx.Response(200, json={"data": {
                "id": MODEL, "architecture": {"input_modalities": ["text", "image", "audio"]},
                "endpoints": [{"tag": "fixture", "provider_name": "Fixture", "supported_parameters": [
                    "reasoning", "structured_outputs", "tools",
                ]}],
            }})
        assert req.url.path == "/api/v1/responses" and req.method == "POST"
        assert req.headers["X-OpenRouter-Metadata"] == "enabled"
        body = json.loads(req.content)
        posts.append(body)
        result = outputs.pop(0) if outputs else "hello"
        if result == "fixture timeout":
            raise httpx.ReadTimeout("fixture timeout", request=req)
        if type(result) is int:
            return httpx.Response(result, json={"error": {"message": "private fixture text"}})
        output = result if isinstance(result, list) else [{
            "type": "message", "id": "msg", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": result, "annotations": []}],
        }]
        return httpx.Response(200, json={
            "id": "gen-fixture", "created_at": 1, "object": "response", "model": "fixture/returned",
            "openrouter_metadata": {"endpoints": {"available": [{"provider": "Fixture", "selected": True}]}},
            "status": "completed", "output": output, "usage": {
                "cost": 0, "input_tokens": 12, "output_tokens": 5, "total_tokens": 17,
                "input_tokens_details": {"cache_write_tokens": 0, "cached_tokens": 3},
                "output_tokens_details": {"reasoning_tokens": 2},
            },
        })
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", transport)
    return posts, gets, outputs


async def test_all_operations(wire, tmp_path):
    posts, gets, outputs = wire
    preferences = {"only": ["fixture"], "order": ["fixture"], "allow_fallbacks": False,
                   "require_parameters": True, "data_collection": "deny", "zdr": True,
                   "ignore": ["slow"], "sort": {"by": "price", "partition": "none"},
                   "preferred_max_latency": {"p90": 3, "p99": 8},
                   "preferred_min_throughput": {"p90": 50},
                   "max_price": {"prompt": 0.1, "completion": 0.6}}
    options = {
        "provider": preferences, "reasoning": {"effort": "low"}, "temperature": 0.8,
        "top_p": 0.9, "stop": ["private-stop"], "service_tier": "flex",
        "metadata": {"private-key": "private-value"}, "future-private-name": "private-option",
    }
    path = tmp_path / "usage.jsonl"
    settings = Settings(discord_token="fixture", provider="openrouter", model=MODEL, fast_model=MODEL,
                        openrouter_request_options=options, openrouter_affinity_secret="fixture",
                        routing_classifier_provider="openrouter",
                        routing_classifier_model=MODEL, chat_web_search=False, usage_log_path=str(path))
    client = OpenRouterClient("fixture", settings=settings)
    store = Store.create(":memory:")
    bot = LLM(settings, client=client)
    try:
        await bot.answer(store, Scope(None, 123456, 456789), "fixture", "hello")
        plan = fixed_model_plan(settings)
        await bot._memory_request("summarize_shared", "fixture", {}, plan)
        outputs.append('{"items":[]}')
        await bot._extraction_response(plan, {"turns": []}, ())
        outputs.append('[]')
        await bot._memory_request("extract_server_memory", "fixture", {}, plan)
        classifier_settings = replace(settings, provider="gemini")
        router = SemanticModelRouter(classifier_settings, client, bot.usage)
        info = NS(routing=NS(visible_content="hi", prior_user_request="", anchor_source="", anchor=""),
                  references=(), search_reason="fixture", search_baseline_mode="none", search_mode="none", search_locked=True)
        outputs.append(json.dumps({"level": "low", "codes": ["simple_chat"], "uncertain": False,
                                   "web_need": "none", "web_codes": ["stable_or_contextual"],
                                   "web_uncertain": False}))
        await router.classify(info)
        await OutputRepair(settings, client, bot.usage)._repair_once("fixture", "conservative")
        outputs.append('{"items":[]}')
        await KnowledgeIngestor(bot).ingest("fixture")
    finally:
        await bot.close()
        store.close()
    assert len(posts) == 7 and len(gets) == 1
    assert len(posts[0]["session_id"]) == 64 and "session_id" not in posts[1]
    assert all(p["model"] == MODEL and p["provider"] == preferences and p["store"] is False for p in posts)
    assert all(p["reasoning"] == {"effort": "low"} and p["max_output_tokens"] > 0 for p in posts)
    assert all(p["temperature"] == 0.8 and p["top_p"] == 0.9 and p["service_tier"] == "flex"
               and p["future-private-name"] == "private-option" for p in posts)
    assert posts[0]["stop"] == ["private-stop"]
    assert all("stop" not in p for p in posts[1:])
    assert posts[-1]["text"]["format"]["type"] == "json_schema"
    log = path.read_text()
    assert all(value not in log for value in ("private-key", "private-value", "future-private-name",
                                               "private-option", "private-stop", posts[0]["session_id"]))
    rows = [json.loads(line) for line in log.splitlines()]
    rows = [r for r in rows if "generation_id" in r]
    assert len(rows) == 7 and all(r["actual_model"] == "fixture/returned" and
                                  r["upstream_provider"] == "Fixture" and r["cost_usd"] == 0 and
                                  r["cache_write_tokens"] == 0 and r["total_tokens"] == 17 for r in rows)
    assert all(r["requested_reasoning_effort"] == "low" for r in rows)
    assert rows[0]["openrouter_request_options"] == {
        "provider": {"only_count": 1, "order_count": 1, "ignore_count": 1,
                     "allow_fallbacks": False, "require_parameters": True, "zdr": True,
                     "data_collection": "deny", "other_options": 4},
        "reasoning": {"effort": "low"}, "temperature": 0.8, "top_p": 0.9,
        "service_tier": "flex", "redacted_options": 3,
    }
    assert all(r["openrouter_request_options"]["redacted_options"] == 2 for r in rows[1:])


async def test_required_search_local_continuation(wire, tmp_path):
    posts, gets, outputs = wire
    reasoning = {"type": "reasoning", "id": "rs", "encrypted_content": "opaque", "summary": []}
    call = {"type": "function_call", "id": "fc", "call_id": "call", "name": "echo", "arguments": "{}"}
    outputs.append([reasoning, call])
    registry = LocalToolRegistry()
    registry.register(LocalToolSpec("echo", "Echo", {"type": "object", "properties": {}}), lambda _: {})
    settings = Settings(discord_token="fixture", openrouter_request_options={
        "provider": {"allow_fallbacks": True, "zdr": True, "require_parameters": False},
        "temperature": 0.2, "stop": ["private-stop"],
    })
    client = OpenRouterClient("fixture", settings=settings)
    log = tmp_path / "usage.jsonl"
    usage = UsageLogger(str(log))
    try:
        async def send(request):
            return await usage.request(client, "answer", **request)
        await LocalToolExecutor(registry).run(send, {
            "model": MODEL, "input": "hello", "tools": [{"type": "web_search"}, *registry.schemas()],
            "tool_choice": "required",
        }, provider="openrouter")
    finally:
        await client.close()
    assert len(posts) == 2 and len(gets) == 1
    assert posts[0]["tool_choice"] == {"type": "allowed_tools", "mode": "required",
                                       "tools": [{"type": "openrouter:web_search"}]}
    assert posts[0]["provider"]["require_parameters"] is True
    assert posts[1]["provider"] == {"only": ["fixture"], "order": ["fixture"],
                                    "allow_fallbacks": False, "require_parameters": True, "zdr": True}
    assert all(p["temperature"] == 0.2 and "stop" not in p for p in posts)
    final = json.loads(log.read_text().splitlines()[-1])["openrouter_request_options"]
    assert final["provider"] == {"only_count": 1, "order_count": 1, "allow_fallbacks": False,
                                 "require_parameters": True, "zdr": True}
    assert posts[1]["input"][1:3] == [reasoning, call]
    assert posts[1]["input"][3]["call_id"] == "call" and posts[1]["tool_choice"] == "auto"


@pytest.mark.parametrize("retry_kind", ["text", "raw", "function"])
async def test_local_web_exhaustion_and_tool_free_regeneration(wire, monkeypatch, retry_kind):
    posts, _, outputs = wire
    search = AsyncMock(side_effect=LocalToolError("search_failed"))
    read = AsyncMock(return_value={"text": "fixture web evidence", "untrusted": True})
    echo = AsyncMock(return_value={"value": "fixture local result"})
    monkeypatch.setattr(local_web_tools, "search_web", search)
    monkeypatch.setattr(local_web_tools, "fetch_url", read)
    registry = LocalToolRegistry()
    registry.register(LocalToolSpec("echo", "Echo", {"type": "object", "properties": {}}), echo)

    def call(call_id, name, **arguments):
        return {
            "type": "function_call", "id": f"fc_{call_id}", "call_id": call_id,
            "name": name, "arguments": json.dumps(arguments),
        }

    url = "https://example.org/fixture"
    good_answer = "확인할 수 있었던 내용을 정리했어."
    retry_outputs = {
        "text": good_answer,
        "raw": f"확인 중이야. {GLM_TOOL_TEXT}",
        "function": [call("retry_echo", "echo")],
    }
    outputs.extend([
        [call("search", "search_web", query="fixture")],
        [call("read", "read_url", url=url), call("same_batch", "search_web", query="extra")],
        [call("stale", "read_url", url=url), call("echo", "echo")],
        [
            {"type": "reasoning", "id": "rs", "encrypted_content": "opaque", "summary": [
                {"type": "summary_text", "text": "Search limit reached"},
            ]},
            {"type": "message", "id": "msg", "role": "assistant", "status": "completed",
             "content": [{"type": "output_text", "text": GLM_TOOL_TEXT, "annotations": []}]},
        ],
        retry_outputs[retry_kind],
    ])
    settings = Settings(
        discord_token="fixture", provider="openrouter", model=MODEL, usage_log_path="",
        model_routing_mode="fixed", routing_classifier_mode="active", output_repair_mode="off",
        chat_web_search=True, web_search_backend="local", url_context_backend="local",
        brave_search_api_key="fixture", web_tool_max_calls=2, local_tool_max_rounds=3,
    )
    client = OpenRouterClient("fixture", settings=settings)
    bot = LLM(settings, client=client, classifier_client=NS(close=AsyncMock()))
    token = CURRENT_LOCAL_TOOLS.set(registry)
    store = Store.create(":memory:")
    try:
        def answer():
            return bot.answer(
                store, Scope(None, 123, 456), "fixture", "이번 추석 연휴 시작까지 며칠 남았어?",
                use_memory=False,
            )

        if retry_kind == "text":
            assert await answer() == good_answer
        else:
            error = RawToolProtocolError if retry_kind == "raw" else ToolRoundLimitError
            with pytest.raises(error):
                await answer()
    finally:
        CURRENT_LOCAL_TOOLS.reset(token)
        store.close()
        await bot.close()

    search.assert_awaited_once_with("fixture", "fixture")
    read.assert_awaited_once_with(url)
    echo.assert_awaited_once_with({})
    assert len(posts) == 5
    for request in posts[:2]:
        assert {tool["name"] for tool in request["tools"]} == {"search_web", "read_url", "echo"}
        assert LOCAL_WEB_SEARCH_REQUIRED_POLICY.strip() in request["instructions"]
    assert [tool["name"] for tool in posts[2]["tools"]] == ["echo"]
    assert posts[2]["tool_choice"] == "auto"
    for request in posts[2:]:
        assert LOCAL_WEB_SEARCH_REQUIRED_POLICY.strip() not in request["instructions"]
        assert URL_CONTEXT_POLICY.strip() not in request["instructions"]
    final, retry = posts[-2:]
    assert all("tools" not in request and "tool_choice" not in request for request in (final, retry))
    assert retry["input"] == final["input"]
    assert retry["input"][:len(posts[0]["input"])] == posts[0]["input"]
    assert retry["provider"] == final["provider"]
    assert GLM_TOOL_TEXT not in json.dumps(retry)
    assert "[도구 없이 최종 답변]" in final["instructions"]
    assert retry["instructions"].count("[도구 없이 최종 답변]") == 1
    results = {
        item["call_id"]: json.loads(item["output"])
        for item in retry["input"] if item.get("type") == "function_call_output"
    }
    assert results["read"]["result"]["text"] == "fixture web evidence"
    assert results["echo"]["result"]["value"] == "fixture local result"
    assert results["search"]["result"]["error"] == "search_failed"
    assert results["same_batch"] == results["stale"] == {
        "ok": False, "result": {"error": "web_call_limit"},
    }


@pytest.mark.parametrize("quoted", [
    "```xml\n{call}\n```",
    "~~~xml\n{call}\n~~~",
    "예시: `{call}`",
    "예시:\n> {call}",
    ">>> 예시:\n{call}",
    "예시: “{call}”",
])
async def test_tool_protocol_examples_do_not_trigger_regeneration(wire, quoted):
    posts, _, outputs = wire
    example = quoted.format(call=GLM_TOOL_TEXT)
    outputs.append(example)
    settings = Settings(
        discord_token="fixture", provider="openrouter", model=MODEL,
        usage_log_path="", chat_web_search=False, output_repair_mode="off",
    )
    client = OpenRouterClient("fixture", settings=settings)
    bot = LLM(settings, client=client)
    store = Store.create(":memory:")
    try:
        assert await bot.answer(
            store, Scope(None, 123, 456), "fixture", "도구 호출 텍스트 예시가 뭐야?",
            use_memory=False,
        ) == example
    finally:
        store.close()
        await bot.close()
    assert len(posts) == 1


@pytest.mark.parametrize(("failure", "status"), [(503, 503), ("fixture timeout", 408), (429, 429)])
async def test_no_sdk_retry_or_error_body(wire, failure, status):
    posts, gets, outputs = wire
    outputs.append(failure)
    client = OpenRouterClient("fixture")
    try:
        with pytest.raises(ProviderAPIError) as error:
            await client.responses.create(model=MODEL, input="fixture")
    finally:
        await client.close()
    assert error.value.status_code == status and "private" not in str(error.value)
    assert len(posts) == 1 and not gets


def test_endpoint_support_distinguishes_unknown():
    available = {"endpoints": [{"tag": "a", "supported_parameters": ["tools"]},
                               {"tag": "b", "supported_parameters": []}]}
    assert parameter_support(available, "tools", ["a"]) is True
    assert parameter_support(available, "tools", ["b"]) is False
    assert parameter_support(available, "tools") is None
    assert parameter_support({}, "tools") is None

async def test_media_wire_preserves_reference_labels(wire):
    posts, gets, _ = wire
    client = OpenRouterClient("fixture")
    bot = LLM(Settings(discord_token="fixture", provider="openrouter", model=MODEL,
                       usage_log_path="", chat_web_search=False), client=client)
    store = Store.create(":memory:")
    image = VisualInput(b"fixture", "image/png", "attachment", message_id="image-fixture")
    audio = AudioInput(b"fixture", "audio/wav", "attachment", "reply", "explicit_reply",
                       "audio-fixture", "fixture-author", "test", "reference text", "", "sample.wav", 1)
    visual_token = CURRENT_VISUAL_INPUTS.set((image,))
    audio_token = CURRENT_AUDIO_INPUTS.set((audio,))
    try:
        await bot.answer(store, Scope(None, 1, 2), "test", "hello")
    finally:
        CURRENT_AUDIO_INPUTS.reset(audio_token)
        CURRENT_VISUAL_INPUTS.reset(visual_token)
        store.close()
        await bot.close()
    assert len(posts) == len(gets) == 1
    blocks = [block for msg in posts[0]["input"] if isinstance(msg.get("content"), list)
              for block in msg["content"]]
    assert {"type": "input_audio", "input_audio": {"data": "Zml4dHVyZQ==", "format": "wav"}} in blocks
    assert {"type": "input_image", "image_url": "data:image/png;base64,Zml4dHVyZQ==", "detail": "auto"} in blocks
    assert any("audio-fixture" in block.get("text", "") and "explicit_reply" in block["text"] for block in blocks)


async def test_unknown_media_and_unsupported_effort_stop_before_generation(wire):
    posts, _, _ = wire
    client = OpenRouterClient("fixture")
    try:
        with pytest.raises(ValueError, match="unknown"):
            await client.responses.create(model="fixture-alias", input=[{"role": "user", "content": [
                {"type": "input_image", "image_url": "data:image/png;base64,AA==", "detail": "auto"}]}])
        with pytest.raises(ValueError, match="reasoning effort"):
            await client.responses.create(model=MODEL, input="test", reasoning={"effort": "max"})
    finally:
        await client.close()
    assert not posts

@pytest.mark.parametrize("model", ["openrouter/auto", "openrouter/free", "openrouter/pareto", "@preset/test"])
async def test_automatic_router_rejected(wire, model):
    posts, _, _ = wire
    client = OpenRouterClient("fixture")
    try:
        with pytest.raises(ValueError, match="automatic model routing"):
            await client.responses.create(model=model, input="fixture")
    finally:
        await client.close()
    assert not posts


def test_catalog_variant_keys():
    assert catalog_model_slug("fixture/model:free") == "fixture/model:free"
    assert catalog_model_slug("fixture/model:nitro") == "fixture/model"
    assert catalog_model_slug("fixture/model:floor") == "fixture/model"
    assert catalog_model_slug("fixture/model:exacto") == "fixture/model"
    assert catalog_model_slug("fixture-alias") is None


async def test_required_parameters_override_false(wire):
    posts, _, _ = wire
    settings = Settings(discord_token="fixture", provider="openrouter",
                        openrouter_request_options={"provider": {"require_parameters": False}})
    client = OpenRouterClient("fixture", settings=settings)
    try:
        await client.responses.create(model=MODEL, input="fixture", reasoning={"effort": "low"})
    finally:
        await client.close()
    assert posts[0]["provider"]["require_parameters"] is True


async def test_unknown_answer_media_preserves_text(wire):
    posts, _, _ = wire
    client = OpenRouterClient("fixture")
    bot = LLM(Settings(discord_token="fixture", provider="openrouter", model="fixture-alias",
                       usage_log_path="", chat_web_search=False), client=client)
    store = Store.create(":memory:")
    image = VisualInput(b"fixture", "image/png", "attachment", message_id="image-fixture")
    token = CURRENT_VISUAL_INPUTS.set((image,))
    try:
        await bot.answer(store, Scope(None, 1, 2), "test", "hello")
    finally:
        CURRENT_VISUAL_INPUTS.reset(token)
        store.close()
        await bot.close()
    assert len(posts) == 1
    assert "could not be read" in posts[0]["instructions"]
    assert "input_image" not in json.dumps(posts[0]["input"])


async def test_ambiguous_continuation_stops_before_generation(wire):
    posts, _, _ = wire
    client = OpenRouterClient("fixture")
    try:
        with pytest.raises(ValueError, match="unknown or ambiguous"):
            await client.responses.create(model=MODEL, input="fixture",
                                          _hina_openrouter_selected_provider="Different host")
    finally:
        await client.close()
    assert not posts


@pytest.mark.parametrize(("options", "expected"), [
    ({}, None),
    ({"reasoning": None}, None),
    ({"reasoning": {"effort": "low"}}, {"effort": "low"}),
])
async def test_openrouter_options_reasoning(wire, options, expected):
    posts, _, _ = wire
    settings = Settings(
        discord_token="fixture", provider="openrouter", openrouter_request_options=options,
    )
    client = OpenRouterClient("fixture", settings=settings)
    try:
        await client.responses.create(
            model=MODEL, input="fixture", **operation_options(settings, "answer", MODEL, "fast"),
        )
    finally:
        await client.close()
    assert posts[0].get("reasoning") == expected
    assert ("reasoning" in posts[0]) is ("reasoning" in options)
    assert posts[0].get("provider", {}).get("require_parameters", False) is (expected is not None)


async def test_configured_unsupported_reasoning_stops_before_generation(wire):
    posts, _, _ = wire
    settings = Settings(
        discord_token="fixture", openrouter_request_options={"reasoning": {"effort": "max"}},
    )
    client = OpenRouterClient("fixture", settings=settings)
    try:
        with pytest.raises(ValueError, match="reasoning effort"):
            await client.responses.create(model=MODEL, input="fixture", reasoning={"effort": "low"})
    finally:
        await client.close()
    assert not posts


async def test_openrouter_http_error_trace_records_only_safe_effective_options(wire, tmp_path):
    posts, _, outputs = wire
    outputs.append(400)
    settings = Settings(discord_token="fixture", openrouter_request_options={
        "temperature": 0.8, "metadata": {"private": "sensitive"},
    })
    log = tmp_path / "usage.jsonl"
    client = OpenRouterClient("fixture", settings=settings)
    try:
        with pytest.raises(ProviderAPIError):
            await UsageLogger(str(log)).request(client, "answer", model=MODEL, input="sensitive")
    finally:
        await client.close()
    assert posts[0]["metadata"] == {"private": "sensitive"}
    trace = log.read_text()
    assert "private" not in trace and "sensitive" not in trace
    assert json.loads(trace)["openrouter_request_options"] == {
        "temperature": 0.8, "redacted_options": 1,
    }


async def test_openrouter_answer_applies_options_after_decision_full_fallback(wire, tmp_path):
    posts, _, _ = wire
    log = tmp_path / "usage.jsonl"
    settings = Settings(
        discord_token="fixture", provider="openrouter", openrouter_api_key="fixture", model=MODEL,
        rag_mode="decision", personal_memory_read_mode="decision",
        openrouter_request_options={"temperature": 0.8}, usage_log_path=str(log),
        chat_web_search=False,
    )
    bot = LLM(settings, client=OpenRouterClient("fixture", settings=settings))
    store = Store.create(":memory:")
    try:
        await bot.answer(store, Scope(None, 123, 456), "fixture", "hello")
    finally:
        await bot.close()
        store.close()
    assert len(posts) == 1 and posts[0]["temperature"] == 0.8
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    decision = next(row for row in rows if row["operation"] == "decision.lore")
    assert decision["decision_fallback"] == "full"
    assert decision["decision_reason"] == "unsupported_provider"
    assert "openrouter_request_options" not in decision


async def test_continuation_provider_directory_when_endpoint_missing(wire):
    posts, _, _ = wire
    client = OpenRouterClient("fixture")
    try:
        await client.responses.create(
            model=MODEL, input="fixture", _hina_openrouter_selected_provider="Wafer",
        )
    finally:
        await client.close()
    assert posts[0]["provider"] == {
        "only": ["wafer"], "order": ["wafer"], "allow_fallbacks": False,
    }


@pytest.mark.parametrize(("preferences", "expected"), [
    ({}, ["wafer/eu", "wafer/us"]),
    ({"only": ["wafer/us"]}, ["wafer/us"]),
    ({"only": ["wafer"], "ignore": ["wafer/eu"]}, ["wafer/us"]),
    ({"order": ["wafer/eu"], "allow_fallbacks": False}, ["wafer/eu"]),
])
async def test_continuation_same_provider_variants_preserve_constraints(preferences, expected):
    class Catalog:
        async def model(self, model):
            return {"endpoints": [
                {"tag": "wafer/us", "provider_name": "Wafer"},
                {"tag": "wafer/eu", "provider_name": "Wafer"},
                {"tag": "other", "provider_name": "Other"},
            ]}

    preferences = {**preferences, "zdr": True, "data_collection": "deny"}
    result = await continuation_preferences(Catalog(), MODEL, preferences, "Wafer")
    assert result["only"] == result["order"] == expected
    assert result["allow_fallbacks"] is False
    assert result["zdr"] is True and result["data_collection"] == "deny"
    assert result.get("ignore") == preferences.get("ignore")


async def test_continuation_directory_respects_narrower_restrictions():
    class Catalog:
        async def model(self, model):
            return {}

        async def provider_slug(self, name):
            return "wafer"

    result = await continuation_preferences(
        Catalog(), MODEL, {"only": ["wafer/us"], "ignore": ["wafer/eu"]}, "Wafer",
    )
    assert result["only"] == ["wafer/us"]
    for preferences in ({"only": ["other"]}, {"ignore": ["wafer"]}):
        with pytest.raises(ValueError, match="no longer allowed"):
            await continuation_preferences(Catalog(), MODEL, preferences, "Wafer")


async def test_continuation_cross_provider_name_collision_stops():
    class Catalog:
        async def model(self, model):
            return {"endpoints": [
                {"tag": "wafer", "provider_name": "Wafer"},
                {"tag": "other", "provider_name": "Wafer"},
            ]}

    with pytest.raises(ValueError, match="unknown or ambiguous"):
        await continuation_preferences(Catalog(), MODEL, {}, "Wafer")
