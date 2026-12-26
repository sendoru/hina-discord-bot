import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from hina_bot.ai.providers import ProviderAPIError
from hina_bot.ai.usage import ModelResponseError, UsageLogger
from hina_bot.core.observability import CURRENT_TURN_ID


def response(input_tokens, output_tokens, *, cached=0, reasoning=0, output=None):
    return NS(status='completed', usage=NS(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
        input_tokens_details=NS(cached_tokens=cached),
        output_tokens_details=NS(reasoning_tokens=reasoning)), output=output or [])


def interaction_response(
    interaction_id,
    input_tokens,
    output_tokens,
    *,
    cached=0,
    reasoning=0,
    function_call=False,
    text="done",
):
    output = (
        [NS(type="function_call", call_id="call_1", name="echo")]
        if function_call
        else [NS(type="message")]
    )
    value = NS(
        status="requires_action" if function_call else "completed",
        output_text="" if function_call else text,
        usage=NS(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            input_tokens_details=NS(cached_tokens=cached),
            output_tokens_details=NS(reasoning_tokens=reasoning),
        ),
        output=output,
    )
    value._hina_interaction_id = interaction_id
    return value


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_before_reply", [True, False])
async def test_background_extraction_keeps_turn_id_and_separate_usage(tmp_path, finish_before_reply):
    path = tmp_path / "usage.jsonl"
    logger = UsageLogger(str(path))
    result = response(5, 3)
    client = NS(responses=NS(create=AsyncMock(return_value=result)))
    token = CURRENT_TURN_ID.set("turn-605")
    try:
        with logger.exchange("guild"):
            await logger.request(client, "answer", model="answer-model")
            task = asyncio.create_task(logger.request(client, "extract_server_memory", model="memory-model"))
            if finish_before_reply:
                await task
        assert await task is result
    finally:
        CURRENT_TURN_ID.reset(token)
        logger.close()

    answer, memory = map(json.loads, path.read_text().splitlines())
    assert memory["turn_id"] == answer["turn_id"] == "turn-605"
    assert memory["operation"] == "extract_server_memory"
    assert memory["total_tokens"] == 8
    exchange = json.loads((tmp_path / "discord-usage.jsonl").read_text())
    assert exchange["models"] == ["answer-model"]
    assert exchange["calls"] == 1
    assert exchange["total_tokens"] == 8


@pytest.mark.asyncio
async def test_usage_success_and_error_do_not_log_content(tmp_path):
    path = tmp_path / 'usage.jsonl'
    logger = UsageLogger(str(path))
    first_response = response(100, 20, cached=50, reasoning=5)
    first_response.model = "returned-model"
    client = NS(responses=NS(create=AsyncMock(return_value=first_response)))
    assert await logger.request(client, 'answer', model='test', input='secret') is first_response
    client.responses.create.side_effect = ValueError('secret exception')
    with pytest.raises(ValueError):
        await logger.request(client, 'summarize', model='test', input='secret')
    logger.close()
    text = path.read_text()
    assert 'secret' not in text
    first, second = map(json.loads, text.splitlines())
    assert first["usage_request_id"] != second["usage_request_id"]
    assert first["actual_model"] == "returned-model"
    assert first['total_tokens'] == 120
    assert first['cached_tokens'] == 50
    assert first['web_search_calls'] == 0
    assert first['web_search_used'] is False
    assert second['error_type'] == 'ValueError'
    assert 'total_tokens' not in second


@pytest.mark.asyncio
async def test_url_context_usage_tracks_status_without_storing_urls(tmp_path):
    path = tmp_path / "usage.jsonl"
    logger = UsageLogger(str(path))
    result = response(120, 30, output=[
        NS(type="url_context_call"), NS(type="message"),
    ])
    result._hina_url_context_statuses = ("success", "paywall")
    client = NS(responses=NS(create=AsyncMock(return_value=result)))
    with logger.exchange("guild"):
        await logger.request(
            client, "answer", model="gemini-test",
            input="https://example.com/private-query",
        )
    logger.close()

    row = json.loads(path.read_text().splitlines()[0])
    assert row["url_context_calls"] == 1
    assert row["url_context_used"] is True
    assert row["url_context_status_counts"] == {"success": 1, "paywall": 1}
    assert "example.com" not in path.read_text()


