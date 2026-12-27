import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from hina_bot.ai.freshness import FreshnessMode
from hina_bot.ai.information_plan import InformationPlan
from hina_bot.ai.information_routing import InformationRoute
from hina_bot.ai.model_routing import ModelTier, build_model_plan
from hina_bot.ai.routing_plan import RoutingPlan
from hina_bot.ai.rp_output_policy import ProvenanceMode
from hina_bot.ai.runtime_llm import LLM
from hina_bot.ai.semantic_model_routing import (
    InvalidClassifierResponse,
    SemanticClassification,
    SemanticModelRouter,
    parse_classification,
    semantic_result,
)
from hina_bot.ai.usage import UsageLogger
from hina_bot.ai.vision import CURRENT_VISUAL_INPUTS, VisualInput
from hina_bot.core.config import Settings
from hina_bot.core.lore import LoreIndex
from hina_bot.core.routing import Scope
from hina_bot.core.store import Store


def settings(**overrides):
    values = {
        "gemini_api_key": "primary-key",
        "discord_token": "token",
        "provider": "gemini",
        "model": "fixed",
        "model_routing_mode": "adaptive",
        "fast_model": "fast",
        "smart_model": "smart",
        "routing_classifier_mode": "active",
        "routing_classifier_provider": "gemini",
        "routing_classifier_model": "classifier",
        "routing_classifier_api_key": "classifier-key",
        "usage_log_path": "",
        "web_search_backend": "off",
    }
    values.update(overrides)
    return Settings(**values)


def information(text, *, prior="", anchor=""):
    return InformationPlan(
        routing=RoutingPlan(
            text,
            text,
            anchor=anchor,
            anchor_source="external_reply" if anchor else "",
            prior_user_request=prior,
        ),
        route=InformationRoute.GENERAL,
        references=(),
        freshness=FreshnessMode.STATIC,
        fact_question=False,
        search_mode="none",
        provenance=ProvenanceMode.SILENT,
        search_locked=True,
    )


def classification(*, level="low", uncertain=False, web_need="none", web_uncertain=False):
    return json.dumps({
        "level": level,
        "codes": ["simple_chat" if level == "low" else "multi_step_reasoning"],
        "uncertain": uncertain,
        "web_need": web_need,
        "web_codes": ["stable_or_contextual"],
        "web_uncertain": web_uncertain,
    })


def response(text, *, status="completed"):
    return NS(status=status, output_text=text, output=[], usage=None)


def client(result):
    return NS(
        provider_name="gemini",
        responses=NS(create=AsyncMock(return_value=result)),
        close=AsyncMock(),
    )


def test_classifier_parser_accepts_only_current_bounded_schema():
    parsed = parse_classification(classification(level="high"))
    assert parsed == SemanticClassification(
        "high",
        ("multi_step_reasoning",),
        False,
        "none",
        ("stable_or_contextual",),
        False,
    )

    fenced = parse_classification("```json\n" + classification() + "\n```")
    assert fenced.level == "low"

    invalid_level = (
        '{"level":"critical","codes":["debugging"],"uncertain":false,'
        '"web_need":"none","web_codes":["stable_or_contextual"],'
        '"web_uncertain":false}'
    )
    for invalid in (
        "not-json",
        '{"level":"high","codes":["debugging"],"uncertain":false}',
        invalid_level,
    ):
        with pytest.raises(InvalidClassifierResponse):
            parse_classification(invalid)


def test_semantic_score_combines_directly_with_physical_load():
    config = settings()
    low = build_model_plan(config, information("안녕"), semantic_level="low")
    medium = build_model_plan(config, information("안녕"), semantic_level="medium")
    high = build_model_plan(config, information("안녕"), semantic_level="high")
    combined = build_model_plan(
        config,
        information("안녕"),
        context_chars=4500,
        semantic_level="medium",
    )

    assert low.tier == ModelTier.FAST
    assert medium.tier == ModelTier.FAST
    assert high.tier == ModelTier.SMART
    assert dict(high.components)["semantic_score"] == pytest.approx(2.0)
    assert combined.tier == ModelTier.SMART
    assert "model_route_objective_axes" not in combined.telemetry()
    assert "model_route_objective_bands" not in combined.telemetry()


