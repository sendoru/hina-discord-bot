"""Bounded Piston HTTP client. No code is ever executed on the bot host."""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections.abc import Callable
from threading import BoundedSemaphore
from time import monotonic, perf_counter

import httpx

from hina_bot.core.config import (
    CODE_EXECUTION_CALL_LIMIT,
    DEFAULT_CODE_EXECUTION_MAX_CALLS,
    parse_piston_api_url,
)

from .local_tools import LocalToolError, LocalToolRegistry, LocalToolSpec
from .prompts import load_prompt

PISTON_CODE_POLICY = load_prompt("piston_code_execution.md")

MAX_INPUT_BYTES = 32 * 1024
MAX_HTTP_BYTES = 128 * 1024
MAX_STREAM_BYTES = 4096
MAX_SECONDS = 20.0
RUNTIME_TTL_SECONDS = 300
_SLOTS = BoundedSemaphore(2)

# A single deployment-owned endpoint per process; bounded and lazy (no HTTP on ordinary chat).
_runtime_cache: tuple[str, float, dict[str, tuple[str, frozenset[str]]]] | None = None
_LANGUAGE = re.compile(r"[a-zA-Z0-9_+.#-]{1,64}")
_FILENAME = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,63}")
_DEFAULT_NAMES = {
    "python": "main.py", "python2": "main.py", "c": "main.c", "c++": "main.cpp",
    "javascript": "main.js", "typescript": "main.ts", "ruby": "main.rb",
    "rust": "main.rs", "go": "main.go", "java": "Main.java",
    "csharp": "Main.cs", "csharp.net": "Main.cs", "c#": "Main.cs", "bash": "main.sh",
}

PISTON_SPEC = LocalToolSpec(
    name="execute_code",
    description=(
        "Actually compile/run one source file in an isolated Piston sandbox. "
        "Use the requested installed language, source code, optional stdin and filename. "
        "Returns observed compile/run output and exit status. No network or host access."
    ),
    parameters={
        "type": "object",
        "properties": {
            "language": {"type": "string", "pattern": f"^{_LANGUAGE.pattern}$",
                         "description": "Language name or alias, e.g. python, c++, ruby"},
            "code": {"type": "string", "minLength": 1, "description": "Complete source code"},
            "stdin": {"type": "string", "description": "Standard input, defaults to empty"},
            "filename": {"type": "string", "pattern": f"^{_FILENAME.pattern}$",
                         "description": "Optional single source filename (no path)"},
        },
        "required": ["language", "code"],
        "additionalProperties": False,
    },
)


def _arguments(arguments: dict) -> tuple[str, str, str, str | None]:
    if arguments.keys() - {"language", "code", "stdin", "filename"}:
        raise LocalToolError("invalid_code_arguments")
    language = arguments.get("language")
    code = arguments.get("code")
    stdin = arguments.get("stdin", "")
    filename = arguments.get("filename")
    if (
        not isinstance(language, str) or not _LANGUAGE.fullmatch(language)
        or not isinstance(code, str) or not code.strip()
        or not isinstance(stdin, str)
        or ("filename" in arguments and (
            not isinstance(filename, str) or not _FILENAME.fullmatch(filename)
        ))
    ):
        raise LocalToolError("invalid_code_arguments")
    try:
        size = len(code.encode("utf-8")) + len(stdin.encode("utf-8"))
    except UnicodeError:
        raise LocalToolError("invalid_code_arguments") from None
    if size > MAX_INPUT_BYTES:
        raise LocalToolError("code_input_too_large")
    return language.lower(), code, stdin, filename


async def _request(client: httpx.AsyncClient, method: str, url: str, **kwargs):
    """Read a capped response, including the runtime index; never follow redirects."""
    async with client.stream(method, url, **kwargs) as response:
        if response.status_code != 200:
            raise LocalToolError("piston_request_rejected" if 400 <= response.status_code < 500
                                 else "piston_unavailable")
        # Avoid unbounded transparent decompression from an untrusted response.
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise LocalToolError("piston_invalid_response")
        body = bytearray()
        async for chunk in response.aiter_raw():
            if len(body) + len(chunk) > MAX_HTTP_BYTES:
                raise LocalToolError("piston_response_too_large")
            body.extend(chunk)
        try:
            return json.loads(body)
        except (ValueError, RecursionError):
            raise LocalToolError("piston_invalid_response") from None