@pytest.mark.asyncio
async def test_request_deadline_logs_timeout_without_failed_api_call(tmp_path):
    path = tmp_path / "usage.jsonl"
    logger = UsageLogger(str(path))
    started = asyncio.Event()

    async def blocked_request(**_kwargs):
        started.set()
        await asyncio.Event().wait()

    client = NS(responses=NS(create=AsyncMock(side_effect=blocked_request)))

    with logger.exchange("guild"), pytest.raises(TimeoutError):
        await logger.request(
            client,
            "model_route_classify",
            model="classifier",
            input="secret",
            deadline_seconds=0.01,
        )
    logger.close()

    await started.wait()
    detail = json.loads(path.read_text())
    assert detail["status"] == "timeout"
    assert detail["timeout_source"] == "request_deadline"
    assert detail["timeout_seconds"] == pytest.approx(0.01)
    assert "error_type" not in detail

    exchange = json.loads((tmp_path / "discord-usage.jsonl").read_text())
    assert exchange["status"] == "completed"
    assert exchange["failed_calls"] == 0
    assert exchange["operations"]["model_route_classify"]["failed_calls"] == 0


@pytest.mark.asyncio
async def test_request_deadline_does_not_swallow_real_task_cancellation(tmp_path):
    path = tmp_path / "usage.jsonl"
    logger = UsageLogger(str(path))
    started = asyncio.Event()

    async def blocked_request(**_kwargs):
        started.set()
        await asyncio.Event().wait()

    client = NS(responses=NS(create=AsyncMock(side_effect=blocked_request)))
    task = asyncio.create_task(
        logger.request(
            client,
            "model_route_classify",
            model="classifier",
            input="secret",
            deadline_seconds=10,
        )
    )
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    logger.close()

    row = json.loads(path.read_text())
    assert row["status"] == "error"
    assert row["error_type"] == "CancelledError"
    assert "timeout_source" not in row


@pytest.mark.asyncio
async def test_provider_timeout_remains_an_api_error_with_request_deadline(tmp_path):
    path = tmp_path / "usage.jsonl"
    logger = UsageLogger(str(path))
    client = NS(responses=NS(create=AsyncMock(side_effect=TimeoutError())))

    with pytest.raises(TimeoutError):
        await logger.request(
            client,
            "model_route_classify",
            model="classifier",
            input="secret",
            deadline_seconds=10,
        )
    logger.close()

    row = json.loads(path.read_text())
    assert row["status"] == "error"
    assert row["error_type"] == "TimeoutError"
    assert "timeout_source" not in row


@pytest.mark.asyncio
async def test_usage_logs_safe_model_route_metadata_without_forwarding_it(tmp_path):
    path = tmp_path / 'usage.jsonl'
    logger = UsageLogger(str(path))
    create = AsyncMock(return_value=response(10, 5))
    client = NS(responses=NS(create=create))

    await logger.request(
        client,
        'answer',
        model='gemini-smart',
        input='secret',
        route_metadata={
            'model_tier': 'smart',
            'model_route_score': 2.1,
            'model_route_threshold': 1.8,
            'model_route_margin': 0.3,
            'model_route_reasons': ['complex_request'],
            'model_route_policy': 'chat-v3',
            'model_route_components': {'complex_request': 2.0, 'input_length': 0.1},
            'unknown': 'must-not-pass',
        },
    )
    logger.close()

    assert 'route_metadata' not in create.await_args.kwargs
    row = json.loads(path.read_text())
    assert row['model_tier'] == 'smart'
    assert row['model_route_score'] == pytest.approx(2.1)
    assert row['model_route_threshold'] == pytest.approx(1.8)
    assert row['model_route_margin'] == pytest.approx(0.3)
    assert row['model_route_reasons'] == ['complex_request']
    assert row['model_route_policy'] == 'chat-v3'
    assert row['model_route_components'] == {
        'complex_request': pytest.approx(2.0),
        'input_length': pytest.approx(0.1),
    }
    assert 'unknown' not in row
    assert 'secret' not in path.read_text()


