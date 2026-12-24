import json
from io import BytesIO
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from hina_bot.ai import local_web_tools, web_fetch
from hina_bot.ai.local_tools import (
    LocalMediaOutput,
    LocalToolError,
    LocalToolExecutor,
    LocalToolRegistry,
    LocalToolSpec,
    ToolMediaSupport,
    fresh_gemini_final_request,
)
from hina_bot.ai.providers import _gemini_generate_content_contents, _gemini_input
from hina_bot.ai.reference_context_blocks import is_web_media_reference
from hina_bot.ai.web_fetch import PublicWebClient, WebHTTPError, WebResponse
from hina_bot.ai.web_media import WebMediaBudget
from hina_bot.ai.web_x import XPostAdapter

ID = "2135643074542117220"
URL = f"https://x.com/nursery_maid/status/{ID}"
IMAGE_URL = "https://pbs.twimg.com/media/example.png"
VIDEO_URL = "https://video.twimg.com/ext_tw_video/example.mp4"


def post(pid=ID, *, text="fixture", name="example", media=(), **extra):
    return {
        "id": pid, "type": "status", "provider": "twitter",
        "text": text, "author": {"name": name, "screen_name": name, "protected": False},
        "created_at": "fixture date", "media": {"all": list(media)}, **extra,
    }


def photo(url=IMAGE_URL):
    return {"type": "photo", "url": url, "width": 1200, "height": 630}


def video():
    return {"type": "video", "url": VIDEO_URL, "duration": 10.1,
            "thumbnail_url": IMAGE_URL,
            "formats": [{"container": "mp4", "url": VIDEO_URL, "bitrate": 60000}]}


def api(focal=None, **extra):
    return {"status": focal or post(), "code": 200, **extra}


def image_bytes():
    with BytesIO() as buffer:
        Image.new("RGB", (4, 3), "red").save(buffer, format="PNG")
        return buffer.getvalue()


class FakeClient:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.bytes_read = 0

    def remaining(self):
        return 10.0

    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        route = next((r for r in self.routes if url.startswith(r)), None)
        assert route is not None, url
        result = self.routes[route]
        if isinstance(result, Exception):
            raise result
        if isinstance(result, dict):
            data = json.dumps(result).encode()
            kind = "application/json"
        else:
            data, kind = result
        self.bytes_read += len(data)
        return WebResponse(url, kind, data, "utf-8")


@pytest.mark.parametrize("url", [
    URL, URL + "?s=20&t=tracking#section", URL + "/photo/1",
    f"https://twitter.com/nursery_maid/status/{ID}",
    f"https://x.com/i/web/status/{ID}", f"https://x.com/i/status/{ID}",
    f"https://fxtwitter.com/nursery_maid/status/{ID}",
])
def test_x_url_match(url):
    target = XPostAdapter().match(web_fetch.public_url(url))
    assert target.id == ID
    assert target.url.startswith("https://x.com/")
    assert "?" not in target.url and "#" not in target.url


@pytest.mark.parametrize("url", [
    f"https://x.com.evil.example/nursery_maid/status/{ID}",
    f"https://not-x.com/nursery_maid/status/{ID}",
    f"https://x.com/nursery_maid/status/{ID}/unrecognized",
    "https://x.com/nursery_maid", "https://twitter.com/search?q=test",
])
def test_no_x_match_for_lookalikes_or_nonpost(url):
    assert XPostAdapter().match(url) is None


@pytest.mark.asyncio
async def test_x_post_projects_and_delivers_image_quote_without_tracking_urls():
    focal = post(media=[photo(), photo("https://evil.example/private.png")],
                 quote=post("100", name="quoted", text="quote"),
                 replying_to={"status": "99", "screen_name": "parent"})
    client = FakeClient({"https://api.fxtwitter.com/2/status/": api(focal),
                         IMAGE_URL: (image_bytes(), "image/png")})
    result = await XPostAdapter().read(
        client, XPostAdapter().match(URL + "?t=private"), scope="post",
        media_support=ToolMediaSupport(images=True), media_budget=WebMediaBudget(),
    )
    assert isinstance(result, LocalMediaOutput)
    output = result.output
    assert output["source"] == "fxtwitter" and output["untrusted"]
    assert output["post"]["quote"]["author"]["handle"] == "quoted"
    assert output["post"]["replying_to"]["id"] == "99"
    assert len(output["post"]["media"]) == 1
    assert output["post"]["media"][0]["delivery"] == "native_image"
    assert result.media[1]["image_url"].startswith("data:image/png;base64,")
    assert "base64" not in json.dumps(output)
    assert [url for url, _ in client.calls] == [f"https://api.fxtwitter.com/2/status/{ID}", IMAGE_URL]
    assert client.calls[1][1]["allowed_hosts"] == frozenset({"pbs.twimg.com"})


