"""Provider-neutral local function tool definitions and bounded execution."""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from openai.types.responses import Response

from hina_bot.core.config import DEFAULT_LOCAL_TOOL_MAX_ROUNDS, LOCAL_TOOL_ROUND_LIMIT

from .local_tool_schema import argument_error, check_schema, omit_strict_nulls
from .openai_capabilities import supports_reference_image
from .openrouter_capabilities import selected_provider
from .prompts import load_prompt
from .provider_contract import stored_interaction_id
from .reference_context_blocks import REFERENCE_PREFIX, WEB_MEDIA_REFERENCE_PREFIX

JsonObject = dict[str, Any]
ToolHandler = Callable[..., Any | Awaitable[Any]]
HISTORY_MEDIA_TOOL_NAME = "get_message_media"


def supports_history_media(provider: str, model: str) -> bool:
    """Only known Gemini 3+ multimodal function-result models are enabled."""
    return provider == "gemini" and str(model).removeprefix("models/").startswith(
        ("gemini-3", "gemini-4")
    )


@dataclass(frozen=True)
class ToolMediaSupport:
    """Actual continuation's supported public-web media, not a global setting."""

    images: bool = False
    video: bool = False


class LocalToolError(RuntimeError):
    """Expected local-tool failure with a model-safe error code."""

    def __init__(self, code: str, *, detail: str | None = None):
        self.code = str(code or "tool_error")[:80]
        self.detail = detail
        super().__init__(self.code)


class ToolRoundLimitError(RuntimeError):
    """The model requested a local tool during tool-free finalization."""


@dataclass(frozen=True)
class LocalToolSpec:
    name: str
    description: str
    parameters: JsonObject

    def __post_init__(self) -> None:
        name = self.name.strip()
        if not name or len(name) > 64:
            raise ValueError("Local tool name must contain 1..64 characters")
        if not isinstance(self.parameters, dict) or self.parameters.get("type") != "object":
            raise ValueError("Local tool parameters must be an object JSON schema")
        check_schema(self.parameters)

    def provider_schema(self) -> dict:
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }


@dataclass(frozen=True)
class LocalToolCall:
    call_id: str
    name: str
    arguments: JsonObject | None
    error_code: str = ""


@dataclass(frozen=True)
class LocalToolResult:
    call_id: str
    name: str
    output: Any
    is_error: bool = False
    media: tuple[dict, ...] = field(default=(), repr=False)

    def provider_input(self, *, include_name: bool = False, native_media: bool = True) -> dict:
        payload = {"ok": not self.is_error, "result": self.output}
        item = {
            "type": "function_call_output",
            "call_id": self.call_id,
            "output": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        }
        if include_name:
            item["name"] = self.name
        if self.media and native_media:
            item["_hina_media"] = list(self.media)
        return item


@dataclass(frozen=True)
class LocalMediaOutput:
    """Metadata may be serialized; native media stays request-local."""

    output: JsonObject
    media: tuple[dict, ...] = field(repr=False)


@dataclass(frozen=True)
class ToolLoopResult:
    response: Any
    responses: tuple[Any, ...]
    local_calls: int
    final_request: dict = field(repr=False)
    recovery_evidence: tuple[dict, ...] = field(default=(), repr=False)
    recovered: bool = False


@dataclass(frozen=True)
class _RegisteredTool:
    spec: LocalToolSpec
    handler: ToolHandler
    unavailable_error: Callable[[], str | None] | None
    media_aware: bool = False
    hide_when: Callable[[], bool] | None = None
    on_invalid_arguments: Callable[[JsonObject | None, str], LocalToolError] | None = None