def test_uncertain_or_failed_classifier_exposes_no_semantic_score():
    uncertain = parse_classification(classification(level="high", uncertain=True))
    level, codes, status = semantic_result(NS(status="completed", result=uncertain))
    assert level == ""
    assert codes
    assert status == "uncertain"

    level, codes, status = semantic_result(NS(status="timeout", result=None))
    assert level == ""
    assert codes == ()
    assert status == "timeout"


@pytest.mark.asyncio
async def test_classifier_deadline_falls_back_and_logs_timeout(tmp_path):
    log_path = tmp_path / "usage.jsonl"
    usage = UsageLogger(str(log_path))

    async def blocked_classifier(**_kwargs):
        await asyncio.Event().wait()

    classifier_client = client(response("unused"))
    classifier_client.responses.create.side_effect = blocked_classifier
    router = SemanticModelRouter(
        settings(routing_classifier_timeout_seconds=0.01),
        classifier_client,
        usage,
    )

    try:
        outcome = await router.classify(information("안녕"), baseline_tier="fast")
    finally:
        usage.close()

    assert outcome.status == "timeout"
    row = json.loads(log_path.read_text())
    assert row["operation"] == "model_route_classify"
    assert row["status"] == "timeout"
    assert row["timeout_source"] == "request_deadline"
    assert "error_type" not in row


@pytest.mark.asyncio
async def test_classifier_input_contains_semantic_context_but_no_objective_load():
    config = settings()
    classifier_client = client(response(classification(level="medium")))
    router = SemanticModelRouter(config, classifier_client, UsageLogger(""))
    info = information(
        "그 조건까지 고려하면?",
        prior="내가 앞서 요청한 내용",
        anchor="third-party-secret",
    )

    outcome = await router.classify(info, baseline_tier="fast")

    assert outcome.status == "completed"
    request = classifier_client.responses.create.await_args.kwargs
    payload = json.loads(request["input"])
    assert payload["current_request"] == "그 조건까지 고려하면?"
    assert payload["prior_user_request"] == "내가 앞서 요청한 내용"
    assert payload["anchor"] == {"source": "external_reply", "text": ""}
    assert payload["context_signals"]["anchor_present"] is True
    assert payload["context_signals"]["anchor_included"] is False
    assert "objective_load" not in payload
    assert "third-party-secret" not in request["input"]
    assert request["store"] is False
    assert "tools" not in request


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("global_enabled", "classifier_enabled", "expected"),
    [
        (False, None, False),
        (False, False, False),
        (False, True, True),
        (True, None, True),
        (True, False, False),
        (True, True, True),
    ],
)
async def test_classifier_store_follows_global_or_separate_opt_in(
    global_enabled, classifier_enabled, expected,
):
    config = settings(
        gemini_store_scopes=("classifier" if (global_enabled if classifier_enabled is None else classifier_enabled) else "off"),
    )
    classifier_client = client(response(classification()))
    router = SemanticModelRouter(config, classifier_client, UsageLogger(""))

    outcome = await router.classify(information("안녕"), baseline_tier="fast")

    assert outcome.status == "completed"
    request = classifier_client.responses.create.await_args.kwargs
    assert request["store"] is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "enabled", "expected"),
    [
        ("gemini", False, False),
        ("gemini", True, True),
        ("openai", True, False),
    ],
)
async def test_answer_store_is_opt_in_and_gemini_only(provider, enabled, expected):
    primary = client(response("응."))
    llm = LLM(
        settings(
            provider=provider,
            model_routing_mode="fixed",
            routing_classifier_mode="off",
            gemini_store_scopes="all" if enabled else "off",
        ),
        client=primary,
    )
    llm.lore = LoreIndex([])
    store = Store.create(":memory:")
    try:
        result = await llm.answer(store, Scope(None, 10, 100), "사용자", "안녕")
        assert result == "응."
        assert primary.responses.create.await_args.kwargs["store"] is expected
    finally:
        await llm.close()
        store.close()


