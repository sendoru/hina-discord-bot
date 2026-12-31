import json
from contextlib import closing
from types import SimpleNamespace as NS

import httpx
import pytest

from hina_bot.ai.local_tools import LocalToolExecutor, LocalToolRegistry, LocalToolSpec
from hina_bot.ai.provider_contract import operation_options, stored_interaction_id
from hina_bot.ai.providers import ProviderAPIError, _GeminiResponses
from hina_bot.ai.reference_context_blocks import PDFReferenceText
from hina_bot.ai.usage import UsageLogger
from hina_bot.core.config import Settings
from hina_bot.core.runtime_config import RuntimeSettings
from hina_bot.core.store import Store


def test_flex_environment_and_runtime_persistence(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "fixture")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    monkeypatch.setenv("GEMINI_SERVICE_TIER", "flex")
    monkeypatch.delenv("GEMINI_FLEX_ENABLED", raising=False)
    assert not Settings.load().gemini_flex_enabled
    monkeypatch.setenv("GEMINI_FLEX_ENABLED", "true")
    base = Settings.load()
    assert base.gemini_flex_enabled
    with closing(Store.create(":memory:")) as store:
        runtime = RuntimeSettings(base, store)
        runtime.set_text("GEMINI_FLEX_ENABLED", "off")
        assert not runtime.gemini_flex_enabled
        assert not RuntimeSettings(base, store).gemini_flex_enabled
        with pytest.raises(ValueError):
            runtime.set_text("GEMINI_FLEX_ENABLED", "flex")
    monkeypatch.setenv("GEMINI_FLEX_ENABLED", "typo")
    with pytest.raises(ValueError, match="GEMINI_FLEX_ENABLED"):
        Settings.load()


@pytest.mark.parametrize("provider", ["gemini", "openai", "openrouter"])
@pytest.mark.parametrize("domain", ["answer", "memory", "knowledge", "classifier", "output_repair"])
@pytest.mark.parametrize("enabled", [False, True])
def test_flex_scope(provider, domain, enabled):
    settings = NS(provider=provider, gemini_flex_enabled=enabled)
    options = operation_options(settings, domain, "fixture", "fixed")
    eligible = enabled and provider == "gemini" and domain in {"answer", "memory", "knowledge"}
    assert options.get("service_tier") == ("flex" if eligible else None)


def answer(parts, *, usage=None, finish="STOP"):
    return {
        "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": finish}],
        "usageMetadata": usage or {},
    }