class LocalToolRegistry:
    """Explicit allowlist of local functions that the model may request."""

    def __init__(self):
        self._tools: dict[str, _RegisteredTool] = {}

    def register(
        self, spec: LocalToolSpec, handler: ToolHandler, *,
        unavailable_error: Callable[[], str | None] | None = None,
        media_aware: bool = False,
        hide_when: Callable[[], bool] | None = None,
        on_invalid_arguments: Callable[[JsonObject | None, str], LocalToolError] | None = None,
    ) -> None:
        if spec.name in self._tools:
            raise ValueError(f"Duplicate local tool: {spec.name}")
        self._tools[spec.name] = _RegisteredTool(
            spec, handler, unavailable_error, media_aware=media_aware,
            hide_when=hide_when, on_invalid_arguments=on_invalid_arguments,
        )

    def copy(self) -> LocalToolRegistry:
        """Request-local registry copy: never mutate shared Discord tool handlers."""
        clone = LocalToolRegistry()
        clone._tools = self._tools.copy()
        return clone

    def schemas(self) -> list[dict]:
        unavailable = self.unadvertised_names()
        return [
            registered.spec.provider_schema()
            for name, registered in self._tools.items()
            if name not in unavailable
        ]

    def unadvertised_names(self) -> set[str]:
        """Hide exhausted tools; a handler may still serve a cached same-batch call."""
        return {
            name for name, tool in self._tools.items()
            if (tool.unavailable_error is not None and tool.unavailable_error())
            or (tool.hide_when is not None and tool.hide_when())
        }

    def __bool__(self) -> bool:
        return bool(self._tools)

    async def execute(self, call: LocalToolCall, *, allow_media: bool = False,
                      web_media: ToolMediaSupport | None = None,
                      strict: bool = False) -> LocalToolResult:
        web_media = web_media or ToolMediaSupport()
        registered = self._tools.get(call.name)
        if registered is None:
            return LocalToolResult(call.call_id, call.name, {"error": "unknown_tool"}, True)
        if call.name == HISTORY_MEDIA_TOOL_NAME and not allow_media:
            return LocalToolResult(call.call_id, call.name, {"error": "unsupported_provider"}, True)
        unavailable = registered.unavailable_error() if registered.unavailable_error else None
        if unavailable:
            return LocalToolResult(call.call_id, call.name, {"error": unavailable}, True)
        try:
            arguments = call.arguments
            if strict and arguments is not None:
                arguments = omit_strict_nulls(registered.spec.parameters, arguments)
            detail = ("arguments: expected JSON object" if call.error_code or arguments is None
                      else argument_error(registered.spec.parameters, arguments))
            if detail:
                if registered.on_invalid_arguments:
                    raise registered.on_invalid_arguments(arguments, detail)
                raise LocalToolError("invalid_arguments", detail=detail)
            output = (registered.handler(dict(arguments), web_media)
                      if registered.media_aware else registered.handler(dict(arguments)))
            if inspect.isawaitable(output):
                output = await output
            if isinstance(output, LocalMediaOutput):
                if call.name == HISTORY_MEDIA_TOOL_NAME:
                    if not allow_media:
                        raise LocalToolError("unsupported_provider")
                elif not registered.media_aware or not all(
                    part.get("type") == "input_text"
                    or part.get("type") == "input_image" and web_media.images
                    or part.get("type") == "input_video" and web_media.video
                    for part in output.media
                ):
                    raise LocalToolError("unsupported_provider")
                json.dumps(output.output, ensure_ascii=False)
                return LocalToolResult(call.call_id, call.name, output.output, media=output.media)
            json.dumps(output, ensure_ascii=False)
            return LocalToolResult(call.call_id, call.name, output)
        except LocalToolError as exc:
            return LocalToolResult(call.call_id, call.name, {
                "error": exc.code, **({"detail": exc.detail} if exc.detail else {}),
            }, True)
        except Exception:  # noqa: BLE001 - isolate arbitrary registered handler failures
            return LocalToolResult(
                call.call_id,
                call.name,
                {"error": "internal_tool_error"},
                True,
            )


def _field(value, name: str, default=None):
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def extract_local_tool_calls(response) -> tuple[LocalToolCall, ...]:
    """Normalize provider function-call output items into local calls."""

    calls = []
    for item in _field(response, "output", ()) or ():
        if _field(item, "type") != "function_call":
            continue
        call_id = str(_field(item, "call_id") or _field(item, "id") or "")
        name = str(_field(item, "name") or "")
        raw_arguments = _field(item, "arguments")
        error_code = ""
        if not call_id or not name:
            continue
        if isinstance(raw_arguments, dict):
            arguments = dict(raw_arguments)
        elif isinstance(raw_arguments, str):
            try:
                parsed = json.loads(raw_arguments)
            except (TypeError, ValueError, RecursionError):
                parsed = None
            if isinstance(parsed, dict):
                arguments = parsed
            else:
                arguments = None
                error_code = "invalid_arguments"
        else:
            arguments = None
            error_code = "invalid_arguments"
        calls.append(LocalToolCall(call_id, name, arguments, error_code))
    return tuple(calls)


