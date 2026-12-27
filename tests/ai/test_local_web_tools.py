from types import SimpleNamespace

import pytest

from hina_bot.ai import local_web_tools as web
from hina_bot.ai import web_fetch
from hina_bot.ai.local_tools import LocalToolCall, LocalToolError, LocalToolRegistry


@pytest.mark.parametrize("value", [
    "file:///etc/passwd", "http://localhost/", "http://127.0.0.1/",
    "http://169.254.169.254/", "http://2130706433/", "http://[::1]/",
    "https://example.org:8443/", "https://user:pass@example.org/",
    "https://example.org\\@localhost/", "https://%65xample.org/",
])
def test_reject_unsafe_url(value):
    with pytest.raises(LocalToolError):
        web_fetch.public_url(value)


def test_public_url_and_text():
    assert web_fetch.public_url("https://example.org/a?q=1#section") == "https://example.org/a?q=1"
    assert web.page_text("<head>hidden</head><p>Hello</p><script>secret</script><p>World</p>", True) == "Hello World"
    assert web_fetch._public_ipv4("8.8.8.8")
    for address in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "224.0.0.1", "100.64.0.1"):
        assert not web_fetch._public_ipv4(address)


@pytest.mark.asyncio
async def test_resolver_rejects_mixed_public_private(monkeypatch):
    import asyncio

    async def resolve(*args, **kwargs):
        return [(None, None, None, None, ("8.8.8.8", 443)),
                (None, None, None, None, ("10.0.0.1", 443))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    with pytest.raises(OSError, match="unsafe DNS"):
        await web_fetch.PublicResolver().resolve("example.org", 443)


@pytest.mark.parametrize("provider,search,url,expected", [
    ("gemini", "native", "native", ("native", "native")),
    ("openrouter", "native", "native", ("native", "off")),
    ("openrouter", "local", "auto", ("local", "local")),
    ("openai", "off", "local", ("off", "local")),
])
def test_backend_resolution(provider, search, url, expected):
    settings = SimpleNamespace(provider=provider, web_search_backend=search,
                               url_context_backend=url, brave_search_api_key="test")
    assert web.resolve_web_backends(settings) == expected
    settings.web_search_backend = "off"
    assert web.resolve_web_backends(settings)[0] == "off"


@pytest.mark.asyncio
@pytest.mark.parametrize("max_calls", [1, 4, 7])
async def test_registry_is_request_local_and_bounded(monkeypatch, max_calls):
    async def fake_search(query, api_key):
        assert api_key == "test"
        return {"results": [{"title": query}], "untrusted": True}

    monkeypatch.setattr(web, "search_web", fake_search)
    async def fake_fetch(url, **kwargs):
        return {"url": url, "text": "fixture", "untrusted": True}

    monkeypatch.setattr(web, "fetch_url", fake_fetch)
    original = LocalToolRegistry()
    registry = web.attach_local_web_tools(original, search=True, url=True, api_key="test", max_calls=max_calls)
    assert original.schemas() == []
    assert {s["name"] for s in registry.schemas()} == {"search_web", "read_url"}
    copied = registry.copy()
    for i in range(max_calls):
        call = (LocalToolCall("call", "read_url", {"url": "https://example.org"}) if i % 2
                else LocalToolCall("call", "search_web", {"query": "hello"}))
        result = await registry.execute(call)
        assert not result.is_error
    assert registry.schemas() == copied.schemas() == []
    result = await copied.execute(LocalToolCall("call", "search_web", {"query": "hello"}))
    assert result.is_error and result.output["error"] == "web_call_limit"

    result = await registry.execute(LocalToolCall("call", "read_url", {"url": "https://example.org"}))
    assert result.is_error and result.output["error"] == "web_call_limit"
    fresh = web.attach_local_web_tools(original, search=True, url=True, api_key="test", max_calls=max_calls)
    assert not (await fresh.execute(LocalToolCall("call", "search_web", {"query": "hello"}))).is_error