async def test_flex_wire_and_standard_path_are_separate():
    calls = []

    def capture(request):
        body = json.loads(request.content)
        calls.append((request.url.path, body))
        if request.url.path.endswith(":generateContent"):
            return httpx.Response(200, json=answer([{"text": "OK"}]),
                                  headers={"x-gemini-service-tier": "flex"})
        return httpx.Response(200, json={"status": "completed", "steps": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as http:
        adapter = _GeminiResponses(http, settings=NS(gemini_flex_enabled=True))
        a = await adapter.create(model="models/gemini-3.8-flash", service_tier="flex",
                                 input="hello", instructions="system", max_output_tokens=100)
        b = await adapter.create(model="gemini-3.8-flash", input="hello")
    assert calls[0] == ("/v1beta/models/gemini-3.8-flash:generateContent", {
        "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
        "store": False, "serviceTier": "flex",
        "generationConfig": {"thinkingConfig": {"thinkingLevel": "LOW"}, "maxOutputTokens": 100},
        "systemInstruction": {"parts": [{"text": "system"}]},
    })
    assert calls[1][0] == "/v1beta/interactions"
    assert "serviceTier" not in calls[1][1] and "service_tier" not in calls[1][1]
    assert a._hina_gemini_actual_service_tier == "flex"
    assert a.output_text == "OK" and a._hina_gemini_api == "generate_content"
    assert b._hina_gemini_api == "interactions"
    assert stored_interaction_id(a) == ""


async def test_flex_parallel_function_calls_replay_opaque_parts_and_pdf():
    bodies = []
    first_parts = [
        {"text": "private thought", "thought": True, "thoughtSignature": "opaque-a"},
        {"functionCall": {"name": "echo", "args": {"text": "a"}}, "thoughtSignature": "opaque-b"},
        {"functionCall": {"id": "provider-id", "name": "echo", "args": {"text": "b"}}},
    ]
    second_parts = [{"functionCall": {"name": "echo", "args": {"text": "c"}},
                     "thoughtSignature": "opaque-c"}]
    replies = [first_parts, second_parts, [{"text": "done"}]]
    registry = LocalToolRegistry()
    spec = LocalToolSpec("echo", "Echo", {
        "type": "object", "properties": {"text": {"type": "string"}},
        "required": ["text"], "additionalProperties": False,
    })
    registry.register(spec, lambda args: args)

    def capture(request):
        assert request.url.path.endswith(":generateContent")
        body = json.loads(request.content)
        bodies.append(body)
        return httpx.Response(200, json=answer(replies[len(bodies) - 1]))

    async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as http:
        adapter = _GeminiResponses(http, settings=NS(gemini_pdf_scope="all"))
        req = {
            "model": "gemini-3.8-flash", "service_tier": "flex", "store": True,
            "tools": registry.schemas(),
            "input": [{"role": "user", "content": [
                PDFReferenceText(type="input_text", text="reference"),
                {"type": "input_text", "text": "current"},
            ]}],
        }

        async def send(req):
            return await adapter.create(**req)

        result = await LocalToolExecutor(registry, max_rounds=2).run(send, req, provider="gemini")

    assert result.local_calls == 3
    assert result.response.output_text == "done"
    assert all(b["serviceTier"] == "flex" and b["store"] for b in bodies)
    assert bodies[0]["tools"][0]["functionDeclarations"][0]["parametersJsonSchema"] == spec.parameters
    assert bodies[0]["toolConfig"]["functionCallingConfig"]["mode"] == "VALIDATED"
    assert bodies[2]["toolConfig"]["functionCallingConfig"]["mode"] == "NONE"
    initial = bodies[0]["contents"]
    assert initial[0]["parts"][0]["inlineData"]["mimeType"] == "application/pdf"
    assert initial[0]["parts"][-1] == {"text": "current"}
    # Replay signed parts unchanged, without fabricated provider IDs.
    assert bodies[1]["contents"][:1] == initial
    assert bodies[1]["contents"][1] == {"role": "model", "parts": first_parts}
    results = bodies[1]["contents"][2]["parts"]
    assert results[0]["functionResponse"]["name"] == "echo"
    assert "id" not in results[0]["functionResponse"]
    assert results[1]["functionResponse"]["id"] == "provider-id"
    assert bodies[2]["contents"][:3] == bodies[1]["contents"]
    assert bodies[2]["contents"][3]["parts"] == second_parts
    assert "private thought" not in result.responses[0].output_text
    assert all(stored_interaction_id(reply) == "" for reply in result.responses)


async def test_flex_media_tool_mapping_and_native_evidence():
    bodies = []
    def capture(request):
        bodies.append(json.loads(request.content))
        data = answer([{"text": "result"}], usage={"serviceTier": "flex"})
        data["candidates"][0]["groundingMetadata"] = {
            "webSearchQueries": ["fixture"],
            "groundingChunks": [{"web": {"uri": "https://example.org", "title": "example"}}],
        }
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as http:
        adapter = _GeminiResponses(http)
        result = await adapter.create(
            model="gemini-3.8-flash", service_tier="flex", input=[{"role": "user", "content": [
                {"type": "input_image", "image_url": "data:image/png;base64,AAAA", "resolution": "low"},
                {"type": "input_audio", "audio_url": "data:audio/ogg;base64,AAAA", "_hina_audio_limit": 15},
                {"type": "input_video", "video_url": "data:video/mp4;base64,AAAA", "_hina_video_limit": 30},
            ]}],
            tools=[{"type": "web_search"}, {"type": "url_context"},
                   {"type": "function", "name": "get_message_media"}],
        )
    parts = bodies[0]["contents"][0]["parts"]
    assert [p["inlineData"]["mimeType"] for p in parts] == ["image/png", "audio/ogg", "video/mp4"]
    assert parts[0]["mediaResolution"]["level"] == "MEDIA_RESOLUTION_LOW"
    assert parts[1]["audioMetadata"]["endOffset"] == "15s"
    assert parts[2]["videoMetadata"]["endOffset"] == "30s"
    assert parts[2]["mediaProcessing"] == "STATIC"
    assert bodies[0]["tools"] == [{"googleSearch": {}}, {"urlContext": {}}]
    assert result._hina_web_search_calls == 1
    assert "example.org" in result.output_text
    assert result._hina_gemini_actual_service_tier == "flex"


@pytest.mark.parametrize("status,actual", [(200, "standard"), (200, "unknown"), (503, "unknown")])
async def test_flex_usage_actual_tier_and_no_automatic_standard_fallback(tmp_path, status, actual):
    path = tmp_path / "usage.jsonl"
    logger = UsageLogger(str(path))
    requests = []

    def capture(request):
        requests.append(request)
        if status != 200:
            return httpx.Response(status, json={"error": {"status": "UNAVAILABLE"}})
        return httpx.Response(200, json=answer([{"text": "OK"}], usage={
            "promptTokenCount": 100, "candidatesTokenCount": 5,
            "thoughtsTokenCount": 15, "totalTokenCount": 120,
            "cachedContentTokenCount": 20,
            **({"serviceTier": actual} if actual != "unknown" else {}),
        }))

    async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as http:
        client = NS(provider_name="gemini", responses=_GeminiResponses(http))
        kwargs = {"model": "gemini-3.8-flash", "service_tier": "flex", "input": "private input"}
        if status == 200:
            await logger.request(client, "answer", **kwargs)
        else:
            with pytest.raises(ProviderAPIError):
                await logger.request(client, "answer", **kwargs)
    logger.close()
    assert len(requests) == 1
    row = json.loads(path.read_text())
    assert row["gemini_api"] == "generate_content"
    assert row["gemini_requested_service_tier"] == "flex"
    assert row["gemini_actual_service_tier"] == actual
    assert "private input" not in path.read_text()
    if status == 200:
        assert row["input_tokens"] == 100
        assert row["total_tokens"] == 120
        assert row["reasoning_tokens"] == 15
        assert row["cached_tokens"] == 20
