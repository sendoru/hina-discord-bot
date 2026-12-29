"""Execution schemas remain authoritative even when a provider cannot enforce them."""

from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from hina_bot.ai.local_tool_schema import strict_wire_tools
from hina_bot.ai.local_tools import (
    LocalToolCall,
    LocalToolExecutor,
    LocalToolRegistry,
    LocalToolSpec,
    extract_local_tool_calls,
)
from hina_bot.ai.providers import _gemini_output

SCHEMA = {
    "type": "object",
    "properties": {
        "mode": {"type": "string", "enum": ["read", "list"]},
        "limit": {"type": "integer", "minimum": 1, "maximum": 5},
        "flag": {"type": "boolean"},
        "query": {"type": "string", "minLength": 1, "maxLength": 5},
        "filters": {"type": "array", "minItems": 1, "maxItems": 2, "items": {
            "type": "object", "properties": {
                "id": {"type": "string", "pattern": "^[0-9]+$"},
                "optional": {"type": "string"},
            }, "required": ["id"], "additionalProperties": False,
        }},
    },
    "required": ["mode"],
    "additionalProperties": False,
}


def registry(handler):
    result = LocalToolRegistry()
    result.register(LocalToolSpec("fixture", "Test tool", deepcopy(SCHEMA)), handler)
    return result


@pytest.mark.parametrize("args,expected", [
    ({}, "missing required fields: mode"),
    ({"mode": "secret"}, "must match declared enum"),
    ({"mode": "read", "secret_input": "private"}, "unknown fields present"),
    ({"mode": "read", "limit": True}, "expected integer"),
    ({"mode": "read", "limit": 1.0}, "expected integer"),
    ({"mode": "read", "limit": 0}, "minimum=1"),
    ({"mode": "read", "limit": 6}, "maximum=5"),
    ({"mode": "read", "flag": 0}, "expected boolean"),
    ({"mode": "read", "query": ""}, "minLength=1"),
    ({"mode": "read", "query": "private"}, "maxLength=5"),
    ({"mode": "read", "filters": []}, "minItems=1"),
    ({"mode": "read", "filters": [{}, {}, {}]}, "maxItems=2"),
    ({"mode": "read", "filters": [{}]}, "missing required fields: id"),
    ({"mode": "read", "filters": [{"id": "private"}]}, "must match declared pattern"),
    ({"mode": "read", "filters": [{"id": "1", "secret_input": "private"}]},
     "unknown fields present"),
    ({"mode": "read", "limit": None}, "expected integer"),
])
async def test_invalid_arguments_never_execute_handler(args, expected):
    handler = AsyncMock()
    result = await registry(handler).execute(LocalToolCall("1", "fixture", args))
    handler.assert_not_called()
    assert result.output["error"] == "invalid_arguments"
    assert expected in result.output["detail"]
    assert "private" not in result.output["detail"]
    assert "secret" not in result.output["detail"]


@pytest.mark.parametrize("arguments", [None, "", [], "null", "[]", "bad JSON"])
async def test_malformed_calls_never_execute_handler(arguments):
    handler = AsyncMock()
    call, = extract_local_tool_calls(NS(output=[{
        "type": "function_call", "call_id": "1", "name": "fixture", "arguments": arguments,
    }]))
    result = await registry(handler).execute(call)
    assert result.is_error and result.output["error"] == "invalid_arguments"
    handler.assert_not_called()


@pytest.mark.parametrize("arguments", [None, [], "", False, 0])
def test_gemini_does_not_turn_malformed_arguments_into_empty_object(arguments):
    response = _gemini_output({"steps": [{
        "type": "function_call", "id": "1", "name": "fixture", "arguments": arguments,
    }]})
    call, = extract_local_tool_calls(response)
    assert call.error_code == "invalid_arguments"


def test_unsupported_canonical_constraints_fail_at_declaration():
    with pytest.raises(ValueError, match="Unsupported local tool schema keyword"):
        LocalToolSpec("fixture", "Test tool", {"type": "object", "oneOf": []})


def test_strict_projection_keeps_canonical_schema_unmodified():
    reg = registry(lambda args: args)
    tools = reg.schemas()
    original = deepcopy(tools)
    projected, names = strict_wire_tools(tools, enabled=True)
    schema = projected[0]["parameters"]
    assert names == {"fixture"} and projected[0]["strict"] is True
    assert set(schema["required"]) == set(SCHEMA["properties"])
    assert schema["properties"]["mode"] == SCHEMA["properties"]["mode"]
    assert schema["properties"]["limit"] == {"type": ["integer", "null"], "minimum": 1, "maximum": 5}
    item = schema["properties"]["filters"]["items"]
    assert item["required"] == ["id", "optional"]
    assert item["properties"]["optional"]["type"] == ["string", "null"]
    assert original == tools == reg.schemas()
    assert strict_wire_tools(tools, enabled=False) == (tools, frozenset())