def _normalized_function_call(call: LocalToolCall) -> dict:
    return {
        "type": "function_call",
        "call_id": call.call_id,
        "name": call.name,
        "arguments": json.dumps(
            call.arguments or {},
            ensure_ascii=False,
            separators=(",", ":"),
        ),
    }


def _reasoning_replay_items(response) -> list[dict]:
    items = []
    for item in _field(response, "output", ()) or ():
        if _field(item, "type") != "reasoning":
            continue
        if isinstance(item, dict):
            items.append(dict(item))
            continue
        model_dump = getattr(item, "model_dump", None)
        if callable(model_dump):
            dumped = model_dump(exclude_none=True)
            if isinstance(dumped, dict):
                items.append(dumped)
    return items


def continuation_request(
    request: dict,
    response,
    calls: tuple[LocalToolCall, ...],
    results: tuple[LocalToolResult, ...],
    *, provider: str = "",
) -> dict:
    """Append one local-tool round using the provider-neutral Responses shape."""

    previous_input = request.get("input", [])
    if isinstance(previous_input, list):
        next_input = list(previous_input)
    elif isinstance(previous_input, str):
        next_input = [{"role": "user", "content": previous_input}]
    else:
        next_input = [{"role": "user", "content": str(previous_input)}]
    interaction_id = stored_interaction_id(response)
    followup = dict(request)
    native_media = (provider == "gemini" and getattr(response, "_hina_gemini_api", "") == "interactions")
    if native_media and any(result.media for result in results):
        followup["_hina_history_media"] = True
    if provider == "openrouter":
        selected = selected_provider(response)
        previous = request.get("_hina_openrouter_selected_provider")
        if not selected or (previous and selected != previous):
            raise ValueError("OpenRouter continuation provider is unavailable or changed")
        followup["_hina_openrouter_selected_provider"] = selected
    if interaction_id:
        followup["input"] = [
            result.provider_input(include_name=True, native_media=native_media)
            for result in results
        ]
        followup["previous_interaction_id"] = interaction_id
        moved_sources = getattr(response, "_hina_pdf_moved_sources", ())
        if isinstance(moved_sources, tuple) and moved_sources:
            from .pdf_transport import strip_document_instructions

            reduced = strip_document_instructions(request.get("instructions", ""), moved_sources)
            if reduced is not None:
                followup["instructions"] = reduced
    else:
        interaction_steps = tuple(
            getattr(response, "_hina_interaction_steps", ()) or ()
        )
        generate_content_turn = getattr(response, "_hina_generate_content_turn", None)
        if provider == "gemini" and isinstance(generate_content_turn, dict):
            next_input.append(generate_content_turn)
            next_input.extend(result.provider_input(include_name=True, native_media=False)
                              for result in results)
        elif interaction_steps:
            next_input.extend(
                dict(step)
                for step in interaction_steps
                if isinstance(step, dict)
            )
            next_input.extend(
                result.provider_input(include_name=True, native_media=native_media)
                for result in results
            )
        elif provider in {"openai", "openrouter"} and isinstance(response, Response):
            # Replay the original interleaving, encrypted reasoning, and hosted tool outputs.
            next_input.extend(dict(item) if isinstance(item, dict) else item.model_dump(exclude_none=True)
                              for item in response.output)
            next_input.extend(result.provider_input(native_media=native_media) for result in results)
        else:
            next_input.extend(_reasoning_replay_items(response))
            next_input.extend(_normalized_function_call(call) for call in calls)
            next_input.extend(result.provider_input(native_media=native_media) for result in results)
        followup["input"] = next_input
        followup.pop("previous_interaction_id", None)
    if not native_media:
        # OpenAI-compatible continuations accept regular
        # image input. Keep every function output first (including parallel
        # calls), then associate the validated image blocks with their result.
        for result in results:
            if result.media:
                followup["input"].append({
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": WEB_MEDIA_REFERENCE_PREFIX
                         + json.dumps({"tool": result.name, "call_id": result.call_id},
                                      ensure_ascii=False)},
                        *result.media,
                    ],
                })
    followup["tool_choice"] = "auto"
    return followup


_FINAL_TOOL_ROUND_POLICY = load_prompt("local_tool_finalization.md")
_REGENERATE_TOOL_TEXT_POLICY = load_prompt("tool_text_regeneration.md")