@pytest.mark.asyncio
async def test_thread_and_replies_are_bounded_deduplicated_and_text_only_without_support():
    client = FakeClient({
        "https://api.fxtwitter.com/2/conversation/": api(
            post(media=[photo()]), thread=[post(ID), post("99", name="parent")] + [
                post(str(i), name="thread") for i in range(100, 110)
            ],
            replies=[post("99")] + [post(str(i), name="reply") for i in range(200, 220)],
            cursor={"bottom": "private cursor"},
        ),
    })
    result = await XPostAdapter().read(
        client, XPostAdapter().match(URL), scope="conversation",
        media_support=ToolMediaSupport(), media_budget=WebMediaBudget(),
    )
    assert len(result["thread"]) == len(result["replies"]) == 5
    assert result["thread"][0]["id"] == "99"
    assert result["replies"][0]["id"] == "200"
    assert result["has_more_replies"] and result["replies_status"] == "bounded_sample"
    assert result["post"]["media"][0]["delivery"] == "unsupported_provider"
    assert len(client.calls) == 1 and "private cursor" not in json.dumps(result)


@pytest.mark.asyncio
async def test_failed_thread_falls_back_to_post_then_official_embed():
    client = FakeClient({
        "https://api.fxtwitter.com/2/thread/": WebHTTPError(503),
        "https://api.fxtwitter.com/2/status/": WebHTTPError(502),
        "https://publish.x.com/oembed": {
            "url": URL, "author_name": "original author",
            "html": '<blockquote><p>본문<br>이어서<script>bad()</script></p>author</blockquote>',
        },
    })
    result = await XPostAdapter().read(
        client, XPostAdapter().match(URL + "?s=42"), scope="thread",
        media_support=ToolMediaSupport(images=True), media_budget=WebMediaBudget(),
    )
    assert result["source"] == "x_oembed"
    assert result["text"] == "본문\n이어서"
    assert result["context_status"] == "post_only"
    assert result["post"]["media_status"] == "unknown"
    assert "s%3D42" not in client.calls[-1][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    api({"type": "tombstone", "reason": "private", "id": ID}),
    api({**post(), "author": {"protected": True, "screen_name": "private"}}),
    WebHTTPError(404),
])
async def test_unavailable_post_never_falls_back(payload):
    client = FakeClient({"https://api.fxtwitter.com/2/status/": payload})
    with pytest.raises(LocalToolError, match="post_unavailable"):
        await XPostAdapter().read(
            client, XPostAdapter().match(URL), scope="post",
            media_support=None, media_budget=WebMediaBudget(),
        )
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_mismatched_fx_or_oembed_post_rejected():
    client = FakeClient({
        "https://api.fxtwitter.com/2/status/": api(post("777")),
        "https://publish.x.com/oembed": {"url": "https://x.com/other/status/777", "html": "<p>bad</p>"},
    })
    with pytest.raises(LocalToolError, match="invalid_web_response"):
        await XPostAdapter().read(client, XPostAdapter().match(URL), scope="post",
                                  media_support=None, media_budget=WebMediaBudget())


@pytest.mark.asyncio
@pytest.mark.parametrize("native_video", [False, True])
async def test_video_delivery_and_thumbnail_fallback(native_video):
    client = FakeClient({
        "https://api.fxtwitter.com/2/status/": api(post(media=[video()])),
        VIDEO_URL: (b"\x00\x00\x00\x18ftypmp42" + b"fixture", "video/mp4"),
        IMAGE_URL: (image_bytes(), "image/png"),
    })
    result = await XPostAdapter().read(
        client, XPostAdapter().match(URL), scope="post",
        media_support=ToolMediaSupport(images=True, video=native_video), media_budget=WebMediaBudget(),
    )
    native = result.output["post"]["media"][0]["delivery"]
    assert native == ("native_video" if native_video else "thumbnail_only")
    assert result.media[1]["type"] == ("input_video" if native_video else "input_image")
    if native_video:
        assert result.media[1]["_hina_video_limit"] == 11
    else:
        assert not any(url == VIDEO_URL for url, _ in client.calls)


@pytest.mark.asyncio
async def test_bad_image_and_exhausted_budget_keep_text():
    client = FakeClient({
        "https://api.fxtwitter.com/2/status/": api(post(media=[photo()])),
        IMAGE_URL: (b"not a PNG", "image/png"),
    })
    budget = WebMediaBudget()
    result = await XPostAdapter().read(
        client, XPostAdapter().match(URL), scope="post",
        media_support=ToolMediaSupport(images=True), media_budget=budget,
    )
    assert result["text"] == "fixture"
    assert result["post"]["media"][0]["media_error"] == "unsupported_media"
    assert budget.attempts == 1 and budget.bytes_read == len(b"not a PNG")
    budget.items = 4
    result = await XPostAdapter().read(
        client, XPostAdapter().match(URL), scope="post",
        media_support=ToolMediaSupport(images=True), media_budget=budget,
    )
    assert result["post"]["media"][0]["media_error"] == "media_budget_exhausted"
    assert len([url for url, _ in client.calls if url == IMAGE_URL]) == 1


class FakeResponse:
    def __init__(self, status=200, *, headers=None, kind="text/plain", data=b"hello"):
        self.status = status
        self.headers = headers or {}
        self.content_type = kind
        self.content_length = None
        self.charset = "utf-8"
        self.content = self
        self.data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def iter_chunked(self, size):
        for offset in range(0, len(self.data), size):
            yield self.data[offset:offset + size]