def test_nullable_enum_and_open_object_strict_compatibility():
    tools = [
        {"type": "function", "name": "closed", "parameters": {
            "type": "object", "properties": {"mode": {"type": "string", "enum": ["read"]}},
            "additionalProperties": False,
        }},
        {"type": "function", "name": "open", "parameters": {"type": "object"}},
    ]
    projected, names = strict_wire_tools(tools, enabled=True, explicit_nonstrict=True)
    assert names == {"closed"}
    assert projected[0]["parameters"]["properties"]["mode"] == {
        "type": ["string", "null"], "enum": ["read", None],
    }
    assert projected[1] == {**tools[1], "strict": False}


async def test_strict_null_normalization_is_execution_only():
    handler = AsyncMock(side_effect=lambda args: args)
    reg = registry(handler)
    arguments = {"mode": "read", "limit": None, "flag": False, "query": None,
                 "filters": [{"id": "1", "optional": None}]}
    response = NS(output=[{
        "type": "function_call", "call_id": "1", "name": "fixture", "arguments": arguments,
    }], _hina_strict_tools=frozenset({"fixture"}))
    send = AsyncMock(side_effect=[response, NS(output=[])])
    await LocalToolExecutor(reg).run(send, {"input": [], "tools": reg.schemas()}, provider="openai")
    handler.assert_awaited_once_with({"mode": "read", "flag": False, "filters": [{"id": "1"}]})
    assert response.output[0]["arguments"] == arguments
    assert reg.schemas()[0]["parameters"] == SCHEMA
    for invalid in ({"mode": None}, {"mode": "read", "unknown_field": None}):
        assert (await reg.execute(LocalToolCall("2", "fixture", invalid), strict=True)).is_error
    assert (await reg.execute(LocalToolCall("3", "fixture", arguments))).is_error
    assert handler.await_count == 1


@pytest.mark.parametrize("model,expected", [
    ("gpt-5.4-mini", True), ("unknown-model", False),
])
async def test_native_openai_strict_wire_and_replay(model, expected):
    import json

    import httpx

    from hina_bot.ai.providers import OpenAIClient

    payloads = []
    arguments = json.dumps({"mode": "read", "limit": None})
    original_call = {"type": "function_call", "id": "fc_1", "call_id": "1",
                     "name": "fixture", "arguments": arguments}

    def wire(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": f"resp_{len(payloads)}", "created_at": 1, "object": "response",
            "model": model, "status": "completed",
            "output": [original_call] if len(payloads) == 1 else [],
        })

    handler = AsyncMock(side_effect=lambda args: args)
    reg = registry(handler)
    async with OpenAIClient(api_key="fixture", http_client=httpx.AsyncClient(
        transport=httpx.MockTransport(wire),
    )) as client:
        await LocalToolExecutor(reg).run(
            lambda request: client.responses.create(**request),
            {"model": model, "input": "query", "tools": reg.schemas()}, provider="openai",
        )
    assert payloads[0]["tools"][0]["strict"] is expected
    assert payloads[1]["input"][1] == original_call
    if expected:
        handler.assert_awaited_once_with({"mode": "read"})
        assert payloads[0]["tools"][0]["parameters"]["properties"]["limit"]["type"] == [
            "integer", "null",
        ]
    else:
        handler.assert_not_called()
        assert payloads[0]["tools"][0]["parameters"] == SCHEMA
    assert reg.schemas()[0]["parameters"] == SCHEMA


@pytest.mark.parametrize("model,extra,choice,expected", [
    ("gemini-3.8-flash", [], "auto", "validated"),
    ("models/gemini-4-preview", [], None, "validated"),
    ("gemini-2.5-flash", [], "auto", None),
    ("gemini-3.8-flash", [{"type": "web_search"}], "auto", None),
    ("gemini-3.8-flash", [{"type": "code_execution"}], "auto", None),
    ("gemini-3.8-flash", [], "required", None),
    ("gemini-3.8-flash", [], "none", "none"),
])
async def test_gemini_validated_only_on_compatible_auto_function_requests(model, extra, choice, expected):
    import json

    import httpx

    from hina_bot.ai.providers import _GeminiResponses

    payloads = []

    def wire(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json={"status": "completed", "steps": [], "usage": {}})

    reg = registry(lambda args: args)
    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as http:
        adapter = _GeminiResponses(http)
        await adapter.create(model=model, input="query",
                             tools=[*extra, *reg.schemas()], tool_choice=choice)
        await adapter.create(model=model, input="final", tool_choice="none")
    assert payloads[0]["generation_config"].get("tool_choice") == expected
    assert reg.schemas()[0] in payloads[0]["tools"]
    assert "tools" not in payloads[1]
    assert payloads[1]["generation_config"]["tool_choice"] == "none"