@pytest.mark.asyncio
async def test_active_runtime_skips_classifier_when_physical_or_local_score_is_already_smart():
    primary = client(response("응."))
    classifier_client = client(response(classification(level="low")))
    llm = LLM(settings(), client=primary, classifier_client=classifier_client)
    llm.lore = LoreIndex([])
    store = Store.create(":memory:")
    try:
        result = await llm.answer(
            store,
            Scope(None, 10, 100),
            "사용자",
            "이 알고리즘의 시간 복잡도를 증명해 줘",
        )
        assert result == "응."
        assert primary.responses.create.await_args.kwargs["model"] == "smart"
        classifier_client.responses.create.assert_not_awaited()
    finally:
        await llm.close()
        store.close()


@pytest.mark.asyncio
async def test_active_runtime_uses_classifier_result_for_answer_model(tmp_path):
    primary = client(response("응."))
    classifier_client = client(response(classification(level="high")))
    log_path = tmp_path / "usage.jsonl"
    llm = LLM(
        settings(usage_log_path=str(log_path)),
        client=primary,
        classifier_client=classifier_client,
    )
    llm.lore = LoreIndex([])
    store = Store.create(":memory:")
    try:
        secret_request = "P=NP라고 가정하면 polynomial hierarchy에는 무슨 일이 생겨?"
        result = await llm.answer(
            store,
            Scope(None, 10, 100),
            "사용자",
            secret_request,
        )
        assert result == "응."
        assert classifier_client.responses.create.await_count == 1
        assert primary.responses.create.await_args.kwargs["model"] == "smart"
        rows = [json.loads(line) for line in log_path.read_text().splitlines()]
        answer_row = next(row for row in rows if row["operation"] == "answer")
        assert answer_row["semantic_route_status"] == "completed"
        assert answer_row["semantic_route_level"] == "high"
        assert answer_row["model_route_policy"] == "chat-hybrid-v6"
        assert secret_request not in log_path.read_text()
    finally:
        await llm.close()
        store.close()


@pytest.mark.asyncio
async def test_active_runtime_ambient_only_context_keeps_low_request_on_fast():
    primary = client(response("응."))
    classifier_client = client(response(classification(level="low")))
    llm = LLM(
        settings(external_context_policy="full"),
        client=primary,
        classifier_client=classifier_client,
    )
    llm.lore = LoreIndex([])
    store = Store.create(":memory:")
    try:
        result = await llm.answer(
            store,
            Scope(1, 10, 100),
            "사용자",
            "이제 다른 얘기하자",
            channel_context=[{
                "message_id": "900",
                "user_id": "200",
                "author_user_id": "200",
                "role": "user",
                "content": "x" * 8000,
                "context_kind": "channel_ambient",
            }],
        )
        assert result == "응."
        assert classifier_client.responses.create.await_count == 1
        assert primary.responses.create.await_args.kwargs["model"] == "fast"
    finally:
        await llm.close()
        store.close()


@pytest.mark.asyncio
async def test_active_runtime_forwards_current_visuals_to_classifier():
    primary = client(response("응."))
    classifier_client = client(response(classification(level="high")))
    llm = LLM(settings(), client=primary, classifier_client=classifier_client)
    llm.lore = LoreIndex([])
    store = Store.create(":memory:")
    visual = VisualInput(
        data=b"\x89PNG\r\n\x1a\nproblem",
        mime_type="image/png",
        source="attachment",
        context_kind="current_message",
        reference_strength="current_message",
    )
    token = CURRENT_VISUAL_INPUTS.set((visual,))
    try:
        result = await llm.answer(
            store,
            Scope(None, 10, 100),
            "사용자",
            "자 여깄어",
        )
        assert result == "응."
        request = classifier_client.responses.create.await_args.kwargs
        assert isinstance(request["input"], list)
        content = request["input"][0]["content"]
        assert any(block["type"] == "input_image" for block in content)
        payload = json.loads(content[0]["text"])
        assert payload["current_request"] == "자 여깄어"
    finally:
        CURRENT_VISUAL_INPUTS.reset(token)
        await llm.close()
        store.close()