async def _runtimes(
    client: httpx.AsyncClient, api_url: str,
) -> dict[str, tuple[str, frozenset[str]]]:
    global _runtime_cache
    if _runtime_cache and _runtime_cache[0] == api_url and _runtime_cache[1] > monotonic():
        return _runtime_cache[2]
    data = await _request(client, "GET", api_url + "/runtimes")
    if not isinstance(data, list):
        raise LocalToolError("piston_invalid_response")
    canonical: dict[str, str] = {}
    aliases: dict[str, str] = {}
    matches: dict[str, set[str]] = {}
    for runtime in data:
        if not isinstance(runtime, dict):
            raise LocalToolError("piston_invalid_response")
        language = runtime.get("language")
        version = runtime.get("version")
        names = runtime.get("aliases", [])
        if (
            not isinstance(language, str) or not _LANGUAGE.fullmatch(language)
            or not isinstance(version, str) or not version
            or not isinstance(names, list)
        ):
            raise LocalToolError("piston_invalid_response")
        canonical[language.lower()] = language
        matches.setdefault(language, set()).add(language)
        for name in names:
            if isinstance(name, str) and _LANGUAGE.fullmatch(name):
                aliases.setdefault(name.lower(), name)
                matches.setdefault(name, set()).add(language)
    # Piston itself resolves a name/alias against all matching installed runtimes.
    # Several valid runtimes (e.g. csharp and csharp.net) share aliases. Do not
    # reject a valid result merely because the server chose another matching runtime.
    mapping = {
        key: (wire_name, frozenset(matches[wire_name]))
        for key, wire_name in {**aliases, **canonical}.items()
    }
    _runtime_cache = (api_url, monotonic() + RUNTIME_TTL_SECONDS, mapping)
    return mapping


def _clip(value: str, limit: int = MAX_STREAM_BYTES) -> tuple[str, bool]:
    # Lone surrogates from malformed upstream JSON must not break serialization.
    raw = value.encode("utf-8", errors="replace")
    clipped = raw[:limit].decode("utf-8", errors="ignore")
    truncated = len(raw) > limit
    # Control characters can expand sixfold in the JSON function result.
    if len(json.dumps(clipped, ensure_ascii=False).encode("utf-8")) > limit + 2:
        low, high = 0, len(clipped)
        while low < high:
            mid = (low + high + 1) // 2
            if len(json.dumps(clipped[:mid], ensure_ascii=False).encode("utf-8")) <= limit + 2:
                low = mid
            else:
                high = mid - 1
        clipped, truncated = clipped[:low], True
    return clipped, truncated


def _stage(value: object) -> dict:
    if not isinstance(value, dict):
        raise LocalToolError("piston_invalid_response")
    code = value.get("code")
    signal = value.get("signal")
    status = value.get("status")
    if (
        "code" not in value
        or (code is not None and (type(code) is not int or not -255 <= code <= 255))
        or (signal is not None and not isinstance(signal, str))
        or (status is not None and not isinstance(status, str))
        or (code is None and signal is None and not status)
    ):
        raise LocalToolError("piston_invalid_response")
    result = {"exit_code": code, "signal": _clip(signal, 64)[0] if signal else None}
    if status:
        result["status"] = _clip(status, 64)[0]
    truncated = status in {"OL", "EL"}
    for key in ("stdout", "stderr", "message"):
        raw = value.get(key, "" if key == "message" else None)
        if not isinstance(raw, str):
            if key == "message" and raw is None:
                continue
            raise LocalToolError("piston_invalid_response")
        result[key], clipped = _clip(raw, 512 if key == "message" else MAX_STREAM_BYTES)
        truncated |= clipped
    for key in ("cpu_time", "wall_time", "memory"):
        metric = value.get(key)
        if type(metric) in (int, float) and 0 <= metric <= 10**12 and math.isfinite(metric):
            result[key] = metric
    result["truncated"] = truncated
    return result


def _successful(stage: dict) -> bool:
    return stage["exit_code"] == 0 and not stage["signal"] and not stage.get("status")