def _without_tool_instructions(instructions: str, policies: tuple[str, ...]) -> str:
    # Remove whole, explicitly tracked prompt blocks, including on PDF continuations.
    wrapped = "\n" + instructions + "\n"
    for policy in policies:
        if policy:
            wrapped = wrapped.replace("\n" + policy + "\n", "\n")
    return wrapped[1:-1]


def final_answer_request(
    request: dict, *, tool_instructions: tuple[str, ...] = (), regenerate: bool = False,
    provider: str = "",
) -> dict:
    """Keep the existing conversation and results in a tool-free answer request."""
    final_request = dict(request)
    final_request.pop("tools", None)
    final_request.pop("tool_choice", None)
    # A stored Gemini interaction can still return a function call when schemas
    # are omitted. Explicitly disable function selection on both Gemini APIs.
    if provider == "gemini":
        final_request["tool_choice"] = "none"
    previous_instructions = _without_tool_instructions(
        final_request.get("instructions") or "", tool_instructions,
    ).strip()
    final_policy = _FINAL_TOOL_ROUND_POLICY.strip()
    final_request["instructions"] = "\n\n".join(
        text for text in (
            previous_instructions,
            "" if previous_instructions.endswith(final_policy) else final_policy,
            _REGENERATE_TOOL_TEXT_POLICY.strip() if regenerate else "",
        )
        if text
    )
    return final_request


def fresh_gemini_final_request(
    original: dict, current: dict, response, evidence: tuple[dict, ...], *,
    tool_instructions: tuple[str, ...] = (), regenerate: bool = False,
) -> dict:
    """Start a new interaction with authorized evidence, not native tool history."""
    # Keep the effective model/API and other per-turn options, but restore the
    # original logical context and instructions (including PDF-backed policies).
    fresh = {**current, "input": original["input"], "instructions": original.get("instructions", "")}
    fresh.pop("previous_interaction_id", None)
    if evidence:
        # Recovery drops native tool replay. Do not misrepresent metadata-only
        # evidence as inspected media; keep the raw blocks out of evidence JSON.
        clean_evidence = tuple({k: v for k, v in item.items() if k != "_hina_media"}
                               for item in evidence)
        reference = {
            "type": "input_text",
            "text": f"{REFERENCE_PREFIX} · 도구 실행 결과):\n" + json.dumps(
                {"tool_results": clean_evidence}, ensure_ascii=False, separators=(",", ":"),
            ),
        }
        initial = original["input"]
        messages = list(initial) if isinstance(initial, list) else [
            {"role": "user", "content": initial},
        ]
        # Keep the actual current user utterance last, with the original metadata
        # and media boundaries intact. Evidence is reference data, not an utterance.
        target = next((i for i in range(len(messages) - 1, -1, -1)
                       if isinstance(messages[i], dict) and messages[i].get("role") == "user"),
                      len(messages))
        blocks = [reference]
        for item in evidence:
            if item.get("_hina_media"):
                blocks.append({"type": "input_text", "text": json.dumps(
                    {"historical_reference" if item.get("name") == HISTORY_MEDIA_TOOL_NAME
                     else "tool_reference": item.get("result"), "tool": item.get("name")},
                    ensure_ascii=False,
                )})
                blocks.extend(item["_hina_media"])
        messages.insert(target, {"role": "user", "content": blocks})
        fresh["input"] = messages
    return final_answer_request(
        fresh, tool_instructions=tool_instructions, regenerate=regenerate, provider="gemini",
    )


CURRENT_LOCAL_TOOLS: ContextVar[LocalToolRegistry | None] = ContextVar(
    "current_local_tools",
    default=None,
)