@pytest.mark.asyncio
async def test_provider_error_logs_safe_diagnostics_without_request_content(tmp_path):
    path = tmp_path / 'usage.jsonl'
    logger = UsageLogger(str(path))
    error = ProviderAPIError(
        'gemini', 400, code='INVALID_ARGUMENT', message='generation_config.foo is invalid')
    client = NS(responses=NS(create=AsyncMock(side_effect=error)))

    with pytest.raises(ProviderAPIError):
        await logger.request(client, 'answer', model='gemini-test', input='secret user message')
    logger.close()

    text = path.read_text()
    assert 'secret user message' not in text
    row = json.loads(text)
    assert row['error_type'] == 'ProviderAPIError'
    assert row['provider'] == 'gemini'
    assert row['http_status'] == 400
    assert row['provider_error_code'] == 'INVALID_ARGUMENT'
    assert row['provider_error_message'] == 'generation_config.foo is invalid'


@pytest.mark.asyncio
async def test_missing_usage_is_unknown(tmp_path):
    path = tmp_path / 'usage.jsonl'
    logger = UsageLogger(str(path))
    incomplete = NS(
        status='incomplete',
        output_text='',
        output=[],
        _hina_error_codes=['budget_exceeded'],
        usage=None,
    )
    client = NS(responses=NS(create=AsyncMock(return_value=incomplete)))
    await logger.request(client, 'answer', model='test')
    logger.close()
    row = json.loads(path.read_text())
    assert row['input_tokens'] is None
    assert row['status'] == 'incomplete'
    assert row['response_error_codes'] == ['budget_exceeded']
    assert row['response_has_visible_text'] is False
    assert row['response_output_types'] == []


@pytest.mark.asyncio
async def test_incomplete_response_diagnostics_reach_exchange_without_content(tmp_path):
    path = tmp_path / 'usage.jsonl'
    logger = UsageLogger(str(path))
    incomplete = NS(
        status='incomplete',
        output_text='',
        output=[NS(type='thought'), NS(type='message')],
        _hina_error_codes=['budget_exceeded'],
        usage=NS(
            input_tokens=7173,
            output_tokens=81,
            total_tokens=8169,
            input_tokens_details=NS(cached_tokens=0),
            output_tokens_details=NS(reasoning_tokens=915),
        ),
    )
    client = NS(provider_name='gemini', responses=NS(create=AsyncMock(return_value=incomplete)))

    with pytest.raises(ModelResponseError), logger.exchange('guild'):
        response_value = await logger.request(
            client,
            'answer',
            model='gemini-test',
            input='secret user message',
        )
        raise ModelResponseError('gemini', response_value, has_visible_text=False)
    logger.close()

    detail = json.loads(path.read_text())
    assert detail['status'] == 'incomplete'
    assert detail['response_error_codes'] == ['budget_exceeded']
    assert detail['response_output_types'] == ['thought', 'message']
    assert detail['response_has_visible_text'] is False
    assert detail['input_tokens'] == 7173
    assert detail['output_tokens'] == 81
    assert detail['reasoning_tokens'] == 915

    exchange = json.loads((tmp_path / 'discord-usage.jsonl').read_text())
    assert exchange['status'] == 'error'
    assert exchange['error_type'] == 'ModelResponseError'
    assert exchange['provider'] == 'gemini'
    assert exchange['provider_response_status'] == 'incomplete'
    assert exchange['provider_error_code'] == 'NON_COMPLETED_RESPONSE'
    assert exchange['provider_response_error_codes'] == ['budget_exceeded']
    assert exchange['provider_output_types'] == ['thought', 'message']
    assert exchange['provider_has_visible_text'] is False
    assert exchange['provider_input_tokens'] == 7173
    assert exchange['provider_output_tokens'] == 81
    assert exchange['provider_reasoning_tokens'] == 915
    assert 'secret user message' not in json.dumps(exchange)


