import argparse
import ast
import asyncio
import base64
import binascii
import json
import os
import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv

from hina_bot.ai.runtime_llm import LLM
from hina_bot.ai.vision import CURRENT_VISUAL_INPUTS, VisualInput
from hina_bot.core.admin_db import AdminDatabase
from hina_bot.core.config import (
    GEMINI_THINKING_LEVELS,
    SUPPORTED_MODEL_PROVIDERS,
    Settings,
    migrate_legacy_env_values,
)
from hina_bot.core.conversation_session import DEFAULT_HISTORY_MAX_CHARS, DEFAULT_HISTORY_TURNS
from hina_bot.core.observability import CURRENT_TURN_ID, new_turn_id
from hina_bot.core.routing import Scope
from hina_bot.core.store import Store

DEFAULT_CASES = Path("evals/character_lore_cases.jsonl")
DEFAULT_RESULTS_DIR = Path("data/evals")
EVAL_USER_ID = 910001
SPECIAL_EVAL_USER_ID = 910002
EVAL_GUILD_ID = 920001
EVAL_CHANNEL_ID = 930001
VALIDATORS = frozenset({"python_fenced_code", "python_syntax"})
EVAL_VISUAL_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})
PROJECT_ROOT = Path(__file__).resolve().parents[3]
EVAL_FIXTURE_ROOT = (PROJECT_ROOT / "evals" / "fixtures").resolve()
_PYTHON_FENCE = re.compile(r"```(?:python|py)\s*\n(.*?)```", re.IGNORECASE | re.DOTALL)


def response_validation_errors(response: str, validators: list[str]) -> list[str]:
    """Run deterministic checks on the final response without executing generated code."""

    blocks = _PYTHON_FENCE.findall(response)
    errors = []
    if "python_fenced_code" in validators and not blocks:
        errors.append("python 코드 블록이 없습니다.")
    if "python_syntax" in validators:
        if not blocks:
            if "python_fenced_code" not in validators:
                errors.append("구문을 검사할 python 코드 블록이 없습니다.")
        else:
            for index, code in enumerate(blocks, 1):
                try:
                    ast.parse(code)
                except SyntaxError as exc:
                    location = f"{exc.lineno}:{exc.offset}" if exc.lineno else "알 수 없음"
                    errors.append(f"python 코드 블록 {index} 구문 오류({location}): {exc.msg}")
    return errors


