import json
from io import BytesIO
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from PIL import Image

from hina_bot.ai import local_web_tools
from hina_bot.ai.local_tools import (
    LocalMediaOutput,
    LocalToolCall,
    LocalToolError,
    ToolMediaSupport,
)
from hina_bot.ai.web_fetch import WebResponse, public_url
from hina_bot.ai.web_media import WebMediaBudget
from hina_bot.ai.web_youtube import OEMBED_HOSTS, THUMBNAIL_HOSTS, YouTubeVideoAdapter

ID = "7lCDEYXw3mM"
URL = f"https://www.youtube.com/watch?v={ID}"
THUMBNAIL = f"https://i.ytimg.com/vi/{ID}/hqdefault.jpg"
OEMBED = "https://www.youtube.com/oembed"


def payload(**extra):
    return {
        "title": "Educational video fixture", "author_name": "Channel fixture",
        "author_url": "https://www.youtube.com/@fixture",
        "type": "video", "provider_name": "YouTube",
        "thumbnail_url": THUMBNAIL, "thumbnail_width": 480, "thumbnail_height": 360,
        "html": f'<iframe src="https://www.youtube.com/embed/{ID}?feature=oembed"></iframe>',
        **extra,
    }


def jpeg():
    with BytesIO() as buffer:
        Image.new("RGB", (4, 3), "red").save(buffer, format="JPEG")
        return buffer.getvalue()


class FakeResponse:
    """Small aiohttp-shaped fixture using the real public client and byte limits."""

    def __init__(self, data, *, content_type="application/json", status=200, headers=None):
        self.data = data
        self.status = status
        self.headers = headers or {}
        self.content_type = content_type
        self.content_length = len(data)
        self.charset = "utf-8"
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def iter_chunked(self, size):
        for start in range(0, len(self.data), size):
            yield self.data[start:start + size]


def fixture_session(metadata=None, *, image=None, status=200, redirects=None):
    """Test the adapter via actual PublicWebClient, without external network."""
    requests = []
    raw = payload() if metadata is None else metadata
    body = raw if isinstance(raw, bytes) else json.dumps(raw).encode()

    def get(url, *, allow_redirects):
        assert not allow_redirects
        requests.append(url)
        if url in (redirects or {}):
            return FakeResponse(b"", status=302, headers={"Location": redirects[url]})
        if url.startswith(OEMBED + "?"):
            return FakeResponse(body, status=status)
        if url == THUMBNAIL:
            return FakeResponse(jpeg() if image is None else image, content_type="image/jpeg")
        pytest.fail(f"unexpected request: {url}")

    class Session:
        def __init__(self):
            self.get = Mock(side_effect=get)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    return Session, requests


@pytest.mark.parametrize("url", [
    URL,
    URL + "&si=tracking&t=57&list=playlist#fragment",
    f"http://youtube.com/watch?v={ID}",
    f"https://m.youtube.com/watch?feature=share&v={ID}",
    f"https://youtube.com/shorts/{ID}?si=tracking",
    f"https://youtu.be/{ID}?t=123",
    f"https://www.youtube.com/live/{ID}",
    f"https://www.youtube.com/embed/{ID}",
    f"https://www.youtube-nocookie.com/embed/{ID}?rel=0",
])
def test_normalizes_single_video_urls(url):
    target = YouTubeVideoAdapter().match(public_url(url))
    assert target.id == ID
    assert target.url == URL


@pytest.mark.parametrize("url", [
    f"https://youtube.com.evil.example/watch?v={ID}",
    f"https://youtube.example/watch?v={ID}",
    f"https://youtu.be.evil.example/{ID}",
    f"https://youtube.com/watch?v={ID}&v=11111111111",
    f"https://youtube.com/watch?v={ID}&v=",
    f"https://youtube.com/watch?v=../../{ID}",
    f"https://youtube.com/watch?v={ID}extra",
    "https://youtube.com/watch?v=",
    "https://youtube.com/playlist?list=playlist",
    "https://youtube.com/@channel",
    f"https://youtu.be/{ID}/extra",
    f"https://youtube-nocookie.com/watch?v={ID}",
])
def test_nonvideo_or_ambiguous_urls_not_matched(url):
    assert YouTubeVideoAdapter().match(public_url(url)) is None