@pytest.mark.asyncio
async def test_usage_preserves_caller_web_search_configuration_and_logs_it(tmp_path):
    path = tmp_path / 'usage.jsonl'
    logger = UsageLogger(str(path))
    web_response = response(
        100, 20,
        output=[NS(type='web_search_call'), NS(type='message')],
    )
    client = NS(responses=NS(create=AsyncMock(return_value=web_response)))

    await logger.request(
        client,
        'answer',
        model='test',
        instructions='caller policy',
        input='secret user message',
        tools=[{'type': 'web_search'}],
        tool_choice='required',
    )
    logger.close()

    kwargs = client.responses.create.await_args.kwargs
    assert kwargs['tools'] == [{'type': 'web_search'}]
    assert kwargs['tool_choice'] == 'required'
    assert kwargs['instructions'] == 'caller policy'

    row = json.loads(path.read_text())
    assert row['web_search_calls'] == 1
    assert row['web_search_used'] is True
    assert 'secret user message' not in path.read_text()


@pytest.mark.asyncio
async def test_usage_logger_does_not_add_web_search_by_itself(tmp_path):
    path = tmp_path / 'usage.jsonl'
    logger = UsageLogger(str(path))
    client = NS(responses=NS(create=AsyncMock(return_value=response(10, 5))))

    await logger.request(client, 'answer', model='test', instructions='base', input='secret')
    logger.close()

    kwargs = client.responses.create.await_args.kwargs
    assert 'tools' not in kwargs
    assert 'tool_choice' not in kwargs
    assert kwargs['instructions'] == 'base'


@pytest.mark.asyncio
async def test_discord_exchange_aggregates_answer_and_summary_calls(tmp_path):
    path = tmp_path / 'usage.jsonl'
    logger = UsageLogger(str(path))
    client = NS(responses=NS(create=AsyncMock(side_effect=[
        response(1000, 100, cached=400, reasoning=20,
                 output=[NS(type='web_search_call'), NS(type='message')]),
        response(300, 50, cached=100),
        response(200, 40),
    ])))

    with logger.exchange('guild'):
        await logger.request(client, 'answer', model='chat-model', input='secret user message')
        await logger.request(client, 'summarize', model='memory-model', input='secret memory')
        await logger.request(client, 'summarize_shared', model='memory-model', input='secret shared')
    logger.close()

    detail_rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(detail_rows) == 3

    exchange_path = tmp_path / 'discord-usage.jsonl'
    text = exchange_path.read_text()
    assert 'secret' not in text
    row = json.loads(text)
    assert row['scope'] == 'guild'
    assert row['status'] == 'completed'
    assert row['calls'] == 3
    assert row['failed_calls'] == 0
    assert row['input_tokens'] == 1500
    assert row['output_tokens'] == 190
    assert row['total_tokens'] == 1690
    assert row['cached_tokens'] == 500
    assert row['reasoning_tokens'] == 20
    assert row['web_search_calls'] == 1
    assert row['usage_complete'] is True
    assert row['models'] == ['chat-model', 'memory-model']
    assert row['operations']['answer']['total_tokens'] == 1100
    assert row['operations']['answer']['web_search_calls'] == 1
    assert row['operations']['summarize']['total_tokens'] == 350
    assert row['operations']['summarize_shared']['total_tokens'] == 240


@pytest.mark.asyncio
async def test_gemini_stateful_interaction_usage_is_logged_as_delta(tmp_path):
    path = tmp_path / "usage.jsonl"
    logger = UsageLogger(str(path))
    first = interaction_response(
        "int_1",
        1000,
        100,
        cached=400,
        reasoning=20,
        function_call=True,
    )
    second = interaction_response(
        "int_2",
        1450,
        150,
        cached=550,
        reasoning=35,
    )
    create = AsyncMock(side_effect=[first, second])
    client = NS(provider_name="gemini", responses=NS(create=create))

    with logger.exchange("guild"):
        await logger.request(
            client,
            "answer",
            model="gemini-test",
            input="secret",
            store=True,
        )
        await logger.request(
            client,
            "answer",
            model="gemini-test",
            input=[{"type": "function_call_output"}],
            previous_interaction_id="int_1",
            store=True,
        )
    logger.close()

    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(rows) == 2
    assert rows[0]["input_tokens"] == 1000
    assert rows[0]["output_tokens"] == 100
    assert rows[0]["total_tokens"] == 1100

    assert rows[1]["usage_accounting"] == "gemini_interaction_delta"
    assert rows[1]["input_tokens"] == 450
    assert rows[1]["output_tokens"] == 50
    assert rows[1]["total_tokens"] == 500
    assert rows[1]["cached_tokens"] == 150
    assert rows[1]["reasoning_tokens"] == 15
    assert rows[1]["provider_cumulative_input_tokens"] == 1450
    assert rows[1]["provider_cumulative_total_tokens"] == 1600

    exchange = json.loads((tmp_path / "discord-usage.jsonl").read_text())
    assert exchange["calls"] == 2
    assert exchange["input_tokens"] == 1450
    assert exchange["output_tokens"] == 150
    assert exchange["total_tokens"] == 1600
    assert exchange["cached_tokens"] == 550
    assert exchange["reasoning_tokens"] == 35
    assert exchange["operations"]["answer"]["total_tokens"] == 1600


