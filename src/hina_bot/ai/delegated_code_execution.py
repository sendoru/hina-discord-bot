"""Delegate computation to Gemini's managed sandbox, never to the bot host."""

from __future__ import annotations

import json
from threading import BoundedSemaphore

from hina_bot.core.config import CODE_EXECUTION_CALL_LIMIT, DEFAULT_CODE_EXECUTION_MAX_CALLS

from .local_tools import LocalToolError, LocalToolRegistry, LocalToolSpec
from .prompts import load_prompt
from .vision import VISION_REQUEST_ACTIVE

MAX_INPUT_BYTES = 16_384
MAX_RESULT_BYTES = 16_384
MAX_OUTPUT_TOKENS = 4096
MAX_SECONDS = 20.0
_SLOTS = BoundedSemaphore(4)

DELEGATED_CODE_POLICY = load_prompt("delegated_code_execution.md")
COMPUTATION_POLICY = load_prompt("computation_worker.md")
COMPUTATION_SPEC = LocalToolSpec(
    name="request_computation",
    description=(
        "Execute Python in a managed remote sandbox for a calculation or code test. "
        "Send only the task and minimal necessary permitted text data, not conversation "
        "history, private memories, credentials, or raw media. Use only when execution helps."
    ),
    parameters={
        "type": "object",
        "properties": {
            "task": {"type": "string", "minLength": 1, "description": "Specific computational task"},
            "input_data": {"type": "string", "description": "Minimal necessary text data"},
        },
        "required": ["task", "input_data"],
        "additionalProperties": False,
    },
)


def code_execution_backend(
    provider: str, *, has_audio=False, has_pdf=False, pdf_requested=False,
    mode: str = "auto", piston_configured: bool = False,
) -> str:
    """Select the compatible backend for the current input."""
    if mode == "off":
        return "none"
    if mode == "piston":
        return "piston" if piston_configured else "none"
    if provider != "gemini":
        if provider == "openai":
            return "native"
        return "piston" if mode == "auto" and piston_configured else "none"
    if pdf_requested:
        return "delegated"
    if has_audio or has_pdf:
        return "delegated"
    return "native"


def delegated_model_settings(settings) -> tuple[str, str]:
    """Use the configured fast tier and at most low thinking for computation."""
    if settings.model_routing_mode == "adaptive":
        model = settings.fast_model
        level = settings.gemini_fast_thinking_level
    else:
        # Fixed mode should not unexpectedly select an inactive model.
        model = settings.model
        level = settings.gemini_thinking_level
    return model, "minimal" if level == "minimal" else "low"


def _field(value, name, default=None):
    return value.get(name, default) if isinstance(value, dict) else getattr(
        value, name, default
    )


def _verified_result(response):
    if _field(response, "status") != "completed":
        raise LocalToolError("computation_incomplete")
    latest_call_id = None
    last = None
    for item in _field(response, "output", ()) or ():
        kind = _field(item, "type")
        if kind == "code_execution_call":
            latest_call_id = _field(item, "id")
            last = None
        elif kind == "code_execution_result":
            last = item
    if (
        last is None
        or not _field(last, "call_id")
        or _field(last, "call_id") != latest_call_id
        or _field(last, "is_error", True)
    ):
        raise LocalToolError("computation_not_verified")
    result = {
        "executed": True,
        "execution_output": _field(last, "result", ""),
        "answer": str(_field(response, "output_text", "") or ""),
    }
    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > MAX_RESULT_BYTES:
        raise LocalToolError("computation_result_too_large")
    return result


def attach_delegated_code_execution(
    original: LocalToolRegistry | None, *, client, usage, model: str, timeout: float,
    thinking_level: str, max_calls: int = DEFAULT_CODE_EXECUTION_MAX_CALLS,
) -> LocalToolRegistry:
    """Request-local handler; no media augmentation, recursion, or automatic retry."""
    if type(max_calls) is not int or not 1 <= max_calls <= CODE_EXECUTION_CALL_LIMIT:
        raise ValueError("max_calls is outside the supported range")
    provider = getattr(client, "provider_name", None)
    if isinstance(provider, str) and provider != "gemini":
        raise ValueError("Delegated computation requires the Gemini worker client")
    registry = original.copy() if original is not None else LocalToolRegistry()
    attempts = 0
    outcomes: dict[str, dict | str] = {}

    async def handler(arguments: dict) -> dict:
        nonlocal attempts
        if set(arguments) != {"task", "input_data"}:
            raise LocalToolError("invalid_computation_arguments")
        task, data = arguments["task"], arguments["input_data"]
        if not isinstance(task, str) or not task.strip() or not isinstance(data, str):
            raise LocalToolError("invalid_computation_arguments")
        payload = json.dumps(arguments, ensure_ascii=False, sort_keys=True)
        try:
            size = len(payload.encode("utf-8"))
        except UnicodeError:
            raise LocalToolError("invalid_computation_arguments") from None
        if size > MAX_INPUT_BYTES:
            raise LocalToolError("computation_input_too_large")
        if payload in outcomes:
            cached = outcomes[payload]
            if isinstance(cached, str):
                raise LocalToolError(cached)
            return cached
        if attempts >= max_calls:
            raise LocalToolError("computation_limit_exceeded")
        if not _SLOTS.acquire(blocking=False):
            raise LocalToolError("computation_busy")
        attempts += 1
        # Production's VisionClient otherwise appends the original media to the
        # worker request via context variables, recreating the incompatibility.
        token = VISION_REQUEST_ACTIVE.set(False)
        try:
            response = await usage.request(
                client,
                "code_execution.delegated",
                model=model,
                instructions=COMPUTATION_POLICY,
                input=payload,
                tools=[{"type": "code_execution"}],
                thinking_level=thinking_level,
                max_output_tokens=MAX_OUTPUT_TOKENS,
                store=False,
                retry_empty=False,
                deadline_seconds=min(MAX_SECONDS, timeout),
                route_metadata={
                    "requested_thinking_level": thinking_level,
                    "requested_max_output_tokens": MAX_OUTPUT_TOKENS,
                },
            )
            result = _verified_result(response)
            outcomes[payload] = result
            return result
        except LocalToolError as exc:
            outcomes[payload] = exc.code
            raise
        except Exception as exc:
            outcomes[payload] = "computation_failed"
            raise LocalToolError("computation_failed") from exc
        finally:
            VISION_REQUEST_ACTIVE.reset(token)
            _SLOTS.release()

    registry.register(
        COMPUTATION_SPEC, handler, hide_when=lambda: attempts >= max_calls,
        on_invalid_arguments=lambda _arguments, detail: LocalToolError(
            "invalid_computation_arguments", detail=detail,
        ),
    )
    return registry
