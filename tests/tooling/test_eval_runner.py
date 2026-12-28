import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hina_bot.ai.vision import CURRENT_VISUAL_INPUTS
from hina_bot.tooling.eval_runner import (
    attach_routing_results,
    case_turns,
    case_visuals,
    eval_settings,
    read_cases,
    rebudget_channel_context,
    response_validation_errors,
    run_case,
    scope_for,
)


class EvalRunnerTests(unittest.TestCase):
    def test_reads_single_multi_turn_and_channel_context_cases(self):
        rows = [
            {"id": "single", "input": "안녕", "expected": "짧게 인사한다."},
            {"id": "multi", "turns": ["안녕", "오늘 뭐 했어?"],
             "expected": "맥락을 유지한다.", "mode": "special_dm"},
            {"id": "channel", "input": "배고파", "expected": "현재 화자에게 답한다.",
             "mode": "server", "channel_context": [
                 {"user_id": "99", "name": "A", "role": "user", "content": "아까 한 말"},
             ], "validators": ["python_syntax"]},
            {"id": "visual", "input": "히나야", "expected": "이미지를 자기 자신으로 오인하지 않는다.",
             "mode": "server", "visuals": [{
                 "fixture": "evals/fixtures/visual-not-hina.png.b64",
                 "mime_type": "image/png",
                 "name": "visual-not-hina.png",
             }]},
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cases.jsonl"
            path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                            encoding="utf-8")
            cases = read_cases(path)
        self.assertEqual(case_turns(cases[0]), ["안녕"])
        self.assertEqual(case_turns(cases[1]), ["안녕", "오늘 뭐 했어?"])
        self.assertEqual(cases[1]["mode"], "special_dm")
        self.assertEqual(cases[2]["channel_context"][0]["name"], "A")
        self.assertEqual(cases[2]["validators"], ["python_syntax"])
        self.assertEqual(cases[3]["visuals"][0]["mime_type"], "image/png")
        self.assertEqual(case_visuals(cases[3])[0].context_kind, "current_message")

    def test_eval_visuals_preserve_reply_provenance_and_source(self):
        case = {
            "visuals": [{
                "fixture": "evals/fixtures/visual-not-hina.png.b64",
                "mime_type": "image/png",
                "source": "attachment",
                "context_kind": "replied_message",
                "message_id": "100",
                "author_name": "B",
                "author_user_id": "200",
                "message_content": "도장을 하나 샀는데 어때?",
            }, {
                "fixture": "evals/fixtures/visual-not-hina.png.b64",
                "mime_type": "image/png",
                "source": "emoji",
                "context_kind": "current_message",
            }],
        }
        reply, current = case_visuals(case)
        self.assertEqual(reply.reference_strength, "explicit_reply")
        self.assertEqual(reply.context_kind, "replied_message")
        self.assertEqual(reply.author_user_id, "200")
        self.assertEqual(reply.message_content, "도장을 하나 샀는데 어때?")
        self.assertEqual(current.context_kind, "current_message")
        self.assertEqual(current.source, "emoji")
        self.assertEqual(current.reference_strength, "current_message")

    def test_rejects_duplicate_ids_invalid_mode_and_bad_channel_context(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cases.jsonl"
            path.write_text(
                json.dumps({"id": "same", "input": "a", "expected": "x"}) + "\n" +
                json.dumps({"id": "same", "input": "b", "expected": "y"}) + "\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                read_cases(path)
            path.write_text(json.dumps(
                {"id": "bad-validator", "input": "a", "expected": "x",
                 "validators": ["execute_python"]}) + "\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                read_cases(path)
            path.write_text(json.dumps(
                {"id": "bad", "input": "a", "expected": "x", "mode": "invalid"}) + "\n",
                encoding="utf-8")
            with self.assertRaises(ValueError):
                read_cases(path)
            path.write_text(json.dumps(
                {"id": "bad-context", "input": "a", "expected": "x",
                 "channel_context": [{"name": "A"}]}) + "\n",
                encoding="utf-8")
            with self.assertRaises(ValueError):
                read_cases(path)
            path.write_text(json.dumps(
                {"id": "bad-visual", "input": "a", "expected": "x",
                 "visuals": [{"fixture": "../secret.png.b64", "mime_type": "image/png"}]})
                + "\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                read_cases(path)
            path.write_text(json.dumps(
                {"id": "multi-visual", "turns": ["a", "b"], "expected": "x",
                 "visuals": [{"fixture": "evals/fixtures/visual-not-hina.png.b64",
                              "mime_type": "image/png"}]}) + "\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                read_cases(path)

    def test_modes_use_isolated_scopes(self):
        normal = scope_for("dm")
        special = scope_for("special_dm")
        server = scope_for("server")
        self.assertIsNone(normal.guild_id)
        self.assertIsNone(special.guild_id)
        self.assertNotEqual(normal.user_id, special.user_id)
        self.assertIsNotNone(server.guild_id)

    def test_eval_settings_honors_live_eval_controls(self):
        args = SimpleNamespace(
            provider="gemini",
            model="gemini-3.5-flash-lite",
            usage_log="",
            gemini_thinking_level="minimal",
            routing_mode="fixed",
        )
        with patch.dict(
            "os.environ",
            {
                "GEMINI_API_KEY": "test-key",
                "CHAT_WEB_SEARCH": "false",
                "COMMUNITY_LORE": "true",
                "MAX_OUTPUT_TOKENS": "1000",
            },
            clear=False,
        ):
            settings = eval_settings(args)

        self.assertEqual(settings.provider, "gemini")
        self.assertEqual(settings.gemini_thinking_level, "minimal")
        self.assertEqual(settings.web_search_backend, "off")

    def test_eval_settings_uses_personal_history_defaults(self):
        args = SimpleNamespace(
            provider="gemini", model="gemini-3.5-flash-lite", usage_log="",
            gemini_thinking_level="minimal", routing_mode="fixed",
        )
        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}, clear=True):
            settings = eval_settings(args)
        self.assertEqual(settings.history_turns, 20)
        self.assertEqual(settings.history_max_chars, 16000)

    def test_eval_settings_honors_context_budget_overrides(self):
        args = SimpleNamespace(
            provider="gemini",
            model="gemini-3.5-flash-lite",
            usage_log="",
            gemini_thinking_level="minimal",
            routing_mode="fixed",
            history_max_chars=7000,
            lore_max_chars=1800,
            lore_max_items=4,
        )
        with patch.dict(
            "os.environ",
            {
                "GEMINI_API_KEY": "test-key",
                "CHAT_WEB_SEARCH": "false",
                "COMMUNITY_LORE": "true",
                "HISTORY_MAX_CHARS": "12000",
                "LORE_MAX_CHARS": "3200",
                "LORE_MAX_ITEMS": "6",
            },
            clear=False,
        ):
            settings = eval_settings(args)

        self.assertEqual(settings.history_max_chars, 7000)
        self.assertEqual(settings.lore_max_chars, 1800)
        self.assertEqual(settings.lore_max_items, 4)

    def test_eval_channel_rebudget_preserves_stronger_context_before_ambient(self):
        rows = [
            {
                "message_id": "1",
                "context_kind": "channel_ambient",
                "author_user_id": "200",
                "content": "a" * 100,
            },
            {
                "message_id": "2",
                "context_kind": "speaker_thread",
                "author_user_id": "100",
                "content": "s" * 100,
            },
            {
                "message_id": "3",
                "context_kind": "target_user_history",
                "author_user_id": "300",
                "content": "t" * 100,
            },
            {
                "message_id": "4",
                "context_kind": "replied_message",
                "author_user_id": "200",
                "content": "r" * 100,
            },
        ]

        selected = rebudget_channel_context(rows, 220, 100)

        self.assertEqual([row["message_id"] for row in selected], ["2", "3", "4"])
        self.assertEqual(len(selected[0]["content"]), 100)
        self.assertEqual(len(selected[1]["content"]), 20)
        self.assertTrue(selected[1]["truncated"])
        self.assertEqual(len(selected[2]["content"]), 100)
        self.assertNotIn("truncated", selected[2])

    def test_eval_channel_rebudget_does_not_mutate_fixture_rows(self):
        rows = [{"message_id": "1", "user_id": "100", "content": "x" * 20}]
        selected = rebudget_channel_context(rows, 5, 100)

        self.assertEqual(rows[0]["content"], "x" * 20)
        self.assertEqual(selected[0]["content"], "x" * 5)
        self.assertTrue(selected[0]["truncated"])

    def test_eval_settings_can_reproduce_adaptive_runtime_routing(self):
        args = SimpleNamespace(
            provider="gemini",
            model=None,
            usage_log="eval-usage.jsonl",
            gemini_thinking_level=None,
            gemini_fast_thinking_level="minimal",
            gemini_smart_thinking_level="medium",
            routing_mode="adaptive",
            fast_model="gemini-fast",
            smart_model="gemini-smart",
            smart_threshold=1.75,
            routing_classifier_mode="active",
            routing_classifier_provider="gemini",
            routing_classifier_model="gemini-classifier",
        )
        with patch.dict(
            "os.environ",
            {
                "GEMINI_API_KEY": "test-key",
                "CHAT_WEB_SEARCH": "false",
                "COMMUNITY_LORE": "true",
            },
            clear=False,
        ):
            settings = eval_settings(args)

        self.assertEqual(settings.model_routing_mode, "adaptive")
        self.assertEqual(settings.fast_model, "gemini-fast")
        self.assertEqual(settings.smart_model, "gemini-smart")
        self.assertEqual(settings.model_routing_smart_threshold, 1.75)
        self.assertEqual(settings.routing_classifier_mode, "active")
        self.assertEqual(settings.routing_classifier_model, "gemini-classifier")
        self.assertEqual(settings.gemini_fast_thinking_level, "minimal")
        self.assertEqual(settings.gemini_smart_thinking_level, "medium")

    def test_eval_settings_rejects_invalid_web_search_flag(self):
        args = SimpleNamespace(
            provider="gemini",
            model="gemini-3.5-flash-lite",
            usage_log="",
            gemini_thinking_level=None,
            routing_mode="fixed",
        )
        with patch.dict(
            "os.environ",
            {"GEMINI_API_KEY": "test-key", "CHAT_WEB_SEARCH": "sometimes"},
            clear=False,
        ), self.assertRaises(ValueError):
            eval_settings(args)

    def test_python_response_validators_parse_without_execution(self):
        valid = "설명\n```python\ndef solve():\n    return 1\n```"
        invalid = "```python\ndef solve():\nreturn 1\n```"
        self.assertEqual(
            response_validation_errors(valid, ["python_fenced_code", "python_syntax"]),
            [],
        )
        errors = response_validation_errors(
            invalid,
            ["python_fenced_code", "python_syntax"],
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("구문 오류", errors[0])
        self.assertEqual(
            response_validation_errors("print(1)", ["python_fenced_code", "python_syntax"]),
            ["python 코드 블록이 없습니다."],
        )


class EvalRunnerAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_case_passes_channel_context_to_llm(self):
        class FakeLLM:
            settings = SimpleNamespace(history_turns=12, raw_retention_turns=1000, provider="test", model="fake")

            def __init__(self):
                self.contexts = []

            async def answer(self, store, scope, name, content, **kwargs):
                self.contexts.append(kwargs["channel_context"])
                return "ok"

        context = [{"user_id": "99", "name": "A", "role": "user", "content": "직전 발언"}]
        case = {
            "id": "channel",
            "mode": "server",
            "speaker": "B",
            "input": "배고파",
            "channel_context": context,
            "expected": "현재 화자에게 답한다.",
        }
        llm = FakeLLM()

        result = await run_case(llm, case)

        self.assertEqual(llm.contexts, [context])
        self.assertEqual(result["channel_context"], context)
        self.assertEqual(result["responses"], ["ok"])
        self.assertEqual(result["error"], "")
        self.assertEqual(result["validation_errors"], [])
        self.assertEqual(len(result["turn_ids"]), 1)
        self.assertTrue(result["turn_ids"][0])
        self.assertEqual(result["routing"], [])

    async def test_run_case_applies_eval_only_channel_budget_and_reports_budgets(self):
        class FakeLLM:
            settings = SimpleNamespace(
                history_turns=12,
                raw_retention_turns=1000,
                history_max_chars=12000,
                lore_max_chars=3200,
                lore_max_items=6,
                provider="test",
                model="fake",
            )

            def __init__(self):
                self.contexts = []

            async def answer(self, store, scope, name, content, **kwargs):
                self.contexts.append(kwargs["channel_context"])
                return "ok"

        context = [
            {
                "message_id": "1",
                "context_kind": "channel_ambient",
                "user_id": "99",
                "content": "a" * 100,
            },
            {
                "message_id": "2",
                "context_kind": "speaker_thread",
                "user_id": str(910001),
                "content": "s" * 100,
            },
        ]
        case = {
            "id": "budget",
            "mode": "server",
            "speaker": "B",
            "input": "계속",
            "channel_context": context,
            "expected": "문맥을 유지한다.",
        }
        llm = FakeLLM()

        result = await run_case(llm, case, eval_channel_context_chars=80)

        self.assertEqual(len(llm.contexts), 1)
        self.assertEqual([row["message_id"] for row in llm.contexts[0]], ["2"])
        self.assertEqual(len(llm.contexts[0][0]["content"]), 80)
        self.assertEqual(result["channel_context"], context)
        self.assertEqual(result["eval_budgets"], {
            "channel_context_chars": 80,
            "history_max_chars": 12000,
            "lore_max_chars": 3200,
            "lore_max_items": 6,
        })

    async def test_run_case_exposes_sanitized_visual_fixture_to_llm(self):
        class FakeLLM:
            settings = SimpleNamespace(history_turns=12, raw_retention_turns=1000, provider="test", model="fake")

            def __init__(self):
                self.visuals = []

            async def answer(self, store, scope, name, content, **kwargs):
                self.visuals.append(CURRENT_VISUAL_INPUTS.get())
                return "ok"

        case = {
            "id": "visual",
            "mode": "server",
            "speaker": "A",
            "input": "히나야",
            "visuals": [{
                "fixture": "evals/fixtures/visual-not-hina.png.b64",
                "mime_type": "image/png",
                "name": "visual-not-hina.png",
            }],
            "expected": "이미지를 자기 자신으로 오인하지 않는다.",
        }
        llm = FakeLLM()

        result = await run_case(llm, case)

        self.assertEqual(result["error"], "")
        self.assertEqual(len(llm.visuals), 1)
        self.assertEqual(len(llm.visuals[0]), 1)
        self.assertEqual(llm.visuals[0][0].mime_type, "image/png")
        self.assertEqual(llm.visuals[0][0].source, "attachment")
        self.assertEqual(llm.visuals[0][0].context_kind, "current_message")
        self.assertEqual(CURRENT_VISUAL_INPUTS.get(), ())
        self.assertEqual(result["visuals"], case["visuals"])


def test_attach_routing_results_reports_actual_answer_model_and_tier(tmp_path):
    usage = tmp_path / "usage.jsonl"
    usage.write_text(
        json.dumps({
            "turn_id": "turn-a",
            "operation": "model_route_classify",
            "model": "classifier",
            "model_tier": "fast",
        }) + "\n" +
        json.dumps({
            "turn_id": "turn-a",
            "operation": "answer",
            "provider": "gemini",
            "model": "gemini-smart",
            "model_tier": "smart",
            "model_route_baseline_tier": "fast",
            "model_route_decision_source": "semantic",
            "semantic_route_status": "completed",
            "semantic_route_level": "medium",
            "model_route_margin": 0.5,
            "requested_thinking_level": "medium",
        }) + "\n",
        encoding="utf-8",
    )
    results = [{"turn_ids": ["turn-a"], "routing": []}]

    attach_routing_results(results, str(usage))

    assert results[0]["routing"] == [{
        "turn_id": "turn-a",
        "provider": "gemini",
        "model": "gemini-smart",
        "model_tier": "smart",
        "model_route_baseline_tier": "fast",
        "model_route_decision_source": "semantic",
        "semantic_route_status": "completed",
        "semantic_route_level": "medium",
        "model_route_margin": 0.5,
        "requested_thinking_level": "medium",
    }]


def test_production_quality_cases_are_sanitized_and_cover_live_failure_shapes():
    cases = read_cases(Path("evals/production_quality_cases.jsonl"))
    ids = {case["id"] for case in cases}
    assert ids == {
        "production_temporal_continuity_same_session",
        "production_profane_game_complaint_not_policed",
        "production_unknown_meme_sequence_not_scolded",
        "production_multilingual_partial_understanding",
        "production_world_followup_answers_hypothetical",
        "production_multi_bot_addressee_not_self",
        "production_current_user_first_person_not_assistant_self",
        "production_ambiguous_deictic_does_not_invent",
        "production_visual_address_not_self_attribution",
        "production_replied_visual_not_automatic_self_experience",
        "production_programming_statement_not_missing_input",
        "production_unverified_relationship_not_denied",
        "production_previous_relationship_denial_can_be_corrected",
        "production_new_visual_not_prior_assistant_identity_guess",
        "production_other_speaker_situation_not_inherited",
        "production_other_speaker_joke_not_personal_history",
        "production_assistant_guess_not_user_confirmation",
        "production_shared_topic_across_speakers_preserved",
        "production_explicit_other_speaker_reference_preserved",
    }
    suite_ids = {
        line.strip()
        for line in Path("evals/suites/production-quality.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    assert suite_ids == ids
    raw = Path("evals/production_quality_cases.jsonl").read_text(encoding="utf-8")
    assert "478976784881287178" not in raw
    assert "135336096480493568" not in raw
    assert "1548019497628082196" not in raw


def test_tone_cases_include_valid_speaker_switches():
    cases = read_cases(Path("evals/tone_cases.jsonl"))
    case = next(row for row in cases if row["id"] == "speaker_switch_does_not_transfer_anger")
    assert len(case_turns(case)) == 4


def test_tone_cases_include_relationship_honorific_perspective():
    cases = read_cases(Path("evals/tone_cases.jsonl"))
    case = next(row for row in cases if row["id"] == "relationship_honorific_perspective")
    assert "호시노 선배" in case["expected"]
    assert "유메 선배" in case["expected"]


def test_tone_cases_include_conversational_baseline_regressions():
    cases = read_cases(Path("evals/tone_cases.jsonl"))
    ids = {row["id"] for row in cases}
    assert "informational_question_not_rejected_as_off_topic" in ids
    assert "single_silly_message_not_scolded" in ids
    assert "avoid_repetitive_reaction_vocabulary" in ids


def test_tone_cases_include_warm_banter_and_negative_context_regressions():
    cases = {row["id"]: row for row in read_cases(Path("evals/tone_cases.jsonl"))}
    assert {
        "banter_shared_fun_not_productivity_policing",
        "banter_group_join_not_collective_hostility",
        "banter_repair_after_unfair_assistant_accusation",
        "banter_boundary_specific_not_generalized",
        "banter_dm_calm_enjoyment",
    } <= cases.keys()
    group = cases["banter_group_join_not_collective_hostility"]
    assert len(group["channel_context"]) == 4
    boundary = cases["banter_boundary_specific_not_generalized"]
    assert boundary["turns"][0]["user_id"] != boundary["turns"][1]["user_id"]


def test_emotional_expression_suite_references_valid_cases():
    cases = {row["id"]: row for row in read_cases(Path("evals/tone_cases.jsonl"))}
    suite = Path("evals/suites/emotional-expression.txt")
    suite_ids = [
        line.strip() for line in suite.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert len(suite_ids) == len(set(suite_ids))
    assert set(suite_ids) <= cases.keys()
    assert {key for key in cases if key.startswith("emotion_range_")} <= set(suite_ids)
    assert {cases[key]["mode"] for key in suite_ids} == {"server", "dm", "special_dm"}
    assert {"direct_insult_sets_boundary", "ordinary_affection_not_relationship_escalation"} <= set(
        suite_ids
    )


def test_tone_cases_include_response_planning_leakage_regressions():
    cases = read_cases(Path("evals/tone_cases.jsonl"))
    by_id = {row["id"]: row for row in cases}
    stage = by_id["rp_stage_direction_does_not_leak_response_planning"]
    action_rp = by_id["action_style_rp_uses_dialogue_not_stage_direction"]
    mention = by_id["mention_like_request_does_not_leak_response_planning"]

    assert stage["input"] == "(자는 중)"
    assert "답변 구상" in stage["expected"]
    assert action_rp["input"] == "히나 마구 쓰다듬어주기"
    assert "무대 지시" in action_rp["expected"]
    assert "@example_user" in mention["input"]
    assert "response-planning scaffold" in mention["expected"]


def test_invalid_speaker_turns_are_rejected(tmp_path):
    import pytest

    path = tmp_path / "cases.jsonl"
    for mode, turn in [
        ("dm", {"input": "안녕", "speaker": "A", "user_id": 1}),
        ("server", {"input": "안녕", "speaker": "A", "user_id": True}),
        ("server", {"input": "안녕", "speaker": "A", "user_id": -1}),
        ("server", {"input": "안녕", "speaker": "A"}),
    ]:
        path.write_text(json.dumps({"id": "bad", "mode": mode, "turns": [turn],
                                    "expected": "test"}), encoding="utf-8")
        with pytest.raises(ValueError):
            read_cases(path)


class SpeakerSwitchTests(unittest.IsolatedAsyncioTestCase):
    async def test_generated_channel_context_follows_speakers_and_keeps_memory_isolated(self):
        class FakeLLM:
            settings = SimpleNamespace(history_turns=12, raw_retention_turns=1000, provider="test", model="fake")

            def __init__(self):
                self.calls = []

            async def answer(self, store, scope, name, content, **kwargs):
                self.calls.append((scope.user_id, name, kwargs["channel_context"],
                                   [row["content"] for row in store.history(scope)]))
                return f"reply {name}"

        case = {"id": "switch", "mode": "server", "expected": "화자 격리", "turns": [
            {"user_id": 101, "speaker": "A", "input": "장난"},
            {"user_id": 102, "speaker": "B", "input": "안녕"},
            {"user_id": 101, "speaker": "A", "input": "질문"},
        ]}
        llm = FakeLLM()
        result = await run_case(llm, case)
        self.assertEqual(result["error"], "")
        self.assertEqual(llm.calls[0][2], [])
        self.assertEqual(llm.calls[1][0:2], (102, "B"))
        self.assertEqual(llm.calls[1][3], [])
        self.assertEqual(llm.calls[1][2][0]["user_id"], "101")
        self.assertEqual(llm.calls[1][2][1]["reply_target_user_id"], "101")
        self.assertEqual(llm.calls[1][2][1]["content"], "reply A")
        self.assertEqual(llm.calls[2][3], ["장난"])
        self.assertEqual(result["speakers"][1], {"user_id": 102, "speaker": "B"})
        self.assertNotIn("channel_context", case)


if __name__ == "__main__":
    unittest.main()