@pytest.mark.asyncio
async def test_discord_exchange_records_failed_api_call_without_content(tmp_path):
    path = tmp_path / 'usage.jsonl'
    logger = UsageLogger(str(path))
    client = NS(responses=NS(create=AsyncMock(side_effect=RuntimeError('secret failure'))))

    with pytest.raises(RuntimeError), logger.exchange('dm'):
        await logger.request(client, 'answer', model='test', input='secret')
    logger.close()

    row = json.loads((tmp_path / 'discord-usage.jsonl').read_text())
    assert row['scope'] == 'dm'
    assert row['status'] == 'error'
    assert row['error_type'] == 'RuntimeError'
    assert row['calls'] == 1
    assert row['failed_calls'] == 1
    assert row['usage_complete'] is False
    assert 'secret' not in json.dumps(row)


@pytest.mark.asyncio
async def test_turn_id_connects_detail_and_exchange_rows(tmp_path):
    path = tmp_path / 'usage.jsonl'
    logger = UsageLogger(str(path))
    client = NS(responses=NS(create=AsyncMock(return_value=response(10, 5))))
    token = CURRENT_TURN_ID.set('opaque-turn-id')
    try:
        with logger.exchange('guild'):
            await logger.request(client, 'answer', model='test', input='secret')
    finally:
        CURRENT_TURN_ID.reset(token)
        logger.close()

    detail = json.loads(path.read_text())
    exchange = json.loads((tmp_path / 'discord-usage.jsonl').read_text())
    assert detail['turn_id'] == 'opaque-turn-id'
    assert exchange['turn_id'] == 'opaque-turn-id'
    for field in ('app_version', 'build_revision', 'runtime_id'):
        assert detail[field] == exchange[field]
    assert 'secret' not in path.read_text()


def test_context_provenance_routing_event_keeps_counts_but_not_unknown_content(tmp_path):
    path = tmp_path / "usage.jsonl"
    logger = UsageLogger(str(path))
    token = CURRENT_TURN_ID.set("trace-context")
    try:
        logger.routing_event(
            "context.provenance",
            status="completed",
            context_channel_items=3,
            context_reply_items=1,
            context_public_items=2,
            context_structured_items=4,
            context_lore_items=1,
            context_visual_items=0,
            context_adapter_blocked=2,
            context_provider_blocked=0,
            context_cross_channel_memory=True,
            factual_recall_detected=True,
            factual_recall_candidates=3,
            factual_recall_selected=1,
            factual_recall_status="authorized",
            content="must-not-log",
        )
    finally:
        CURRENT_TURN_ID.reset(token)
        logger.close()

    text = path.read_text()
    assert "must-not-log" not in text
    row = json.loads(text)
    assert row["turn_id"] == "trace-context"
    assert row["operation"] == "context.provenance"
    assert row["context_structured_items"] == 4
    assert row["context_adapter_blocked"] == 2
    assert row["context_cross_channel_memory"] is True
    assert row["factual_recall_detected"] is True
    assert row["factual_recall_candidates"] == 3
    assert row["factual_recall_selected"] == 1
    assert row["factual_recall_status"] == "authorized"


