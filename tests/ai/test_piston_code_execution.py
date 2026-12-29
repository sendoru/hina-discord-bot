import asyncio
import json
from unittest.mock import Mock

import httpx
import pytest

from hina_bot.ai import piston_code_execution as piston
from hina_bot.ai.local_tools import LocalToolCall, LocalToolRegistry, LocalToolSpec

API = "http://piston.test:2000/api/v2"
RUNTIMES = [
    {"language": "python", "version": "3.12.0", "aliases": ["py", "python3", "python3.12"]},
    {"language": "c++", "version": "10.2.0", "aliases": ["cpp"]},
    {"language": "ruby", "version": "3.0.1", "aliases": ["rb"]},
]


def stage(*, code=0, stdout="", stderr="", status=None, signal=None):
    return {"code": code, "stdout": stdout, "stderr": stderr, "status": status,
            "signal": signal, "message": None, "wall_time": 12}


def result(language="python", **kwargs):
    return {"language": language, "version": "3.12.0", "run": stage(stdout="42\n"), **kwargs}


def mock_response(data, status=200, **kwargs):
    # Streaming rather than preloaded response exercises the production byte limit.
    return httpx.Response(
        status, stream=httpx.ByteStream(json.dumps(data).encode()), **kwargs,
    )


@pytest.fixture
def transport(monkeypatch):
    monkeypatch.setattr(piston, "_runtime_cache", None)
    real_client = httpx.AsyncClient
    seen = []
    responder = Mock(side_effect=lambda req: (
        mock_response(RUNTIMES) if req.method == "GET" else mock_response(result())
    ))

    async def send(request):
        seen.append(request)
        response = responder(request)
        if asyncio.iscoroutine(response):
            response = await response
        return response

    def client(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        return real_client(transport=httpx.MockTransport(send), **kwargs)

    monkeypatch.setattr(piston.httpx, "AsyncClient", client)
    return seen, responder


def registry(*, original=None, timeout=20, event=None, max_calls=2):
    return piston.attach_piston_code_execution(
        original, api_url=API, timeout=timeout, event=event or Mock(), max_calls=max_calls,
    )


async def call(reg, **kwargs):
    arguments = {"language": "py", "code": "print(42)", **kwargs}
    return await reg.execute(LocalToolCall("id", "execute_code", arguments))


@pytest.mark.asyncio
async def test_lazy_runtime_discovery_fixed_payload_cache_and_trace(transport):
    seen, _ = transport
    event = Mock()
    original = LocalToolRegistry()
    original.register(LocalToolSpec("other", "other", {"type": "object"}), lambda _: {})
    reg = registry(original=original, event=event)
    assert [tool["name"] for tool in original.schemas()] == ["other"]
    assert [tool["name"] for tool in reg.schemas()] == ["other", "execute_code"]
    assert not seen
    first = await call(reg, stdin="data")
    assert first.output["executed"] and first.output["success"]
    assert first.output["run"]["stdout"] == "42\n"
    assert first.output["run"]["exit_code"] == 0
    assert first.output["run"]["wall_time"] == 12
    assert [(r.method, str(r.url)) for r in seen] == [
        ("GET", API + "/runtimes"), ("POST", API + "/execute"),
    ]
    assert json.loads(seen[-1].content) == {
        "language": "py", "version": "*",
        "files": [{"name": "main.py", "content": "print(42)"}], "stdin": "data",
        "compile_timeout": 10000, "run_timeout": 3000,
        "compile_memory_limit": 536870912, "run_memory_limit": 268435456,
    }
    assert (await call(reg, stdin="data")).output == first.output
    assert len(seen) == 2
    assert not (await call(reg, code="print(43)")).is_error
    assert [tool["name"] for tool in reg.schemas()] == ["other"]
    assert (await call(reg, stdin="data")).output == first.output
    assert (await call(reg, code="print(44)")).output == {"error": "code_execution_limit_exceeded"}
    assert len(seen) == 3
    assert event.call_count == 2
    assert event.call_args.args == ("code_execution.piston",)
    assert event.call_args.kwargs["piston_outcome"] == "success"
    assert event.call_args.kwargs["piston_exit_code"] == 0
    assert set(event.call_args.kwargs) == {
        "status", "piston_outcome", "piston_exit_code", "piston_stage_status", "piston_elapsed_ms"
    }
    # New answer reuses runtime list but not the execution result.
    assert not (await call(registry())).is_error
    assert len(seen) == 4


@pytest.mark.parametrize("kwargs", [
    {"language": "https://evil.test"}, {"filename": "../test.py"}, {"filename": "-flag"},
    {"filename": None}, {"run_timeout": 999999}, {"url": "http://evil.test"},
    {"code": ""}, {"code": 42}, {"stdin": []}, {"code": "\ud800"},
    {"code": "가" * (piston.MAX_INPUT_BYTES // 3 + 1)},
])
@pytest.mark.asyncio
async def test_invalid_arguments_do_not_send_requests(transport, kwargs):
    seen, _ = transport
    response = await call(registry(), **kwargs)
    assert response.is_error
    assert response.output["error"] in {"invalid_code_arguments", "code_input_too_large"}
    assert not seen


@pytest.mark.asyncio
async def test_unsupported_language_returns_installed_names_without_execute(transport):
    seen, _ = transport
    response = await call(registry(), language="fortran")
    assert response.is_error
    assert response.output == {"error": "piston_language_unavailable", "detail": "c++, python, ruby"}
    assert len(seen) == 1


@pytest.mark.parametrize("compile_only", [True, False])
@pytest.mark.asyncio
async def test_compile_and_runtime_failures_are_observations_not_success(transport, compile_only):
    _, responder = transport
    failure = stage(code=1, stderr="error", status="RE")
    # Piston repeats the compile stage as run on compile failure for compatibility.
    data = (result("c++", compile=failure, run=failure) if compile_only
            else result("c++", compile=stage(), run=failure))
    responder.side_effect = lambda req: (mock_response(RUNTIMES) if req.method == "GET"
                                         else mock_response(data))
    response = await call(registry(), language="cpp", code="bad code")
    assert not response.is_error  # successful observation of an unsuccessful program
    assert response.output["success"] is False
    assert response.output["executed"] is not compile_only
    assert response.output["outcome"] == ("compile_failed" if compile_only else "run_failed")
    if compile_only:
        assert response.output["run"] is None
    else:
        assert response.output["run"]["exit_code"] == 1


@pytest.mark.asyncio
async def test_output_limit_timeout_and_malformed_response(transport):
    _, responder = transport
    responder.side_effect = [
        mock_response(RUNTIMES),
        mock_response(result(run=stage(code=None, status="TO", signal="SIGKILL",
                                       stdout="한" * 5000))),
        mock_response(result(run=stage(code=0, stdout="\x00" * 6000, status="OL"))),
        mock_response({"language": "python", "version": "3.12.0"}),
    ]
    reg = registry()
    first = await call(reg)
    assert first.output["run"]["status"] == "TO"
    assert first.output["run"]["truncated"]
    assert len(first.output["run"]["stdout"].encode()) <= piston.MAX_STREAM_BYTES
    second = await call(reg, code="other")
    assert second.output["run"]["truncated"]
    assert not second.output["success"]
    assert len(json.dumps(second.output["run"]["stdout"]).encode()) <= piston.MAX_STREAM_BYTES + 2
    malformed = await call(registry())
    assert malformed.output == {"error": "piston_invalid_response"}


@pytest.mark.parametrize("status,expected", [
    (302, "piston_unavailable"), (400, "piston_request_rejected"), (500, "piston_unavailable"),
])
@pytest.mark.asyncio
async def test_http_errors_are_bounded_and_not_retried(transport, status, expected):
    seen, responder = transport
    responder.side_effect = [
        mock_response(RUNTIMES),
        mock_response({"message": "private VM detail"}, status, headers={"Location": "http://evil.test"}),
    ]
    reg = registry(max_calls=1)
    for _ in range(2):
        assert (await call(reg)).output == {"error": expected}
    assert len(seen) == 2
    assert not reg.schemas()
    assert (await call(reg, code="other")).output == {"error": "code_execution_limit_exceeded"}


@pytest.mark.asyncio
async def test_timeout_and_slots_are_released(transport):
    seen, responder = transport

    async def slow(_):
        await asyncio.sleep(1)
        return mock_response(RUNTIMES)

    responder.side_effect = slow
    first, second = [asyncio.create_task(call(registry(timeout=0.05))) for _ in range(2)]
    while len(seen) < 2:
        await asyncio.sleep(0)
    busy = await call(registry())
    assert busy.output == {"error": "piston_busy"}
    assert all(item.output == {"error": "piston_timeout"} for item in await asyncio.gather(first, second))
    responder.side_effect = lambda req: (mock_response(RUNTIMES) if req.method == "GET"
                                         else mock_response(result()))
    assert not (await call(registry())).is_error


@pytest.mark.asyncio
async def test_large_response_is_rejected(transport):
    _, responder = transport
    responder.side_effect = [
        mock_response(RUNTIMES),
        mock_response({"output": "x" * piston.MAX_HTTP_BYTES}),
    ]
    assert (await call(registry())).output == {"error": "piston_response_too_large"}


@pytest.mark.asyncio
async def test_version_specific_runtime_alias_is_not_widened(transport):
    seen, _ = transport
    assert not (await call(registry(), language="python3.12")).is_error
    assert json.loads(seen[-1].content)["language"] == "python3.12"

@pytest.mark.asyncio
async def test_connection_error_and_failed_result_are_not_confused_with_success(transport):
    _, responder = transport
    responder.side_effect = httpx.ConnectError("private connection error")
    reg = registry()
    assert (await call(reg)).output == {"error": "piston_unavailable"}
    assert (await call(reg)).output == {"error": "piston_unavailable"}
    assert responder.call_count == 1


@pytest.mark.asyncio
async def test_malformed_stage_cannot_be_reported_as_success(transport):
    _, responder = transport
    responder.side_effect = [mock_response(RUNTIMES), mock_response(result(run={"code": 0}))]
    assert (await call(registry())).output == {"error": "piston_invalid_response"}


@pytest.mark.asyncio
@pytest.mark.parametrize("maximum", [1, 3, 16])
async def test_configured_budget_and_cache(transport, maximum):
    seen, _ = transport
    reg = registry(max_calls=maximum)
    for index in range(maximum):
        assert reg.schemas()
        assert not (await call(reg, code=f"print({index})")).is_error
    assert not reg.schemas()
    assert not (await call(reg, code="print(0)")).is_error
    assert (await call(reg, code="new")).output == {"error": "code_execution_limit_exceeded"}
    assert len(seen) == maximum + 1  # one discovery, N execution requests


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", ["cs", "csharp"])
async def test_shared_runtime_alias_accepts_actual_server_choice(transport, requested):
    seen, responder = transport
    runtimes = [
        {"language": "csharp", "version": "6.12.0", "aliases": ["cs"]},
        {"language": "csharp.net", "version": "8.0.0", "aliases": ["cs", "csharp"]},
    ]
    responder.side_effect = [
        mock_response(runtimes),
        mock_response(result("csharp.net", version="8.0.0")),
        mock_response(result("python")),
    ]
    reg = registry()
    observed = await call(reg, language=requested)
    assert not observed.is_error
    assert observed.output["language"] == "csharp.net"
    payload = json.loads(seen[-1].content)
    assert payload["language"] == requested
    assert payload["files"][0]["name"] == "Main.cs"
    assert (await call(reg, language=requested, code="other")).output == {
        "error": "piston_invalid_response",
    }


@pytest.mark.asyncio
async def test_out_of_range_exit_code_is_not_accepted(transport):
    _, responder = transport
    responder.side_effect = [mock_response(RUNTIMES), mock_response(result(run=stage(code=999)))]
    assert (await call(registry())).output == {"error": "piston_invalid_response"}


@pytest.mark.parametrize("maximum", [0, 17, 1.5, True])
def test_invalid_execution_budget_rejected(maximum):
    with pytest.raises(ValueError, match="max_calls"):
        registry(max_calls=maximum)


@pytest.mark.parametrize("arguments", [
    None, {}, {"language": "py"}, {"language": False, "code": "print(42)"},
    {"language": "py", "code": "print(42)", "filename": None},
    {"language": "py", "code": ""},
    {"language": "bad language", "code": "print(42)"},
    {"language": "py", "code": "print(42)", "filename": "../escape.py"},
    {"language": "py", "code": "print(42)", "private_field": "secret"},
])
async def test_schema_rejection_keeps_code_error_and_real_execution_budget(transport, arguments):
    seen, _ = transport
    event = Mock()
    reg = registry(event=event, max_calls=1)
    invalid = await reg.execute(LocalToolCall("invalid", "execute_code", arguments))
    assert invalid.is_error
    assert invalid.output["error"] == "invalid_code_arguments"
    assert invalid.output["detail"]
    assert "secret" not in invalid.output["detail"] and "private_field" not in invalid.output["detail"]
    assert not seen
    event.assert_not_called()
    assert reg.schemas()
    actual = await call(reg)
    assert not actual.is_error
    assert not reg.schemas()
    assert (await call(reg)).output == actual.output
    assert len(seen) == 2
    event.assert_called_once()