@pytest.mark.asyncio
async def test_classifier_visual_telemetry_is_content_free(tmp_path):
    log_path = tmp_path / "usage.jsonl"
    usage = UsageLogger(str(log_path))
    classifier_client = client(response(classification(level="medium")))
    router = SemanticModelRouter(settings(), classifier_client, usage)
    visual = VisualInput(
        data=b"\x89PNG\r\n\x1a\nsecret-bytes",
        mime_type="image/png",
        source="attachment",
        name="private-problem.png",
        context_kind="speaker_thread",
        reference_strength="same_speaker",
        message_id="1552507303155204136",
    )
    try:
        outcome = await router.classify(
            information("다시 풀어봐"),
            baseline_tier="fast",
            visual_inputs=(visual,),
        )
        assert outcome.status == "completed"
    finally:
        usage.close()

    rows = [json.loads(line) for line in log_path.read_text().splitlines()]
    row = next(item for item in rows if item["operation"] == "model_route_classify")
    assert row["routing_classifier_visual_count"] == 1
    assert row["routing_classifier_visual_context_kinds"] == {"speaker_thread": 1}
    serialized = log_path.read_text()
    assert visual.name not in serialized
    assert visual.message_id not in serialized
    assert "secret-bytes" not in serialized


@pytest.mark.asyncio
async def test_invalid_classifier_output_does_not_block_answer():
    primary = client(response("응."))
    classifier_client = client(response("I think this is difficult."))
    llm = LLM(settings(), client=primary, classifier_client=classifier_client)
    llm.lore = LoreIndex([])
    store = Store.create(":memory:")
    try:
        result = await llm.answer(
            store, Scope(None, 10, 100), "사용자", "이건 어떻게 생각해?"
        )
        assert result == "응."
        assert primary.responses.create.await_args.kwargs["model"] == "fast"
    finally:
        await llm.close()
        store.close()


@pytest.mark.asyncio
async def test_shadow_classifier_receives_same_selected_visuals():
    config = settings(routing_classifier_mode="shadow")
    classifier_client = client(response(classification(level="high")))
    usage = UsageLogger("")
    router = SemanticModelRouter(config, classifier_client, usage)
    visual = VisualInput(
        data=b"\x89PNG\r\n\x1a\nproblem",
        mime_type="image/png",
        source="attachment",
        context_kind="speaker_thread",
        reference_strength="same_speaker",
    )
    info = information("다시 풀어봐")
    baseline = build_model_plan(config, info, visual_inputs=(visual,))

    await router.observe_shadow(
        info,
        baseline,
        context_chars=0,
        visual_inputs=(visual,),
    )

    request = classifier_client.responses.create.await_args.kwargs
    assert isinstance(request["input"], list)
    assert any(
        block["type"] == "input_image"
        for block in request["input"][0]["content"]
    )


@pytest.mark.asyncio
async def test_shadow_runtime_does_not_block_or_change_actual_route(tmp_path):
    release = asyncio.Event()

    async def delayed_classifier(**kwargs):
        await release.wait()
        return response(classification(level="high"))

    primary = client(response("응."))
    classifier_client = client(response("unused"))
    classifier_client.responses.create.side_effect = delayed_classifier
    log_path = tmp_path / "usage.jsonl"
    config = settings(
        routing_classifier_mode="shadow",
        usage_log_path=str(log_path),
    )
    llm = LLM(config, client=primary, classifier_client=classifier_client)
    llm.lore = LoreIndex([])
    store = Store.create(":memory:")
    try:
        result = await asyncio.wait_for(
            llm.answer(store, Scope(None, 10, 100), "사용자", "이건 어떻게 생각해?"),
            timeout=0.5,
        )
        assert result == "응."
        assert primary.responses.create.await_args.kwargs["model"] == "fast"
        await asyncio.sleep(0)
        assert classifier_client.responses.create.await_count == 1

        release.set()
        await llm.close()
        rows = [json.loads(line) for line in log_path.read_text().splitlines()]
        shadow = next(row for row in rows if row["operation"] == "model_route_shadow")
        assert shadow["model_route_baseline_tier"] == "fast"
        assert shadow["model_route_proposed_tier"] == "smart"
        assert shadow["semantic_route_level"] == "high"
    finally:
        if not primary.close.await_count:
            release.set()
            await llm.close()
        store.close()