@pytest.mark.asyncio
async def test_real_dispatch_metadata_without_media_support(monkeypatch):
    session, requests = fixture_session(payload(
        author_url="https://www.youtube.com/@fixture?private=tracking",
        thumbnail_url=THUMBNAIL + "?tracking=remove",
        html=f'<iframe src="https://www.youtube.com/embed/{ID}"></iframe><script>no</script>',
        extra_field="discard",
    ))
    monkeypatch.setattr(local_web_tools, "public_web_session", session)
    result = await local_web_tools.fetch_url(URL + "&t=25&si=tracking", media_support=ToolMediaSupport())
    assert result["source"] == "youtube_oembed" and result["untrusted"] is True
    assert result["url"] == URL
    assert result["text_kind"] == "title"
    assert result["text"] == result["video"]["title"] == "Educational video fixture"
    video = result["video"]
    assert video["id"] == ID and video["content_status"] == "not_inspected"
    assert video["description_status"] == "unavailable"
    assert video["author"] == {"name": "Channel fixture", "url": "https://www.youtube.com/@fixture"}
    assert video["thumbnail"] == {"kind": "thumbnail", "url": THUMBNAIL, "delivery": "unsupported_provider",
                                  "width": 480, "height": 360}
    assert "extra_field" not in result and "iframe" not in json.dumps(result)
    assert len(requests) == 1
    assert parse_qs(urlsplit(requests[0]).query) == {"url": [URL], "format": ["json"]}


@pytest.mark.asyncio
async def test_thumbnail_delivery_uses_shared_media_and_never_native_video(monkeypatch):
    session, requests = fixture_session()
    monkeypatch.setattr(local_web_tools, "public_web_session", session)
    budget = WebMediaBudget()
    result = await local_web_tools.fetch_url(
        f"https://youtu.be/{ID}?t=12", media_support=ToolMediaSupport(images=True, video=True),
        media_budget=budget,
    )
    assert isinstance(result, LocalMediaOutput)
    assert result.output["video"]["thumbnail"]["delivery"] == "thumbnail_only"
    assert result.output["video"]["content_status"] == "not_inspected"
    assert json.loads(result.media[0]["text"]) == {
        "video_id": ID, "media_url": THUMBNAIL, "media_kind": "thumbnail", "delivery": "thumbnail_only",
    }
    assert result.media[1]["type"] == "input_image"
    assert result.media[1]["image_url"].startswith("data:image/jpeg;base64,")
    assert "base64" not in json.dumps(result.output)
    assert budget.items == budget.attempts == 1 and budget.videos == 0 and budget.bytes_read > 0
    assert len(requests) == 2 and requests[1] == THUMBNAIL