def _result(data: object, languages: frozenset[str]) -> dict:
    if not isinstance(data, dict):
        raise LocalToolError("piston_invalid_response")
    language = data.get("language")
    if not isinstance(language, str) or language not in languages:
        raise LocalToolError("piston_invalid_response")
    version = data.get("version")
    if not isinstance(version, str) or not version or len(version) > 64:
        raise LocalToolError("piston_invalid_response")
    compile_result = _stage(data["compile"]) if "compile" in data else None
    if compile_result is not None and not _successful(compile_result):
        outcome = "compile_failed"
        run_result = None
    else:
        run_result = _stage(data.get("run"))
        outcome = "success" if _successful(run_result) else "run_failed"
    return {
        "language": language, "version": _clip(version, 64)[0],
        "executed": run_result is not None, "success": outcome == "success",
        "outcome": outcome, "compile": compile_result, "run": run_result,
    }


async def _execute(api_url: str, timeout: float, arguments: tuple) -> dict:
    requested_language, code, stdin, filename = arguments
    try:
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(
                trust_env=False, follow_redirects=False, timeout=timeout,
                headers={"Accept-Encoding": "identity"},
            ) as client:
                runtimes = await _runtimes(client, api_url)
                selection = runtimes.get(requested_language)
                if selection is None:
                    installed = ", ".join(sorted({
                        lang for _, languages in runtimes.values() for lang in languages
                    }))
                    raise LocalToolError("piston_language_unavailable", detail=installed[:512])
                wire_language, languages = selection
                default_names = {_DEFAULT_NAMES.get(lang.lower()) for lang in languages}
                name = filename or (default_names.pop() if len(default_names) == 1 else None)
                source = {"content": code}
                if name:
                    source["name"] = name
                payload = {
                    "language": wire_language, "version": "*",
                    "files": [source], "stdin": stdin,
                    "compile_timeout": 10_000, "run_timeout": 3_000,
                    "compile_memory_limit": 512 * 1024 * 1024,
                    "run_memory_limit": 256 * 1024 * 1024,
                }
                data = await _request(client, "POST", api_url + "/execute", json=payload)
                return _result(data, languages)
    except (TimeoutError, httpx.TimeoutException):
        raise LocalToolError("piston_timeout") from None
    except (httpx.HTTPError, OSError):
        raise LocalToolError("piston_unavailable") from None


def attach_piston_code_execution(
    original: LocalToolRegistry | None, *, api_url: str, timeout: float,
    event: Callable[..., None], max_calls: int = DEFAULT_CODE_EXECUTION_MAX_CALLS,
) -> LocalToolRegistry:
    """Request-local budgets, process-wide concurrency, no automatic retries."""
    if type(max_calls) is not int or not 1 <= max_calls <= CODE_EXECUTION_CALL_LIMIT:
        raise ValueError("max_calls is outside the supported range")
    api_url = parse_piston_api_url(api_url)
    if not api_url:
        raise ValueError("Piston API URL is required")
    registry = original.copy() if original is not None else LocalToolRegistry()
    attempts = 0
    outcomes: dict[tuple, dict | tuple[str, str | None]] = {}

    async def handler(arguments: dict) -> dict:
        nonlocal attempts
        args = _arguments(arguments)
        if args in outcomes:
            cached = outcomes[args]
            if isinstance(cached, tuple):
                raise LocalToolError(cached[0], detail=cached[1])
            return cached
        if attempts >= max_calls:
            raise LocalToolError("code_execution_limit_exceeded")
        if not _SLOTS.acquire(blocking=False):
            raise LocalToolError("piston_busy")
        attempts += 1
        started = perf_counter()
        outcome = "cancelled"
        status = "failed"
        exit_code = None
        stage_status = None
        try:
            result = await _execute(api_url, min(timeout, MAX_SECONDS), args)
            outcomes[args] = result
            status = "completed"
            outcome = result["outcome"]
            stage = result["run"] or result["compile"]
            exit_code = stage["exit_code"]
            observed_status = stage.get("status")
            if observed_status:
                stage_status = observed_status if observed_status in {
                    "RE", "SG", "TO", "OL", "EL", "XX"
                } else "unknown"
            return result
        except LocalToolError as exc:
            outcomes[args] = (exc.code, exc.detail)
            outcome = exc.code
            raise
        finally:
            _SLOTS.release()
            event(
                "code_execution.piston", status=status, piston_outcome=outcome,
                piston_exit_code=exit_code, piston_stage_status=stage_status,
                piston_elapsed_ms=round((perf_counter() - started) * 1000),
            )

    registry.register(
        PISTON_SPEC, handler, hide_when=lambda: attempts >= max_calls,
        on_invalid_arguments=lambda _arguments, detail: LocalToolError(
            "invalid_code_arguments", detail=detail,
        ),
    )
    return registry
