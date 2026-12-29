import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from hina_bot.ai.local_tools import (
    CURRENT_LOCAL_TOOLS,
    LocalMediaOutput,
    LocalToolCall,
    LocalToolError,
    LocalToolExecutor,
    LocalToolRegistry,
    LocalToolSpec,
    ToolRoundLimitError,
    extract_local_tool_calls,
    fresh_gemini_final_request,
)
from hina_bot.ai.providers import _gemini_input
from hina_bot.ai.runtime_llm import LLM
from hina_bot.core.config import Settings
from hina_bot.core.routing import Scope
from hina_bot.core.store import Store


def spec():
    return LocalToolSpec(
        name="echo",
        description="Echo one string.",
        parameters={
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
        },
    )


def function_response(call_id="call_1", arguments='{"value":"hello"}'):
    return NS(
        status="completed",
        output_text="",
        output=[
            NS(
                type="function_call",
                id=call_id,
                call_id=call_id,
                name="echo",
                arguments=arguments,
            )
        ],
    )


def final_response(text="done"):
    return NS(status="completed", output_text=text, output=[])


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [False, True])
async def test_gemini_media_tool_native_result_and_fresh_recovery(stored):
    registry = LocalToolRegistry()
    media = ({"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
             {"type": "input_audio", "audio_url": "data:audio/wav;base64,BBBB", "_hina_audio_limit": 2})
    registry.register(
        LocalToolSpec("get_message_media", "media", {"type": "object", "properties": {}}),
        lambda _: LocalMediaOutput({"message_id": "20"}, media),
    )
    call = function_response()
    call.output[0].name = "get_message_media"
    call._hina_gemini_api = "interactions"
    if stored:
        call._hina_interaction_id = "stored"
    requests = []
    async def send(request):
        requests.append(request)
        return call if len(requests) == 1 else final_response()
    initial = {"model": "gemini-3.8-flash", "input": [{"role": "user", "content": "question"}],
               "tools": registry.schemas(), "tool_choice": "auto"}
    result = await LocalToolExecutor(registry).run(send, initial, provider="gemini")
    steps = _gemini_input(requests[1]["input"])
    native = next(step for step in steps if step["type"] == "function_result")
    assert native["result"][1] == {"type": "image", "mime_type": "image/png", "data": "AAAA"}
    assert native["result"][2] == {"type": "audio", "mime_type": "audio/wav", "data": "BBBB",
                                    "processing": {"type": "static", "end_offset": "2s"}}
    assert "AAAA" not in native["result"][0]["text"]
    recovery = fresh_gemini_final_request(initial, requests[1], result.response,
                                          result.recovery_evidence)
    assert "previous_interaction_id" not in recovery
    blocks = _gemini_input(recovery["input"])[0]["content"]
    assert any(block["type"] == "image" and block["data"] == "AAAA" for block in blocks)
    assert "AAAA" not in blocks[0]["text"]


@pytest.mark.asyncio
async def test_unverified_gemini_media_call_never_runs_handler():
    registry = LocalToolRegistry()
    handler = AsyncMock(return_value={"unexpected": True})
    registry.register(LocalToolSpec("get_message_media", "media", {"type": "object"}), handler)
    call = function_response()
    call.output[0].name = "get_message_media"
    call._hina_gemini_api = "unknown"
    send = AsyncMock(side_effect=[call, final_response()])
    await LocalToolExecutor(registry).run(
        send, {"model": "gemini-3.8-flash", "input": [], "tools": registry.schemas()}, provider="gemini",
    )
    handler.assert_not_awaited()
    assert "unsupported_provider" in str(send.await_args_list[1].args[0]["input"])


def test_registry_exposes_only_explicit_function_schemas():
    registry = LocalToolRegistry()
    registry.register(spec(), lambda arguments: arguments)

    assert registry.schemas() == [{
        "type": "function",
        "name": "echo",
        "description": "Echo one string.",
        "parameters": {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
        },
    }]


def test_extract_local_tool_calls_rejects_non_object_arguments():
    response = function_response(arguments='["not", "an", "object"]')

    calls = extract_local_tool_calls(response)

    assert calls == (
        LocalToolCall("call_1", "echo", None, "invalid_arguments"),
    )


@pytest.mark.asyncio
async def test_registry_executes_sync_and_async_handlers():
    registry = LocalToolRegistry()
    registry.register(spec(), lambda arguments: {"value": arguments["value"]})

    result = await registry.execute(LocalToolCall("1", "echo", {"value": "sync"}))
    assert not result.is_error
    assert result.output == {"value": "sync"}

    async_registry = LocalToolRegistry()

    async def handler(arguments):
        return {"value": arguments["value"]}

    async_registry.register(spec(), handler)
    async_result = await async_registry.execute(
        LocalToolCall("2", "echo", {"value": "async"})
    )
    assert not async_result.is_error
    assert async_result.output == {"value": "async"}


@pytest.mark.asyncio
async def test_registry_fails_closed_without_leaking_handler_exception():
    registry = LocalToolRegistry()

    def handler(_arguments):
        raise RuntimeError("secret database path")

    registry.register(spec(), handler)

    result = await registry.execute(LocalToolCall("1", "echo", {"value": "x"}))

    assert result.is_error
    assert result.output == {"error": "internal_tool_error"}
    assert "secret" not in json.dumps(result.provider_input())


@pytest.mark.asyncio
async def test_expected_tool_error_exposes_only_safe_code():
    registry = LocalToolRegistry()

    def handler(_arguments):
        raise LocalToolError("out_of_range")

    registry.register(spec(), handler)

    result = await registry.execute(LocalToolCall("1", "echo", {"value": "x"}))

    assert result.is_error
    assert result.output == {"error": "out_of_range"}


@pytest.mark.asyncio
async def test_executor_replays_reasoning_item_before_function_result():
    registry = LocalToolRegistry()
    registry.register(spec(), lambda arguments: {"echo": arguments["value"]})
    executor = LocalToolExecutor(registry)
    requests = []
    responses = [
        NS(
            status="completed",
            output_text="",
            output=[
                {
                    "type": "reasoning",
                    "id": "reasoning_1",
                    "summary": [],
                },
                NS(
                    type="function_call",
                    id="call_1",
                    call_id="call_1",
                    name="echo",
                    arguments='{"value":"hello"}',
                ),
            ],
        ),
        final_response(),
    ]

    async def send(request):
        requests.append(request)
        return responses[len(requests) - 1]

    await executor.run(send, {"model": "test", "input": "hello"})

    followup = requests[1]["input"]
    assert followup[-3] == {
        "type": "reasoning",
        "id": "reasoning_1",
        "summary": [],
    }
    assert followup[-2]["type"] == "function_call"
    assert followup[-1]["type"] == "function_call_output"
    assert "name" not in followup[-1]


@pytest.mark.asyncio
async def test_executor_runs_function_and_appends_provider_neutral_result():
    registry = LocalToolRegistry()
    registry.register(spec(), lambda arguments: {"echo": arguments["value"]})
    executor = LocalToolExecutor(registry)
    requests = []
    responses = [function_response(), final_response("finished")]

    async def send(request):
        requests.append(request)
        return responses[len(requests) - 1]

    result = await executor.run(
        send,
        {
            "model": "test",
            "input": [{"role": "user", "content": "hello"}],
            "tools": registry.schemas(),
            "tool_choice": "auto",
        },
    )

    assert result.response.output_text == "finished"
    assert result.local_calls == 1
    assert len(result.responses) == 2
    followup = requests[1]
    assert followup["tool_choice"] == "auto"
    assert followup["input"][-2] == {
        "type": "function_call",
        "call_id": "call_1",
        "name": "echo",
        "arguments": '{"value":"hello"}',
    }
    tool_output = followup["input"][-1]
    assert tool_output["type"] == "function_call_output"
    assert tool_output["call_id"] == "call_1"
    assert json.loads(tool_output["output"]) == {
        "ok": True,
        "result": {"echo": "hello"},
    }


@pytest.mark.asyncio
async def test_executor_uses_gemini_previous_interaction_for_tool_result():
    registry = LocalToolRegistry()
    registry.register(spec(), lambda arguments: {"echo": arguments["value"]})
    executor = LocalToolExecutor(registry)
    requests = []
    first = function_response()
    first._hina_interaction_id = "int_1"
    first._hina_interaction_steps = ({
        "type": "function_call",
        "id": "call_1",
        "name": "echo",
        "arguments": {"value": "hello"},
    },)
    responses = [first, final_response("finished")]

    async def send(request):
        requests.append(request)
        return responses[len(requests) - 1]

    await executor.run(
        send,
        {
            "model": "test",
            "input": [{"role": "user", "content": "hello"}],
            "tools": registry.schemas(),
            "tool_choice": "auto",
            "store": True,
        },
    )

    followup = requests[1]
    assert followup["previous_interaction_id"] == "int_1"
    assert followup["input"] == [{
        "type": "function_call_output",
        "call_id": "call_1",
        "name": "echo",
        "output": '{"ok":true,"result":{"echo":"hello"}}',
    }]


@pytest.mark.asyncio
async def test_executor_replays_raw_gemini_steps_when_stateless():
    registry = LocalToolRegistry()
    registry.register(spec(), lambda arguments: {"echo": arguments["value"]})
    executor = LocalToolExecutor(registry)
    requests = []
    first = function_response()
    first._hina_interaction_id = ""
    first._hina_interaction_steps = (
        {"type": "thought", "signature": "sig", "summary": []},
        {
            "type": "function_call",
            "id": "call_1",
            "name": "echo",
            "arguments": {"value": "hello"},
        },
    )
    responses = [first, final_response("finished")]

    async def send(request):
        requests.append(request)
        return responses[len(requests) - 1]

    await executor.run(
        send,
        {
            "model": "test",
            "input": [{"role": "user", "content": "hello"}],
            "tools": registry.schemas(),
            "tool_choice": "auto",
            "store": False,
        },
    )

    followup = requests[1]
    assert "previous_interaction_id" not in followup
    assert followup["input"][1:3] == list(first._hina_interaction_steps)
    assert followup["input"][-1]["name"] == "echo"


@pytest.mark.asyncio
async def test_executor_returns_unknown_tool_error_to_model():
    registry = LocalToolRegistry()
    executor = LocalToolExecutor(registry)
    requests = []
    responses = [
        NS(
            status="completed",
            output_text="",
            output=[
                NS(
                    type="function_call",
                    id="call_1",
                    call_id="call_1",
                    name="missing",
                    arguments="{}",
                )
            ],
        ),
        final_response(),
    ]

    async def send(request):
        requests.append(request)
        return responses[len(requests) - 1]

    await executor.run(send, {"model": "test", "input": "hello"})

    output = json.loads(requests[1]["input"][-1]["output"])
    assert output == {
        "ok": False,
        "result": {"error": "unknown_tool"},
    }


@pytest.mark.asyncio
async def test_executor_stops_after_bounded_tool_rounds():
    registry = LocalToolRegistry()
    registry.register(spec(), lambda arguments: arguments)
    executor = LocalToolExecutor(registry, max_rounds=1)

    requests = []

    async def send_ignoring_missing_tools(request):
        requests.append(request)
        return function_response()

    with pytest.raises(ToolRoundLimitError):
        await executor.run(send_ignoring_missing_tools, {
            "model": "test", "input": "hello", "tools": registry.schemas(),
        })
    assert "tools" not in requests[-1]



@pytest.mark.asyncio
async def test_executor_finishes_with_tool_free_answer_at_round_limit():
    registry = LocalToolRegistry()
    executed = []
    registry.register(spec(), lambda arguments: executed.append(arguments) or arguments)
    executor = LocalToolExecutor(registry, max_rounds=2)
    requests = []
    responses = [
        function_response(call_id="call_1"),
        function_response(call_id="call_2"),
        final_response("I cannot verify the earlier name."),
    ]

    async def send(request):
        requests.append(request)
        return responses[len(requests) - 1]

    original = {
        "model": "test",
        "input": [{"role": "user", "content": "what was the earlier name?"}],
        "instructions": "Original instructions.\nForce an echo call.",
        "tools": registry.schemas(),
        "tool_choice": "auto",
    }
    result = await executor.run(send, original, tool_instructions=("Force an echo call.",))

    assert result.response.output_text == "I cannot verify the earlier name."
    assert result.local_calls == 2
    assert len(result.responses) == 3
    assert len(executed) == 2
    assert requests[1]["tools"] == registry.schemas()
    assert requests[1]["tool_choice"] == "auto"
    assert "tools" not in requests[2]
    assert "tool_choice" not in requests[2]
    assert "Original instructions." in requests[2]["instructions"]
    assert "Force an echo call." in requests[1]["instructions"]
    assert "Force an echo call." not in requests[2]["instructions"]
    assert "더 이상 도구를 호출하지 말고" in requests[2]["instructions"]
    assert json.loads(requests[2]["input"][-1]["output"])["ok"] is True
    # The executor must never mutate the input request provided by its caller.
    assert original["tool_choice"] == "auto"
    assert original["tools"] == registry.schemas()


@pytest.mark.asyncio
async def test_executor_finishes_after_tool_budget_exhausted():
    registry = LocalToolRegistry()
    attempts = []

    def exhausted(_arguments):
        attempts.append(1)
        raise LocalToolError("budget_exhausted")

    registry.register(spec(), exhausted)
    executor = LocalToolExecutor(registry, max_rounds=1)
    requests = []

    async def send(request):
        requests.append(request)
        return function_response() if len(requests) == 1 else final_response("Unknown.")

    result = await executor.run(send, {
        "model": "test", "input": "question", "tools": registry.schemas(),
        "tool_choice": "auto",
    })

    assert result.response.output_text == "Unknown."
    assert result.local_calls == 1
    assert attempts == [1]
    assert "tools" not in requests[1]
    assert json.loads(requests[1]["input"][-1]["output"]) == {
        "ok": False, "result": {"error": "budget_exhausted"},
    }


@pytest.mark.asyncio
async def test_executor_tool_free_final_preserves_stored_gemini_state():
    registry = LocalToolRegistry()
    registry.register(spec(), lambda arguments: arguments)
    executor = LocalToolExecutor(registry, max_rounds=1)
    first = function_response()
    first._hina_interaction_id = "int_previous"
    first._hina_gemini_api = "interactions"
    requests = []

    async def send(request):
        requests.append(request)
        return first if len(requests) == 1 else final_response("Finished.")

    result = await executor.run(send, {
        "model": "test", "input": "question", "store": True,
        "tools": registry.schemas(), "tool_choice": "auto",
    })

    assert result.response.output_text == "Finished."
    followup = requests[-1]
    assert followup["previous_interaction_id"] == "int_previous"
    assert "_hina_gemini_api" not in followup
    assert followup["store"] is True
    assert len(followup["input"]) == 1
    assert followup["input"][0]["name"] == "echo"
    assert "tools" not in followup


@pytest.mark.asyncio
async def test_executor_tool_free_final_preserves_stateless_gemini_steps():
    registry = LocalToolRegistry()
    registry.register(spec(), lambda arguments: arguments)
    executor = LocalToolExecutor(registry, max_rounds=1)
    first = function_response()
    first._hina_interaction_id = ""
    first._hina_gemini_api = "interactions"
    first._hina_interaction_steps = (
        {"type": "thought", "signature": "sig", "summary": []},
        {"type": "function_call", "id": "call_1", "name": "echo",
         "arguments": {"value": "hello"}},
    )
    requests = []

    async def send(request):
        requests.append(request)
        return first if len(requests) == 1 else final_response("Finished.")

    await executor.run(send, {
        "model": "test", "input": [{"role": "user", "content": "hello"}],
        "store": False, "tools": registry.schemas(), "tool_choice": "auto",
    })

    followup = requests[-1]
    assert "_hina_gemini_api" not in followup
    assert "previous_interaction_id" not in followup
    assert followup["input"][1:3] == list(first._hina_interaction_steps)
    assert followup["input"][-1]["type"] == "function_call_output"
    assert "tools" not in followup


@pytest.mark.asyncio
async def test_answer_auto_executes_request_scoped_local_tool():
    registry = LocalToolRegistry()
    roster_spec = LocalToolSpec(
        name="get_current_channel_members",
        description="current channel members",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
    )
    registry.register(
        roster_spec,
        lambda _arguments: {
            "count": 1,
            "members": [{
                "user_id": "200",
                "server_nickname": "tag : uhe",
                "global_name": "Uhe",
                "username": "2_718281",
            }],
        },
    )

    client = NS(provider_name="openai", responses=NS(), close=AsyncMock())
    llm = LLM(
        Settings(
            discord_token="test",
            db_path=":memory:",
            provider="openai",
            model_routing_mode="fixed",
            routing_classifier_mode="off",
            web_search_backend="off",
            local_tool_max_rounds=1,
        ),
        client=client,
    )
    llm.usage.request = AsyncMock(side_effect=[
        NS(
            status="completed",
            output_text="",
            output=[NS(
                type="function_call",
                id="call-1",
                call_id="call-1",
                name="get_current_channel_members",
                arguments="{}",
            )],
        ),
        NS(status="completed", output_text="<@200>", output=[]),
    ])
    store = Store.create(":memory:")
    token = CURRENT_LOCAL_TOOLS.set(registry)
    try:
        answer = await llm.answer(
            store,
            Scope(1, 10, 100),
            "caller",
            "으혜 불러줘",
            use_memory=False,
        )
        calls = list(llm.usage.request.await_args_list)
    finally:
        CURRENT_LOCAL_TOOLS.reset(token)
        await llm.close()
        store.close()

    assert answer == "<@200>"
    assert len(calls) == 2
    first = calls[0].kwargs
    assert {
        "type": "function",
        "name": "get_current_channel_members",
        "description": "current channel members",
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    } in first["tools"]
    assert first["tool_choice"] == "auto"

    second = calls[1].kwargs
    assert "tools" not in second
    assert "tool_choice" not in second
    tool_output = second["input"][-1]
    assert tool_output["type"] == "function_call_output"
    payload = json.loads(tool_output["output"])
    assert payload["ok"] is True
    assert payload["result"]["members"][0]["username"] == "2_718281"


@pytest.mark.asyncio
@pytest.mark.parametrize("final_kind", ["function", "raw"])
@pytest.mark.parametrize("recovery_kind", ["text", "raw", "function"])
async def test_gemini_answer_shares_one_recovery_attempt(final_kind, recovery_kind):
    from hina_bot.ai.tool_protocol import RawToolProtocolError

    registry = LocalToolRegistry()
    handler = AsyncMock(return_value={"value": "actual result"})
    registry.register(spec(), handler)
    client = NS(provider_name="gemini", responses=NS(), close=AsyncMock())
    llm = LLM(Settings(
        discord_token="test", provider="gemini", model="gemini-test", usage_log_path="",
        model_routing_mode="fixed", routing_classifier_mode="off", output_repair_mode="off",
        web_search_backend="off", local_tool_max_rounds=1, gemini_store_scopes="all",
    ), client=client)
    raw = "<tool_call>echo<arg_key>value</arg_key><arg_value>hello</arg_value></tool_call>"
    first = function_response()
    first._hina_interaction_id = "int_first"
    first._hina_gemini_api = "interactions"
    final = function_response("forbidden") if final_kind == "function" else final_response(raw)
    recovery = {
        "text": final_response("Recovered answer."),
        "raw": final_response(raw),
        "function": function_response("forbidden_again"),
    }[recovery_kind]
    llm.usage.request = AsyncMock(side_effect=[first, final, recovery])
    store = Store.create(":memory:")
    token = CURRENT_LOCAL_TOOLS.set(registry)
    try:
        def answer():
            return llm.answer(store, Scope(1, 10, 100), "caller", "original question", use_memory=False)

        if recovery_kind == "text":
            assert await answer() == "Recovered answer."
        else:
            error = RawToolProtocolError if recovery_kind == "raw" else ToolRoundLimitError
            with pytest.raises(error):
                await answer()
    finally:
        CURRENT_LOCAL_TOOLS.reset(token)
        await llm.close()
        store.close()
    handler.assert_awaited_once_with({"value": "hello"})
    assert llm.usage.request.await_count == 3
    initial, final_request, retry = [row.kwargs for row in llm.usage.request.await_args_list]
    assert final_request["tool_choice"] == retry["tool_choice"] == "none"
    assert final_request["previous_interaction_id"] == "int_first"
    assert "tools" not in retry and "previous_interaction_id" not in retry
    assert retry["retry_empty"] is False
    assert retry["input"][-1] == initial["input"][-1]
    assert all(item.get("role") == "user" for item in retry["input"])
    evidence = json.loads(retry["input"][-2]["content"][0]["text"].split("\n", 1)[1])
    assert evidence["tool_results"][0]["result"] == {"value": "actual result"}
    assert raw not in str(retry)


@pytest.mark.asyncio
async def test_gemini_recovers_when_budget_disables_all_tools_before_round_limit():
    registry = LocalToolRegistry()
    calls = []
    registry.register(
        spec(), lambda arguments: calls.append(arguments) or {"value": "one result"},
        unavailable_error=lambda: "budget_exhausted" if calls else None,
    )
    requests = []
    recoveries = []

    async def send(request):
        requests.append(request)
        return function_response(f"call_{len(requests)}")

    async def recover(request):
        recoveries.append(request)
        return final_response("Recovered.")

    result = await LocalToolExecutor(registry, max_rounds=4).run(send, {
        "model": "gemini-test", "input": "original question", "tools": registry.schemas(),
    }, provider="gemini", send_recovery=recover)
    assert result.recovered and result.local_calls == 1
    assert len(calls) == 1 and len(requests) == 2 and len(recoveries) == 1
    assert requests[-1]["tool_choice"] == recoveries[0]["tool_choice"] == "none"
    assert "tools" not in recoveries[0]
    assert recoveries[0]["input"][-1]["content"] == "original question"


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["execute_code", "search_web", "other"])
async def test_exhaustion_removes_only_the_affected_tool_policy_group(first):
    registry = LocalToolRegistry()
    exhausted = set()

    def register(name):
        def handler(_):
            exhausted.add(name)
            return {"observed": name}

        registry.register(
            LocalToolSpec(name, name, {"type": "object"}),
            handler, hide_when=lambda: name in exhausted,
        )

    for name in ("execute_code", "search_web", "other"):
        register(name)
    remaining = [name for name in ("execute_code", "search_web", "other") if name != first]
    order = [first, *remaining]
    requests = []

    async def send(request):
        requests.append(request)
        if len(requests) > len(order):
            return final_response()
        response = function_response(call_id=f"call_{len(requests)}", arguments="{}")
        response.output[0].name = order[len(requests) - 1]
        return response

    result = await LocalToolExecutor(registry, max_rounds=4).run(send, {
        "model": "test", "input": "question", "tools": registry.schemas(),
        "instructions": "Base policy.\n\nCode policy.\n\nWeb policy.",
    }, tool_instructions=("Code policy.", "Web policy."), tool_policy_groups=(
        (frozenset({"execute_code"}), ("Code policy.",)),
        (frozenset({"search_web", "read_url"}), ("Web policy.",)),
    ))
    assert result.local_calls == 3
    for index, request in enumerate(requests):
        called = set(order[:index])
        assert {tool["name"] for tool in request.get("tools", [])} == set(order) - called
        assert ("Code policy." in request["instructions"]) == ("execute_code" not in called)
        assert ("Web policy." in request["instructions"]) == ("search_web" not in called)
        assert "Base policy." in request["instructions"]