@pytest.mark.asyncio
async def test_thumbnail_budget_across_registry_calls(monkeypatch):
    session, requests = fixture_session()
    monkeypatch.setattr(local_web_tools, "public_web_session", session)
    registry = local_web_tools.attach_local_web_tools(None, search=False, url=True, api_key="", max_calls=5)
    args = {"url": URL}
    for i in range(4):
        result = await registry.execute(LocalToolCall(str(i), "read_url", args),
                                        web_media=ToolMediaSupport(images=True))
        assert result.media and not result.is_error
    result = await registry.execute(LocalToolCall("last", "read_url", args),
                                    web_media=ToolMediaSupport(images=True))
    assert not result.is_error and not result.media
    assert result.output["video"]["thumbnail"]["media_error"] == "media_budget_exhausted"
    assert requests.count(THUMBNAIL) == 4
    assert len(requests) == 9


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["thread", "conversation"])
async def test_unsupported_scope_no_network(monkeypatch, scope):
    session, requests = fixture_session()
    monkeypatch.setattr(local_web_tools, "public_web_session", session)
    with pytest.raises(LocalToolError, match="unsupported_scope"):
        await local_web_tools.fetch_url(URL, scope=scope)
    assert requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("thumbnail", [
    "https://evil.example/vi/7lCDEYXw3mM/hqdefault.jpg",
    "https://i.ytimg.com.evil.example/vi/7lCDEYXw3mM/hqdefault.jpg",
    "https://i.ytimg.com/vi/11111111111/hqdefault.jpg",
    "https://i.ytimg.com/vi/7lCDEYXw3mM/../secret.jpg",
    f"http://i.ytimg.com/vi/{ID}/hqdefault.jpg",
    None,
])
async def test_invalid_thumbnail_leaves_metadata_and_no_download(monkeypatch, thumbnail):
    session, requests = fixture_session(payload(thumbnail_url=thumbnail))
    monkeypatch.setattr(local_web_tools, "public_web_session", session)
    result = await local_web_tools.fetch_url(URL, media_support=ToolMediaSupport(images=True))
    assert result["video"]["thumbnail_status"] == "unavailable_or_unsupported"
    assert result["video"]["title"] == "Educational video fixture"
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_bad_thumbnail_mime_or_redirect_keeps_metadata(monkeypatch):
    session, requests = fixture_session(image=b"not an image")
    monkeypatch.setattr(local_web_tools, "public_web_session", session)
    result = await local_web_tools.fetch_url(URL, media_support=ToolMediaSupport(images=True))
    assert result["video"]["thumbnail"]["media_error"] == "unsupported_media"
    assert len(requests) == 2
    session, requests = fixture_session(redirects={THUMBNAIL: "https://evil.example/steal"})
    monkeypatch.setattr(local_web_tools, "public_web_session", session)
    result = await local_web_tools.fetch_url(URL, media_support=ToolMediaSupport(images=True))
    assert result["video"]["thumbnail"]["media_error"] == "unsafe_url"
    assert requests[-1] == THUMBNAIL and len(requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", [
    payload(html='<iframe src="https://www.youtube.com/embed/11111111111"></iframe>'),
    payload(html=f'<iframe src="https://evil.example/embed/{ID}"></iframe>'),
    payload(html=f'<iframe src="https://www.youtube.com/embed/{ID}"></iframe>' * 2),
    payload(html=""),
    payload(provider_name="Other"),
    payload(type="photo"),
    payload(title=None),
    payload(author_name=""),
    b"not JSON",
    b"[]",
])
async def test_invalid_or_mismatched_oembed_response_rejected(monkeypatch, metadata):
    session, requests = fixture_session(metadata)
    monkeypatch.setattr(local_web_tools, "public_web_session", session)
    with pytest.raises(LocalToolError, match="invalid_web_response"):
        await local_web_tools.fetch_url(URL, media_support=ToolMediaSupport(images=True))
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 404, 410])
async def test_unavailable_videos_not_retried(monkeypatch, status):
    session, requests = fixture_session(status=status)
    monkeypatch.setattr(local_web_tools, "public_web_session", session)
    with pytest.raises(LocalToolError, match="video_unavailable"):
        await local_web_tools.fetch_url(URL)
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_oembed_redirect_rejected(monkeypatch):
    from urllib.parse import urlencode

    endpoint = OEMBED + "?" + urlencode({"url": URL, "format": "json"})
    session, requests = fixture_session(redirects={endpoint: "https://evil.example/oembed"})
    monkeypatch.setattr(local_web_tools, "public_web_session", session)
    with pytest.raises(LocalToolError, match="unsafe_url"):
        await local_web_tools.fetch_url(URL)
    assert requests == [endpoint]


@pytest.mark.asyncio
async def test_oembed_and_thumbnail_hosts_are_fixed():
    class Client:
        bytes_read = 0

        def __init__(self):
            self.calls = []

        def remaining(self):
            return 10

        async def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            if url.startswith(OEMBED):
                data, mime = json.dumps(payload()).encode(), "application/json"
            else:
                data, mime = jpeg(), "image/jpeg"
            self.bytes_read += len(data)
            return WebResponse(url, mime, data, "utf-8")

    client = Client()
    adapter = YouTubeVideoAdapter()
    result = await adapter.read(client, adapter.match(URL), scope="post",
                                media_support=ToolMediaSupport(images=True), media_budget=WebMediaBudget())
    assert isinstance(result, LocalMediaOutput)
    assert client.calls[0][1]["allowed_hosts"] == OEMBED_HOSTS
    assert client.calls[1][1]["allowed_hosts"] == THUMBNAIL_HOSTS