class LocalToolExecutor:
    """Run model-requested local tools with a strict round bound."""

    def __init__(self, registry: LocalToolRegistry, *, max_rounds: int = DEFAULT_LOCAL_TOOL_MAX_ROUNDS):
        if not 1 <= max_rounds <= LOCAL_TOOL_ROUND_LIMIT:
            raise ValueError("max_rounds is outside the supported range")
        self.registry = registry
        self.max_rounds = int(max_rounds)

    async def run(
        self, send, request: dict, *, provider: str = "",
        tool_instructions: tuple[str, ...] = (),
        tool_policy_groups: tuple[tuple[frozenset[str], tuple[str, ...]], ...] = (),
        send_recovery=None,
        media_support_lookup=None,
    ) -> ToolLoopResult:
        """Call send(request) until the model stops requesting local functions."""

        current_request = dict(request)
        responses = []
        evidence = []
        local_calls = 0
        for round_index in range(self.max_rounds + 1):
            tools = current_request.get("tools") or []
            unavailable = self.registry.unadvertised_names()
            available = [
                tool for tool in tools
                if tool.get("type") != "function" or tool.get("name") not in unavailable
            ]
            finalizing = round_index == self.max_rounds or bool(tools and not available)
            if finalizing:
                current_request = final_answer_request(
                    current_request, tool_instructions=tool_instructions, provider=provider,
                )
            elif len(available) < len(tools):
                current_request["tools"] = available
                removed_names = {
                    tool["name"] for tool in tools
                    if tool.get("type") == "function" and tool.get("name") in unavailable
                }
                available_names = {
                    tool.get("name") for tool in available if tool.get("type") == "function"
                }
                policies = tuple(
                    policy for names, group in tool_policy_groups
                    if names & removed_names and not names & available_names
                    for policy in group
                )
                current_request["instructions"] = _without_tool_instructions(
                    current_request.get("instructions") or "", policies,
                )

            response = await send(current_request)
            responses.append(response)
            calls = extract_local_tool_calls(response)
            if provider == "gemini":
                evidence.extend(getattr(response, "_hina_tool_evidence", ()) or ())
            if not calls:
                return ToolLoopResult(
                    response, tuple(responses), local_calls, current_request, tuple(evidence),
                )
            if finalizing:
                if provider != "gemini":
                    raise ToolRoundLimitError("tool call returned during tool-free finalization")
                # Never execute the forbidden call. A single fresh, tool-disabled
                # request avoids stale continuation state without losing evidence.
                recovery = fresh_gemini_final_request(
                    request, current_request, response, tuple(evidence),
                    tool_instructions=tool_instructions,
                )
                response = await (send_recovery or send)(recovery)
                responses.append(response)
                if extract_local_tool_calls(response):
                    raise ToolRoundLimitError("tool call returned during tool-free recovery")
                return ToolLoopResult(
                    response, tuple(responses), local_calls, recovery, tuple(evidence), recovered=True,
                )

            allow_media = (
                supports_history_media(provider, current_request.get("model", ""))
                and getattr(response, "_hina_gemini_api", "") == "interactions"
            )
            web_media = ToolMediaSupport()
            if any(call.name == "read_url" for call in calls):
                model = current_request.get("model", "")
                if provider == "gemini":
                    web_media = ToolMediaSupport(
                        images=supports_history_media(provider, model), video=allow_media,
                    )
                elif provider == "openai":
                    web_media = ToolMediaSupport(images=supports_reference_image(model))
                elif provider == "openrouter" and callable(media_support_lookup):
                    try:
                        async with asyncio.timeout(3.5):
                            support = await media_support_lookup(model)
                        web_media = ToolMediaSupport(
                            images=isinstance(support, dict) and support.get("image") is True,
                        )
                    except (TimeoutError, OSError, ValueError):
                        web_media = ToolMediaSupport()
            strict_tools = getattr(response, "_hina_strict_tools", frozenset())
            results = tuple([
                await self.registry.execute(
                    call, allow_media=allow_media, web_media=web_media,
                    strict=isinstance(strict_tools, frozenset) and call.name in strict_tools,
                )
                for call in calls
            ])
            if provider == "gemini":
                evidence.extend({
                    "name": call.name, "arguments": call.arguments,
                    "ok": not result.is_error, "result": result.output,
                    **({"_hina_media": result.media} if result.media else {}),
                } for call, result in zip(calls, results, strict=True))
            local_calls += len(calls)
            current_request = continuation_request(current_request, response, calls, results, provider=provider)

        raise ToolRoundLimitError("local tool round limit exceeded")


__all__ = [
    "CURRENT_LOCAL_TOOLS",
    "LocalToolCall",
    "LocalToolError",
    "LocalToolExecutor",
    "LocalToolRegistry",
    "LocalToolResult",
    "LocalToolSpec",
    "ToolLoopResult",
    "ToolRoundLimitError",
    "continuation_request",
    "extract_local_tool_calls",
    "final_answer_request",
    "fresh_gemini_final_request",
]