@pytest.mark.asyncio
@pytest.mark.parametrize("location", ["http://127.0.0.1/secret", "https://evil.example/photo", "http://pbs.twimg.com/"])
async def test_shared_client_revalidates_cdn_redirects(location):
    session = NS(get=Mock(
        return_value=FakeResponse(302, headers={"Location": location})))
    client = PublicWebClient(session)
    with pytest.raises(LocalToolError, match="unsafe_url"):
        await client.get(IMAGE_URL, content_types={"image/png"}, allowed_hosts=frozenset({"pbs.twimg.com"}))
    assert session.get.call_count == 1


@pytest.mark.asyncio
async def test_shared_client_stream_limit_and_generic_contract(monkeypatch):

    session = NS(get=Mock(return_value=FakeResponse(data=b"1234")))
    client = PublicWebClient(session)
    with pytest.raises(LocalToolError, match="response_too_large"):
        await client.get("https://example.org", content_types={"text/plain"}, max_bytes=3)
    assert client.bytes_read == 4

    class SessionContext:
        async def __aenter__(self):
            return NS(get=Mock(return_value=FakeResponse(data=b"some text")))

        async def __aexit__(self, *args):
            pass

    monkeypatch.setattr(local_web_tools, "public_web_session", SessionContext)
    assert await local_web_tools.fetch_url("https://example.org") == {
        "url": "https://example.org/", "text": "some text", "untrusted": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,model,api_mode,supported", [
    ("gemini", "gemini-3.8-flash", "interactions", True),
    ("gemini", "gemini-3.8-flash", "generate_content", True),
    ("openai", "gpt-5-mini", "", True),
    ("openrouter", "google/gemini-3.8-flash", "", True),
    ("openrouter", "text-only/example", "", False),
])
async def test_local_web_media_continuation_provider_transport(provider, model, api_mode, supported):
    registry = LocalToolRegistry()

    async def read(args, support):
        assert support.images == supported
        assert support.video == (api_mode == "interactions")
        output = {"text": "body", "untrusted": True}
        if not support.images:
            return output
        media = [{"type": "input_image", "image_url": "data:image/png;base64,AAAA", "detail": "auto"}]
        if support.video:
            media.append({"type": "input_video", "video_url": "data:video/mp4;base64,BBBB", "_hina_video_limit": 10})
        return LocalMediaOutput(output, tuple(media))

    registry.register(LocalToolSpec("read_url", "read", {"type": "object"}), read, media_aware=True)
    first = NS(status="completed", output_text="", output=[{
        "type": "function_call", "call_id": "call", "name": "read_url", "arguments": {"url": URL},
    }], _hina_gemini_api=api_mode, openrouter_metadata={
        "endpoints": {"available": [{"provider": "selected", "selected": True}]},
    })
    last = NS(status="completed", output_text="done", output=[])
    send = AsyncMock(side_effect=[first, last])
    initial = {"model": model, "input": [{"role": "user", "content": "question"}], "tools": registry.schemas()}
    result = await LocalToolExecutor(registry).run(
        send, initial, provider=provider,
        media_support_lookup=AsyncMock(return_value={"image": supported}),
    )
    followup = send.await_args_list[1].args[0]
    output = next(row for row in followup["input"] if row.get("type") == "function_call_output")
    assert "AAAA" not in output["output"] and "BBBB" not in output["output"]
    if api_mode == "interactions":
        native = next(item for item in _gemini_input(followup["input"]) if item["type"] == "function_result")
        assert native["result"][1]["type"] == "image"
        assert native["result"][2] == {"type": "video", "mime_type": "video/mp4", "data": "BBBB",
                                       "processing": {"type": "static", "end_offset": "10s"}}
        recovery = fresh_gemini_final_request(initial, followup, last, result.recovery_evidence)
        assert any(part.get("type") == "input_video" for row in recovery["input"]
                   for part in row.get("content", []) if isinstance(part, dict))
    elif supported:
        assert "_hina_media" not in output
        assert is_web_media_reference(followup["input"][-1])
        assert followup["input"][-1]["content"][-1]["type"] == "input_image"
        if api_mode == "generate_content":
            contents = _gemini_generate_content_contents(followup["input"])
            assert any(p.get("inline_data", {}).get("data") == "AAAA"
                       for row in contents for p in row["parts"])
    else:
        assert not any(is_web_media_reference(row) for row in followup["input"])


@pytest.mark.asyncio
async def test_long_thread_window_keeps_focal_neighbors():
    rows = [post(str(i)) for i in range(100, 120)]
    rows.insert(10, post())
    client = FakeClient({"https://api.fxtwitter.com/2/thread/": api(thread=rows)})
    result = await XPostAdapter().read(
        client, XPostAdapter().match(URL), scope="thread",
        media_support=None, media_budget=WebMediaBudget(),
    )
    assert result["thread_focal_index"] == 10
    assert [row["id"] for row in result["thread"]] == ["108", "109", "110", "111", "112"]
