"""Public YouTube video metadata and reference thumbnails, without a video download."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urlsplit

from .local_tools import LocalMediaOutput, LocalToolError, ToolMediaSupport
from .web_fetch import PublicWebClient, WebHTTPError, get_json, public_url
from .web_media import WebMediaBudget

YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com"})
EMBED_HOSTS = YOUTUBE_HOSTS | {"youtube-nocookie.com", "www.youtube-nocookie.com"}
OEMBED_HOSTS = frozenset({"www.youtube.com", "youtube.com"})
THUMBNAIL_HOSTS = frozenset({"i.ytimg.com", "img.youtube.com"})
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
VIDEO_PATH = re.compile(r"/(?:shorts|embed|live)/([A-Za-z0-9_-]{11})/?")
EMBED_PATH = re.compile(r"/embed/([A-Za-z0-9_-]{11})/?")
SHORT_PATH = re.compile(r"/([A-Za-z0-9_-]{11})/?")
THUMBNAIL_PATH = re.compile(
    r"/(?:vi|vi_webp)/([A-Za-z0-9_-]{11})/[A-Za-z0-9_-]{1,64}\.(?:jpg|jpeg|png|webp)"
)


@dataclass(frozen=True)
class YouTubeVideoTarget:
    id: str
    url: str


def _target(video_id: str) -> YouTubeVideoTarget:
    return YouTubeVideoTarget(video_id, f"https://www.youtube.com/watch?v={video_id}")


def _https_parts(value, hosts):
    """Do not retain arbitrary remote URLs or tracking parameters."""
    try:
        url = public_url(value)
        parts = urlsplit(url)
    except (LocalToolError, ValueError):
        return None
    if parts.scheme != "https" or parts.hostname not in hosts or len(url) > 512:
        return None
    return parts


class _EmbedIdentity(HTMLParser):
    """Check identity from oEmbed markup; never render/forward it or load its iframe."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ids = []

    def handle_starttag(self, tag, attrs):
        if tag != "iframe":
            return
        for key, value in attrs:
            if key != "src":
                continue
            parts = _https_parts(value, EMBED_HOSTS)
            match = EMBED_PATH.fullmatch(parts.path) if parts else None
            self.ids.append(match[1] if match else None)


def _metadata(payload: dict, target: YouTubeVideoTarget) -> dict:
    title, author = payload.get("title"), payload.get("author_name")
    markup = payload.get("html")
    if (payload.get("provider_name") != "YouTube" or payload.get("type") != "video"
            or not isinstance(title, str) or not title.strip()
            or not isinstance(author, str) or not author.strip()
            or not isinstance(markup, str) or len(markup) > 8192):
        raise LocalToolError("invalid_web_response")
    identity = _EmbedIdentity()
    identity.feed(markup)
    identity.close()
    if identity.ids != [target.id]:
        raise LocalToolError("invalid_web_response")

    title = title.strip()[:300]
    channel = {"name": author.strip()[:120]}
    parts = _https_parts(payload.get("author_url"), YOUTUBE_HOSTS)
    if parts and parts.path.startswith(("/@", "/channel/", "/user/", "/c/")):
        channel["url"] = f"https://www.youtube.com{parts.path}"
    result = {
        "url": target.url, "source": "youtube_oembed", "scope": "post",
        "text": title, "text_kind": "title", "untrusted": True,
        "video": {
            "id": target.id, "title": title, "author": channel,
            "content_status": "not_inspected",
            "description_status": "unavailable",
        },
    }
    video = result["video"]
    parts = _https_parts(payload.get("thumbnail_url"), THUMBNAIL_HOSTS)
    match = THUMBNAIL_PATH.fullmatch(parts.path) if parts else None
    if not match or match[1] != target.id:
        video["thumbnail_status"] = "unavailable_or_unsupported"
        return result

    thumbnail = {
        "kind": "thumbnail", "url": f"https://{parts.hostname}{parts.path}",
        "delivery": "metadata_only",
    }
    for dimension in ("width", "height"):
        value = payload.get(f"thumbnail_{dimension}")
        if type(value) is int and 0 < value <= 10000:
            thumbnail[dimension] = value
    video["thumbnail"] = thumbnail
    return result


class YouTubeVideoAdapter:
    def match(self, url: str) -> YouTubeVideoTarget | None:
        parts = urlsplit(url)
        host = parts.hostname
        if host == "youtu.be":
            match = SHORT_PATH.fullmatch(parts.path)
            return _target(match[1]) if match else None
        if host not in EMBED_HOSTS:
            return None
        if host not in YOUTUBE_HOSTS:
            match = EMBED_PATH.fullmatch(parts.path)
            return _target(match[1]) if match else None
        if parts.path in ("/watch", "/watch/"):
            try:
                ids = parse_qs(parts.query, keep_blank_values=True, max_num_fields=100).get("v", [])
            except ValueError:
                return None
            return _target(ids[0]) if len(ids) == 1 and VIDEO_ID.fullmatch(ids[0]) else None
        match = VIDEO_PATH.fullmatch(parts.path)
        return _target(match[1]) if match else None

    async def read(self, client: PublicWebClient, target: YouTubeVideoTarget, *, scope: str,
                   media_support: ToolMediaSupport | None,
                   media_budget: WebMediaBudget) -> dict | LocalMediaOutput:
        if scope != "post":
            raise LocalToolError("unsupported_scope")
        # Send only the normalized public video URL. Never send tracking,
        # playlist, start-time, session or other user-supplied query parameters.
        query = urlencode({"url": target.url, "format": "json"})
        try:
            async with asyncio.timeout(min(6, max(0.01, client.remaining() - 0.2))):
                payload = await get_json(client, f"https://www.youtube.com/oembed?{query}", OEMBED_HOSTS)
        except WebHTTPError as exc:
            if exc.status in (400, 401, 403, 404, 410):
                # This can also mean embedding is disabled: do not infer that
                # the video is private/deleted and do not try alternate access.
                raise LocalToolError("video_unavailable") from exc
            raise
        except TimeoutError as exc:
            raise LocalToolError("url_fetch_failed") from exc

        result = _metadata(payload, target)
        thumbnail = result["video"].get("thumbnail")
        if not thumbnail:
            return result
        if not media_support or not media_support.images:
            thumbnail["delivery"] = "unsupported_provider"
            return result
        try:
            block = await media_budget.fetch(
                client, thumbnail["url"], kind="image", allowed_hosts=THUMBNAIL_HOSTS,
            )
        except LocalToolError as exc:
            thumbnail["media_error"] = exc.code
            return result
        thumbnail["delivery"] = "thumbnail_only"
        label = {"type": "input_text", "text": json.dumps({
            "video_id": target.id, "media_url": thumbnail["url"],
            "media_kind": "thumbnail", "delivery": thumbnail["delivery"],
        }, ensure_ascii=False)}
        return LocalMediaOutput(result, (label, block))