def test_shadow_extraction_event_keeps_the_reinforcement_count_but_not_content(tmp_path):
    path = tmp_path / "usage.jsonl"
    logger = UsageLogger(str(path))
    try:
        logger.routing_event(
            "memory.shadow_extraction",
            status="completed",
            reconfirmed_items=2,
            reinforced_annotations=1,
            content="must-not-log",
        )
    finally:
        logger.close()

    text = path.read_text()
    assert "must-not-log" not in text
    row = json.loads(text)
    assert (row["reconfirmed_items"], row["reinforced_annotations"]) == (2, 1)


def test_context_size_event_keeps_only_numeric_attribution(tmp_path):
    path = tmp_path / "usage.jsonl"
    logger = UsageLogger(str(path))
    token = CURRENT_TURN_ID.set("trace-size")
    try:
        logger.routing_event(
            "context.size",
            status="completed",
            context_chars_total=1200,
            context_structured_memory_chars=200,
            context_recent_chars=150,
            context_public_chars=50,
            context_channel_chars=120,
            context_reply_chars=80,
            context_history_chars=60,
            context_lore_chars=90,
            context_emoji_chars=20,
            instruction_chars=1400,
            instruction_base_chars=300,
            instruction_reference_chars=200,
            instruction_identity_chars=150,
            instruction_world_core_chars=45,
            instruction_character_chars=250,
            instruction_relationship_chars=100,
            instruction_runtime_chars=80,
            instruction_memory_chars=40,
            instruction_context_policy_chars=30,
            instruction_search_chars=60,
            instruction_world_chars=20,
            instruction_tools_chars=10,
            instruction_dynamic_chars=50,
            instruction_response_chars=100,
            instruction_separator_chars=10,
            request_input_chars=900,
            request_chars_total=2300,
            visible_input_chars=30,
            content="must-not-log",
        )
    finally:
        CURRENT_TURN_ID.reset(token)
        logger.close()

    text = path.read_text()
    assert "must-not-log" not in text
    row = json.loads(text)
    assert row["turn_id"] == "trace-size"
    assert row["operation"] == "context.size"
    assert row["context_chars_total"] == 1200
    assert row["instruction_chars"] == 1400
    assert row["instruction_world_core_chars"] == 45
    assert row["instruction_character_chars"] == 250
    assert row["instruction_search_chars"] == 60
    assert row["instruction_separator_chars"] == 10
    assert row["request_input_chars"] == 900
    assert row["request_chars_total"] == 2300
    assert row["visible_input_chars"] == 30


@pytest.mark.asyncio
async def test_visual_delivery_is_recorded_on_success_and_provider_rejection(tmp_path):
    from hina_bot.ai.vision import (
        CURRENT_VISUAL_INPUTS,
        VISION_REQUEST_ACTIVE,
        VisionClient,
        VisualInput,
    )

    path = tmp_path / "usage.jsonl"
    logger = UsageLogger(str(path))
    visual = VisualInput(
        b"secret-image-bytes", "image/png", "embed", uri="https://example.com/secret-uri",
        animation_frame_count=6, original_mime_type="video/mp4",
    )
    completed = response(10, 2)
    completed.output_text = "OK"
    client = VisionClient(NS(
        provider_name="gemini",
        responses=NS(create=AsyncMock(side_effect=[
            completed, ProviderAPIError("gemini", 400, message="unrelated error"),
        ])),
    ))
    active = VISION_REQUEST_ACTIVE.set(True)
    token = CURRENT_VISUAL_INPUTS.set((visual,))
    try:
        kwargs = {"model": "gemini-2", "input": [{"role": "user", "content": "gif"}]}
        await logger.request(client, "answer", **kwargs)
        with pytest.raises(ProviderAPIError):
            await logger.request(client, "answer", **kwargs)
    finally:
        CURRENT_VISUAL_INPUTS.reset(token)
        VISION_REQUEST_ACTIVE.reset(active)
        logger.close()

    text = path.read_text()
    assert "secret-image-bytes" not in text and "secret-uri" not in text
    first, second = map(json.loads, text.splitlines())
    assert first["visual_delivery"] == second["visual_delivery"]
    assert first["visual_delivery"][0]["delivery"] == "frame_sheet"
    assert first["visual_delivery"][0]["frame_count"] == 6
    assert second["status"] == "error"