def read_cases(path: Path) -> list[dict]:
    cases = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            case = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{number}: {exc}") from exc
        if not isinstance(case.get("id"), str) or not case["id"].strip():
            raise ValueError(f"{path}:{number}: id가 필요합니다.")
        if not isinstance(case.get("expected"), str) or not case["expected"].strip():
            raise ValueError(f"{path}:{number}: expected가 필요합니다.")
        if "turns" in case:
            turns = case["turns"]
            if not isinstance(turns, list) or not turns:
                raise ValueError(f"{path}:{number}: turns는 비어 있지 않은 배열이어야 합니다.")
            for turn in turns:
                if isinstance(turn, str) and turn.strip():
                    continue
                if (isinstance(turn, dict) and case.get("mode") == "server"
                        and isinstance(turn.get("input"), str) and turn["input"].strip()
                        and type(turn.get("user_id")) is int and turn["user_id"] > 0
                        and isinstance(turn.get("speaker"), str) and turn["speaker"].strip()):
                    continue
                raise ValueError(
                    f"{path}:{number}: turn은 문자열 또는 server 모드의 "
                    "{input, user_id(양의 정수), speaker} 객체여야 합니다."
                )
        elif not isinstance(case.get("input"), str) or not case["input"].strip():
            raise ValueError(f"{path}:{number}: input 또는 turns가 필요합니다.")
        mode = case.get("mode", "dm")
        if mode not in {"dm", "special_dm", "server"}:
            raise ValueError(f"{path}:{number}: mode는 dm, special_dm, server 중 하나여야 합니다.")
        channel_context = case.get("channel_context", [])
        if (not isinstance(channel_context, list)
                or any(not isinstance(row, dict)
                       or not isinstance(row.get("content"), str)
                       or not row["content"].strip()
                       for row in channel_context)):
            raise ValueError(f"{path}:{number}: channel_context는 content가 있는 객체 배열이어야 합니다.")
        visuals = case.get("visuals", [])
        if not isinstance(visuals, list):
            raise TypeError(f"{path}:{number}: visuals는 객체 배열이어야 합니다.")
        if visuals and "turns" in case:
            raise ValueError(f"{path}:{number}: visuals는 현재 single-turn eval에서만 지원합니다.")
        for visual in visuals:
            if not isinstance(visual, dict):
                raise TypeError(f"{path}:{number}: visual은 객체여야 합니다.")
            fixture = visual.get("fixture")
            mime_type = visual.get("mime_type")
            if not isinstance(fixture, str) or not fixture.strip():
                raise ValueError(f"{path}:{number}: visual.fixture가 필요합니다.")
            fixture_path = Path(fixture)
            if (
                fixture_path.is_absolute()
                or ".." in fixture_path.parts
                or fixture_path.parts[:2] != ("evals", "fixtures")
            ):
                raise ValueError(
                    f"{path}:{number}: visual.fixture는 evals/fixtures 아래 상대 경로여야 합니다."
                )
            if mime_type not in EVAL_VISUAL_MIME_TYPES:
                supported = ", ".join(sorted(EVAL_VISUAL_MIME_TYPES))
                raise ValueError(
                    f"{path}:{number}: visual.mime_type은 다음 중 하나여야 합니다: {supported}"
                )
            context_kind = visual.get("context_kind", "current_message")
            if context_kind not in {
                "current_message", "replied_message", "reply_origin_source",
                "recent_channel_message",
            }:
                raise ValueError(f"{path}:{number}: visual.context_kind가 잘못되었습니다.")
            reference_strength = visual.get("reference_strength")
            if reference_strength is not None and reference_strength not in {
                "current_message", "explicit_reply", "prior_explicit_reply",
                "passive_recent",
            }:
                raise ValueError(f"{path}:{number}: visual.reference_strength가 잘못되었습니다.")
            if visual.get("source", "attachment") not in {"attachment", "emoji", "sticker"}:
                raise ValueError(f"{path}:{number}: visual.source가 잘못되었습니다.")
            for field in (
                "name", "message_id", "author_name", "author_user_id",
                "message_content", "at",
            ):
                if not isinstance(visual.get(field, ""), str):
                    raise TypeError(f"{path}:{number}: visual.{field}는 문자열이어야 합니다.")
        validators = case.get("validators", [])
        if (not isinstance(validators, list)
                or any(not isinstance(value, str) or value not in VALIDATORS
                       for value in validators)):
            supported = ", ".join(sorted(VALIDATORS))
            raise ValueError(f"{path}:{number}: validators는 다음 값의 배열이어야 합니다: {supported}")
        cases.append(case)
    ids = [case["id"] for case in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("eval case id가 중복됩니다.")
    return cases


def _provider_key(provider: str) -> str:
    variable = {
        "openai": "OPENAI_API_KEY",
        "gemini": "GEMINI_API_KEY",
        "openrouter": "OPENROUTER_API_KEY",
    }[provider]
    value = os.getenv(variable, "").strip()
    if not value:
        raise ValueError(f"{variable}가 필요합니다.")
    return value


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized not in {"true", "false"}:
        raise ValueError(f"{name}는 true 또는 false여야 합니다.")
    return normalized == "true"


def _arg(args, name: str, default=None):
    return getattr(args, name, default)


_CHANNEL_CONTEXT_PRIORITY = {
    "reply_reference_source": 0,
    "reply_origin_source": 0,
    "reply_origin_request": 0,
    "replied_message": 0,
    "prior_reply_source": 1,
    "speaker_thread": 2,
    "target_user_history": 3,
    "speaker_related": 4,
    "channel_ambient": 5,
}


def rebudget_channel_context(
    rows: list[dict],
    budget: int | None,
    current_user_id: int | str,
) -> list[dict]:
    """Apply an eval-only char budget while preserving stronger context first."""

    copied = [dict(row) for row in rows]
    if budget is None:
        return copied

    remaining = max(0, int(budget))
    current = str(current_user_id)

    def priority(index_row):
        index, row = index_row
        kind = str(row.get("context_kind") or "")
        if kind in _CHANNEL_CONTEXT_PRIORITY:
            level = _CHANNEL_CONTEXT_PRIORITY[kind]
        else:
            author = str(row.get("author_user_id") or row.get("user_id") or "")
            reply_target = str(row.get("reply_target_user_id") or "")
            level = 2 if author == current or reply_target == current else 4
        return level, -index

    selected: list[tuple[int, dict]] = []
    for index, row in sorted(enumerate(copied), key=priority):
        if remaining <= 0:
            break
        content = str(row.get("content", ""))
        if not content and not row.get("has_visual"):
            continue
        item = dict(row)
        if len(content) > remaining:
            item["content"] = content[:remaining]
            item["truncated"] = True
        remaining -= len(item.get("content", ""))
        selected.append((index, item))

    selected.sort(key=lambda item: item[0])
    return [row for _, row in selected]


def eval_settings(args) -> Settings:
    load_dotenv(Path.cwd() / ".env.local", override=False)
    load_dotenv(Path.cwd() / ".env", override=False)

    routing_mode = (_arg(args, "routing_mode", "fixed") or "fixed").strip().lower()
    if routing_mode not in {"fixed", "adaptive"}:
        raise ValueError("--routing-mode는 fixed 또는 adaptive여야 합니다.")

    provider = (args.provider or os.getenv("LLM_PROVIDER", "openai")).strip().lower()
    if provider not in SUPPORTED_MODEL_PROVIDERS:
        raise ValueError("--provider는 openai, gemini, openrouter 중 하나여야 합니다.")
    _provider_key(provider)

    fast_model = (
        _arg(args, "fast_model", "")
        or os.getenv("LLM_FAST_MODEL", "").strip()
    )
    model = (
        args.model
        or migrate_legacy_env_values(os.environ, warn=True).get("LLM_MODEL", "").strip()
        or (fast_model if routing_mode == "adaptive" else "")
        or ("gpt-4.1-mini" if provider == "openai" else "")
    )
    if not model:
        raise ValueError("--model 또는 LLM_MODEL이 필요합니다.")

    fast_model = fast_model or model
    smart_model = (
        _arg(args, "smart_model", "")
        or os.getenv("LLM_SMART_MODEL", "").strip()
        or model
    )
    community = os.getenv("COMMUNITY_LORE", "true").lower()
    if community not in {"true", "false"}:
        raise ValueError("COMMUNITY_LORE는 true 또는 false여야 합니다.")

    gemini_thinking_level = (
        _arg(args, "gemini_thinking_level", None)
        or os.getenv("GEMINI_THINKING_LEVEL", "low")
    ).strip().lower()
    gemini_fast_thinking_level = (
        _arg(args, "gemini_fast_thinking_level", None)
        or os.getenv("GEMINI_FAST_THINKING_LEVEL", "minimal")
    ).strip().lower()
    gemini_smart_thinking_level = (
        _arg(args, "gemini_smart_thinking_level", None)
        or os.getenv("GEMINI_SMART_THINKING_LEVEL", "medium")
    ).strip().lower()
    for variable, level in (
        ("GEMINI_THINKING_LEVEL", gemini_thinking_level),
        ("GEMINI_FAST_THINKING_LEVEL", gemini_fast_thinking_level),
        ("GEMINI_SMART_THINKING_LEVEL", gemini_smart_thinking_level),
    ):
        if level not in GEMINI_THINKING_LEVELS:
            allowed = ", ".join(sorted(GEMINI_THINKING_LEVELS))
            raise ValueError(f"{variable}은 {allowed} 중 하나여야 합니다.")

    classifier_mode = (
        (
            _arg(args, "routing_classifier_mode", None)
            or os.getenv("ROUTING_CLASSIFIER_MODE", "")
            or "active"
        ).strip().lower()
        if routing_mode == "adaptive"
        else "off"
    )
    if classifier_mode not in {"off", "shadow", "active"}:
        raise ValueError("--routing-classifier-mode는 off, shadow, active 중 하나여야 합니다.")
    classifier_provider = (
        _arg(args, "routing_classifier_provider", None)
        or os.getenv("ROUTING_CLASSIFIER_PROVIDER", "")
        or provider
    ).strip().lower()
    if classifier_provider not in SUPPORTED_MODEL_PROVIDERS:
        raise ValueError("--routing-classifier-provider가 올바르지 않습니다.")
    classifier_model = (
        _arg(args, "routing_classifier_model", None)
        or os.getenv("ROUTING_CLASSIFIER_MODEL", "").strip()
        or fast_model
    )
    threshold = float(
        _arg(args, "smart_threshold", None)
        or os.getenv("MODEL_ROUTING_SMART_THRESHOLD", "2.0")
    )
    chat_web_search = _env_bool("CHAT_WEB_SEARCH", True)

    base = Settings(
        discord_token="eval-only",
        provider=provider,
        openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        openrouter_api_key=os.getenv("OPENROUTER_API_KEY", "").strip(),
        model=model,
        model_routing_mode=routing_mode,
        model_routing_smart_threshold=threshold,
        fast_model=fast_model,
        smart_model=smart_model,
        fast_output_tokens=int(os.getenv("FAST_MAX_OUTPUT_TOKENS", "4096")),
        smart_output_tokens=int(os.getenv("SMART_MAX_OUTPUT_TOKENS", "8192")),
        routing_classifier_mode=classifier_mode,
        routing_classifier_provider=classifier_provider,
        routing_classifier_model=classifier_model,
        routing_classifier_api_key=os.getenv("ROUTING_CLASSIFIER_API_KEY", "").strip(),
        routing_classifier_timeout_seconds=float(
            os.getenv("ROUTING_CLASSIFIER_TIMEOUT_SECONDS", "4")
        ),
        routing_classifier_max_output_tokens=int(
            os.getenv("ROUTING_CLASSIFIER_MAX_OUTPUT_TOKENS", "256")
        ),
        db_path=os.getenv("DATABASE_PATH", "data/hina.sqlite3"),
        prompt_path=os.getenv("CHARACTER_PROMPT_PATH", ""),
        output_tokens=int(os.getenv("MAX_OUTPUT_TOKENS", "1000")),
        history_turns=int(os.getenv("HISTORY_TURNS", str(DEFAULT_HISTORY_TURNS))),
        raw_retention_turns=int(os.getenv("RAW_RETENTION_TURNS", "1000")),
        history_max_chars=(
            _arg(args, "history_max_chars", None)
            if _arg(args, "history_max_chars", None) is not None
            else int(os.getenv("HISTORY_MAX_CHARS", str(DEFAULT_HISTORY_MAX_CHARS)))
        ),
        usage_log_path=args.usage_log,
        special_dm_user_id=SPECIAL_EVAL_USER_ID,
        lore_path=os.getenv("LORE_PATH", ""),
        lore_max_items=(
            _arg(args, "lore_max_items", None)
            if _arg(args, "lore_max_items", None) is not None
            else int(os.getenv("LORE_MAX_ITEMS", "6"))
        ),
        lore_max_chars=(
            _arg(args, "lore_max_chars", None)
            if _arg(args, "lore_max_chars", None) is not None
            else int(os.getenv("LORE_MAX_CHARS", "3200"))
        ),
        community_lore=community == "true",
        gemini_thinking_level=gemini_thinking_level,
        gemini_fast_thinking_level=gemini_fast_thinking_level,
        gemini_smart_thinking_level=gemini_smart_thinking_level,
        chat_web_search=chat_web_search,
    )
    return replace(base, output_tokens=max(128, min(base.output_tokens, 4096)))

def scope_for(mode: str) -> Scope:
    if mode == "server":
        return Scope(EVAL_GUILD_ID, EVAL_CHANNEL_ID, EVAL_USER_ID)
    user_id = SPECIAL_EVAL_USER_ID if mode == "special_dm" else EVAL_USER_ID
    return Scope(None, EVAL_CHANNEL_ID, user_id)


def case_turns(case: dict) -> list[str]:
    if "turns" in case:
        return [turn if isinstance(turn, str) else turn["input"] for turn in case["turns"]]
    return [case["input"]]


def case_speakers(case: dict) -> list[dict]:
    default = {"user_id": scope_for(case.get("mode", "dm")).user_id,
               "speaker": case.get("speaker", "테스트 사용자")}
    return [dict(default) if isinstance(turn, str) else {
        "user_id": turn["user_id"], "speaker": turn["speaker"],
    } for turn in case.get("turns", [case.get("input", "")])]


def case_visuals(case: dict) -> tuple[VisualInput, ...]:
    visuals = []
    for item in case.get("visuals", []):
        fixture_path = (PROJECT_ROOT / item["fixture"]).resolve()
        if not fixture_path.is_relative_to(EVAL_FIXTURE_ROOT):
            raise ValueError("visual fixture가 evals/fixtures 경계를 벗어났습니다.")
        try:
            encoded = fixture_path.read_text(encoding="ascii")
            data = base64.b64decode("".join(encoded.split()), validate=True)
        except (OSError, UnicodeError, ValueError, binascii.Error) as exc:
            raise ValueError(f"visual fixture를 읽을 수 없습니다: {item['fixture']}") from exc
        context_kind = item.get("context_kind", "current_message")
        default_strength = {
            "current_message": "current_message",
            "replied_message": "explicit_reply",
            "reply_origin_source": "prior_explicit_reply",
            "recent_channel_message": "passive_recent",
        }[context_kind]
        visuals.append(VisualInput(
            data=data,
            mime_type=item["mime_type"],
            source=item.get("source", "attachment"),
            name=item.get("name", ""),
            context_kind=context_kind,
            reference_strength=item.get("reference_strength", default_strength),
            message_id=item.get("message_id", ""),
            author_name=item.get("author_name", ""),
            author_user_id=item.get("author_user_id", ""),
            message_content=item.get("message_content", ""),
            at=item.get("at", ""),
        ))
    return tuple(visuals)


async def run_case(
    llm: LLM,
    case: dict,
    *,
    eval_channel_context_chars: int | None = None,
) -> dict:
    mode = case.get("mode", "dm")
    scope = scope_for(mode)
    store = Store.create(
        ":memory:", history_turns=llm.settings.history_turns,
        raw_retention_turns=llm.settings.raw_retention_turns,
    )
    responses = []
    turn_ids = []
    error = ""
    channel_context = list(case.get("channel_context", []))
    speakers = case_speakers(case)
    try:
        for index, turn in enumerate(case_turns(case), 1):
            speaker = speakers[index - 1]
            scope = replace(scope, user_id=speaker["user_id"])
            turn_id = new_turn_id()
            turn_ids.append(turn_id)
            turn_token = CURRENT_TURN_ID.set(turn_id)
            visual_token = CURRENT_VISUAL_INPUTS.set(case_visuals(case))
            try:
                effective_channel_context = rebudget_channel_context(
                    channel_context,
                    eval_channel_context_chars,
                    scope.user_id,
                )
                reply = await llm.answer(
                    store, scope, speaker["speaker"], turn,
                    public_context=[], channel_context=effective_channel_context,
                    emoji_catalog=[], use_memory=True,
                )
            finally:
                CURRENT_VISUAL_INPUTS.reset(visual_token)
                CURRENT_TURN_ID.reset(turn_token)
            responses.append(reply)
            store.add(scope, index, turn, reply)
            if mode == "server":
                # Keep actual generated replies visible when the next turn changes speaker.
                channel_context.extend([
                    {"message_id": str(index), "user_id": str(scope.user_id),
                     "author_user_id": str(scope.user_id), "name": speaker["speaker"],
                     "role": "user", "content": turn, "direct_trigger": True},
                    {"message_id": f"eval-reply-{index}", "user_id": "",
                     "author_user_id": None, "reply_target_user_id": str(scope.user_id),
                     "name": "히나", "role": "assistant", "content": reply},
                ])
                channel_context = channel_context[-12:]
    except Exception as exc:  # noqa: BLE001 - keep the remaining eval batch running
        error = f"{type(exc).__name__}: {exc}"
    finally:
        store.close()
    validation_errors = (
        response_validation_errors(responses[-1], case.get("validators", []))
        if responses and not error
        else []
    )
    return {
        "id": case["id"],
        "mode": mode,
        "input": case.get("input", ""),
        "turns": case_turns(case),
        "channel_context": case.get("channel_context", []),
        "visuals": case.get("visuals", []),
        "speakers": speakers,
        "expected": case["expected"],
        "responses": responses,
        "turn_ids": turn_ids,
        "routing": [],
        "error": error,
        "validators": case.get("validators", []),
        "validation_errors": validation_errors,
        "provider": llm.settings.provider,
        "model": llm.settings.model,
        "routing_mode": getattr(llm.settings, "model_routing_mode", "fixed"),
        "fast_model": getattr(llm.settings, "fast_model", llm.settings.model),
        "smart_model": getattr(llm.settings, "smart_model", llm.settings.model),
        "thinking_level": (
            llm.settings.gemini_thinking_level
            if llm.settings.provider == "gemini"
            else ""
        ),
        "eval_budgets": {
            "channel_context_chars": eval_channel_context_chars,
            "history_max_chars": getattr(llm.settings, "history_max_chars", None),
            "lore_max_chars": getattr(llm.settings, "lore_max_chars", None),
            "lore_max_items": getattr(llm.settings, "lore_max_items", None),
        },
    }



_ROUTE_RESULT_FIELDS = (
    "provider",
    "model",
    "model_tier",
    "model_route_baseline_tier",
    "model_route_decision_source",
    "semantic_route_status",
    "semantic_route_level",
    "model_route_margin",
    "requested_thinking_level",
)


def attach_routing_results(results: list[dict], usage_log: str) -> None:
    wanted = {
        turn_id
        for result in results
        for turn_id in result.get("turn_ids", ())
        if isinstance(turn_id, str) and turn_id
    }
    answer_rows: dict[str, dict] = {}
    path = Path(usage_log) if usage_log else None
    if path is not None and path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            turn_id = row.get("turn_id")
            if (
                turn_id in wanted
                and row.get("operation") == "answer"
                and isinstance(turn_id, str)
            ):
                answer_rows[turn_id] = row

    for result in results:
        routing = []
        for turn_id in result.get("turn_ids", ()):
            row = answer_rows.get(turn_id, {})
            item = {"turn_id": turn_id}
            item.update({
                key: row[key]
                for key in _ROUTE_RESULT_FIELDS
                if key in row
            })
            routing.append(item)
        result["routing"] = routing


def write_results(results: list[dict], output: Path) -> tuple[Path, Path]:
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("".join(
        json.dumps(row, ensure_ascii=False) + "\n" for row in results
    ), encoding="utf-8")
    report = output.with_suffix(".md")
    lines = [
        "# Hina character eval results",
        "",
        f"- cases: {len(results)}",
        f"- provider: `{results[0]['provider'] if results else ''}`",
        f"- model: `{results[0]['model'] if results else ''}`",
        f"- routing mode: `{results[0]['routing_mode'] if results else ''}`",
        (
            f"- FAST / SMART: `{results[0]['fast_model'] if results else ''}` / "
            f"`{results[0]['smart_model'] if results else ''}`"
        ),
        f"- thinking level: `{results[0]['thinking_level'] if results else ''}`",
        (
            "- eval budgets: "
            + (
                json.dumps(results[0]["eval_budgets"], ensure_ascii=False)
                if results
                else "{}"
            )
        ),
        f"- errors: {sum(bool(row['error']) for row in results)}",
        f"- validator failures: {sum(bool(row['validation_errors']) for row in results)}",
        "",
        "각 케이스의 `expected`와 실제 응답을 비교해 PASS/FAIL을 수동으로 판정하세요.",
        "실패한 사례는 `evals/character_lore_cases.jsonl`에 회귀 테스트로 남기는 것을 권장합니다.",
        "",
    ]
    for row in results:
        attempt = f", attempt {row['attempt']}" if "attempt" in row else ""
        lines += [f"## {row['id']} ({row['mode']}{attempt})", "",
                  f"**Expected:** {row['expected']}", ""]
        if row["channel_context"]:
            context_text = json.dumps(row["channel_context"], ensure_ascii=False, indent=2)
            lines += ["**Channel context**", "", "```json", context_text, "```", ""]
        if row.get("visuals"):
            visual_text = json.dumps(row["visuals"], ensure_ascii=False, indent=2)
            lines += ["**Visual fixtures**", "", "```json", visual_text, "```", ""]
        if row["error"]:
            lines += [f"**ERROR:** `{row['error']}`", ""]
        if row["validation_errors"]:
            lines += ["**Validator failures**", ""]
            lines += [f"- {message}" for message in row["validation_errors"]]
            lines.append("")
        for index, (turn, response) in enumerate(zip(row["turns"], row["responses"]), 1):
            speaker = row["speakers"][index - 1]
            route = (
                row.get("routing", [])[index - 1]
                if index <= len(row.get("routing", []))
                else {}
            )
            route_bits = [
                str(route.get("model_tier") or ""),
                str(route.get("model") or ""),
                str(route.get("semantic_route_level") or ""),
                str(route.get("model_route_decision_source") or ""),
            ]
            route_text = " / ".join(value for value in route_bits if value) or "unknown"
            lines += [f"**Turn {index} input ({speaker['speaker']}, {speaker['user_id']})**",
                      "", f"> {turn}", "", f"**Routing:** `{route_text}`",
                      "", "**Response**", "", response, ""]
        lines += ["---", ""]
    report.write_text("\n".join(lines), encoding="utf-8")
    return output, report


async def run(args) -> None:
    cases = read_cases(Path(args.cases))
    if args.id:
        wanted = set(args.id)
        cases = [case for case in cases if case["id"] in wanted]
        missing = wanted - {case["id"] for case in cases}
        if missing:
            raise ValueError(f"없는 eval id: {', '.join(sorted(missing))}")
    if args.limit is not None:
        cases = cases[:args.limit]
    if not cases:
        raise ValueError("실행할 eval case가 없습니다.")

    settings = eval_settings(args)
    admin = AdminDatabase.copy_to_memory(
        getattr(args, "admin_database", None) or os.getenv("DATABASE_PATH")
    )
    try:
        llm = LLM(settings, admin_db=admin)
    except BaseException:
        admin.close()
        raise
    try:
        results = []
        total = len(cases) * args.repeat
        completed = 0
        for case in cases:
            for attempt in range(1, args.repeat + 1):
                completed += 1
                print(
                    f"[{completed}/{total}] {case['id']} (attempt {attempt}/{args.repeat})",
                    flush=True,
                )
                result = await run_case(
                    llm,
                    case,
                    eval_channel_context_chars=_arg(
                        args, "eval_channel_context_chars", None
                    ),
                )
                result["attempt"] = attempt
                results.append(result)
    finally:
        await llm.close()

    attach_routing_results(results, args.usage_log)

    if args.output:
        output = Path(args.output)
    else:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        output = DEFAULT_RESULTS_DIR / f"character-{stamp}.jsonl"
    jsonl_path, report_path = write_results(results, output)
    print(f"results: {jsonl_path}")
    print(f"report:  {report_path}")
    print(f"errors:  {sum(bool(row['error']) for row in results)}/{len(results)}")
    print(
        "validator failures:  "
        f"{sum(bool(row['validation_errors']) for row in results)}/{len(results)}"
    )


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="실제 모델로 히나 캐릭터·설정 회귀 테스트를 실행합니다.")
    root.add_argument("--admin-database", help="Read-only source copied into isolated evaluation memory")
    root.add_argument("--cases", default=str(DEFAULT_CASES))
    root.add_argument("--id", action="append", help="특정 case id만 실행합니다. 반복 지정할 수 있습니다.")
    root.add_argument("--limit", type=int, help="앞에서부터 N개 case만 실행합니다.")
    root.add_argument("--repeat", type=int, default=1, help="각 case 반복 횟수. 기본은 1입니다.")
    root.add_argument("--provider", help="openai, gemini, openrouter. 기본은 LLM_PROVIDER입니다.")
    root.add_argument("--model", help="fixed 평가 모델. 기본은 LLM_MODEL입니다.")
    root.add_argument(
        "--routing-mode",
        choices=("fixed", "adaptive"),
        default="fixed",
        help="fixed는 단일 모델, adaptive는 운영 model routing 경로를 평가합니다.",
    )
    root.add_argument("--fast-model", help="adaptive FAST 모델. 기본은 LLM_FAST_MODEL입니다.")
    root.add_argument("--smart-model", help="adaptive SMART 모델. 기본은 LLM_SMART_MODEL입니다.")
    root.add_argument("--smart-threshold", type=float, help="adaptive SMART threshold.")
    root.add_argument(
        "--routing-classifier-mode",
        choices=("off", "shadow", "active"),
        help="adaptive classifier mode. 미지정 시 환경값 또는 adaptive에서 active.",
    )
    root.add_argument(
        "--routing-classifier-provider",
        choices=sorted(SUPPORTED_MODEL_PROVIDERS),
        help="classifier provider.",
    )
    root.add_argument("--routing-classifier-model", help="classifier model.")
    root.add_argument(
        "--gemini-thinking-level",
        choices=sorted(GEMINI_THINKING_LEVELS),
        help="Gemini fixed eval의 thinking level. 기본은 GEMINI_THINKING_LEVEL 또는 low입니다.",
    )
    root.add_argument(
        "--gemini-fast-thinking-level",
        choices=sorted(GEMINI_THINKING_LEVELS),
        help="adaptive Gemini FAST thinking level.",
    )
    root.add_argument(
        "--gemini-smart-thinking-level",
        choices=sorted(GEMINI_THINKING_LEVELS),
        help="adaptive Gemini SMART thinking level.",
    )
    root.add_argument(
        "--eval-channel-context-chars",
        type=int,
        help=(
            "eval fixture channel_context에만 적용할 문자 budget. "
            "미지정 시 기존 fixture를 그대로 사용합니다."
        ),
    )
    root.add_argument("--history-max-chars", type=int, help="eval HISTORY_MAX_CHARS override.")
    root.add_argument("--lore-max-chars", type=int, help="eval LORE_MAX_CHARS override.")
    root.add_argument("--lore-max-items", type=int, help="eval LORE_MAX_ITEMS override.")
    root.add_argument("--output", help="결과 JSONL 경로. 같은 이름의 .md 리포트도 생성합니다.")
    root.add_argument("--usage-log", default="data/logs/eval-usage.jsonl")
    return root


def main() -> None:
    args = parser().parse_args()
    if args.limit is not None and args.limit <= 0:
        raise SystemExit("--limit은 양수여야 합니다.")
    if args.repeat <= 0:
        raise SystemExit("--repeat은 양수여야 합니다.")
    for name in (
        "eval_channel_context_chars",
        "history_max_chars",
        "lore_max_chars",
        "lore_max_items",
    ):
        value = getattr(args, name, None)
        if value is not None and value <= 0:
            raise SystemExit(f"--{name.replace('_', '-')}은 양수여야 합니다.")
    try:
        asyncio.run(run(args))
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()
