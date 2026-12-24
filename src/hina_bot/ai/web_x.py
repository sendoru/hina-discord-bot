"""Public X posts via FxTwitter v2, with official oEmbed text fallback."""

from __future__ import annotations

import asyncio
import json
import math
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urlencode, urlsplit

from .local_tools import LocalMediaOutput, LocalToolError, ToolMediaSupport
from .web_fetch import PublicWebClient, WebHTTPError, public_url
from .web_media import MAX_VIDEO_SECONDS, WebMediaBudget

X_HOSTS = frozenset({
    "x.com", "www.x.com", "mobile.x.com",
    "twitter.com", "www.twitter.com", "mobile.twitter.com",
    "fxtwitter.com", "www.fxtwitter.com", "vxtwitter.com", "www.vxtwitter.com",
    "fixupx.com", "www.fixupx.com",
})
FX_HOST = frozenset({"api.fxtwitter.com"})
OEMBED_HOSTS = frozenset({"publish.x.com", "publish.twitter.com"})
IMAGE_HOSTS = frozenset({"pbs.twimg.com"})
VIDEO_HOSTS = frozenset({"video.twimg.com"})
STATUS_ID = re.compile(r"[0-9]{1,20}")
HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
POST_PATH = re.compile(
    r"/(?:(?P<handle>[A-Za-z0-9_]{1,15})/status(?:es)?|i/web/status)/"
    r"(?P<id>[0-9]{1,20})(?:/(?:photo|video)/[0-9]+)?/?"
)
MAX_THREAD_POSTS = 5
MAX_REPLIES = 5
MAX_MEDIA_PER_POST = 4


def _string(value, limit: int) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _id(value) -> str:
    return value if isinstance(value, str) and STATUS_ID.fullmatch(value) else ""


def _handle(value) -> str:
    return value if isinstance(value, str) and HANDLE.fullmatch(value) else ""


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value) -> list:
    return value if isinstance(value, list) else []


def _number(value, maximum=1_000_000_000):
    return value if type(value) in (int, float) and 0 <= value <= maximum else None


def _media_url(value, hosts):
    try:
        url = public_url(value)
        if len(url) > 512:
            return ""
    except LocalToolError:
        return ""
    parts = urlsplit(url)
    return url if parts.scheme == "https" and parts.hostname in hosts else ""


@dataclass(frozen=True)
class XPostTarget:
    id: str
    url: str


def _post_url(post_id, handle=""):
    return f"https://x.com/{handle or 'i/web'}/status/{post_id}"


def _project_media(raw) -> list[dict]:
    media = _dict(raw)
    rows = _list(media.get("all")) or (
        _list(media.get("photos"))[:MAX_MEDIA_PER_POST] +
        _list(media.get("videos"))[:MAX_MEDIA_PER_POST]
    )
    projected, seen = [], set()
    for row in rows[:MAX_MEDIA_PER_POST * 2]:
        row = _dict(row)
        kind = row.get("type")
        if kind not in ("photo", "video", "gif"):
            continue
        # Only native X CDN objects are eligible. Never fetch card/external
        # videos, article URLs, or arbitrary URLs returned by the API.
        photo_url = _media_url(row.get("url"), IMAGE_HOSTS)
        video_url = _media_url(row.get("url"), VIDEO_HOSTS)
        thumbnail = _media_url(row.get("thumbnail_url"), IMAGE_HOSTS)
        if kind == "photo" and not photo_url:
            continue
        if kind != "photo" and not (video_url or photo_url or thumbnail):
            continue
        url = photo_url or video_url or thumbnail
        if url in seen:
            continue
        seen.add(url)
        item = {"kind": kind, "url": url, "delivery": "metadata_only"}
        for key in ("width", "height", "duration"):
            value = _number(row.get(key))
            if value is not None:
                item[key] = value
        if alt := _string(row.get("altText"), 500):
            item["alt_text"] = alt
        if thumbnail:
            item["thumbnail_url"] = thumbnail
        if kind != "photo" and video_url:
            # Prefer a bounded MP4 variant over the highest-quality default.
            variants = [
                (v.get("bitrate") or 0, candidate)
                for v in _list(row.get("formats"))[:16] if isinstance(v, dict)
                and v.get("container") == "mp4"
                and _number(v.get("bitrate") or 0) is not None
                and (candidate := _media_url(v.get("url"), VIDEO_HOSTS))
                and urlsplit(candidate).path.endswith(".mp4")
            ]
            candidate = min(variants)[1] if variants else video_url
            if urlsplit(candidate).path.endswith(".mp4"):
                item["video_url"] = candidate
        projected.append(item)
        if len(projected) == MAX_MEDIA_PER_POST:
            break
    return projected


def _project_post(raw, *, text_limit: int, include_quote: bool = True) -> dict | None:
    post = _dict(raw)
    post_id = _id(post.get("id"))
    if not post_id or post.get("type") != "status" or post.get("provider") != "twitter":
        return None
    author = _dict(post.get("author"))
    # A protected or unavailable post is never eligible for delivery.
    if author.get("protected") is True:
        return None
    handle = _handle(author.get("screen_name"))
    if not handle or not isinstance(post.get("text"), str):
        return None
    result = {
        "id": post_id, "url": _post_url(post_id, handle),
        "author": {"name": _string(author.get("name"), 120), "handle": handle},
        "text": _string(post.get("text"), text_limit),
        "created_at": _string(post.get("created_at"), 80),
        "media": _project_media(post.get("media"))[:MAX_MEDIA_PER_POST if include_quote else 2],
    }
    if post.get("media") and not result["media"]:
        result["media_status"] = "unavailable_or_unsupported"
    if len(post["text"]) > text_limit:
        result["text_truncated"] = True
    parent = _dict(post.get("replying_to"))
    if parent_id := _id(parent.get("status")):
        result["replying_to"] = {
            "id": parent_id, "url": _post_url(parent_id, _handle(parent.get("screen_name"))),
        }
    if include_quote and post.get("quote"):
        result["quote"] = _project_post(post["quote"], text_limit=1500, include_quote=False) or {
            "unavailable": True,
        }
    return result


def _project_rows(rows, *, count, seen):
    posts = []
    for row in _list(rows)[:count * 3]:
        post = _project_post(row, text_limit=700, include_quote=False)
        if not post or post["id"] in seen:
            continue
        seen.add(post["id"])
        posts.append(post)
        if len(posts) >= count:
            break
    return posts


class _EmbedText(HTMLParser):
    """Only the official embed's blockquote paragraph is post-body text."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.quote = self.paragraph = self.hidden = False
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "blockquote":
            self.quote = True
        elif tag == "p" and self.quote:
            self.paragraph = True
        elif tag in ("script", "style"):
            self.hidden = True
        elif tag == "br" and self.paragraph:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "blockquote":
            self.quote = self.paragraph = False
        elif tag == "p":
            self.paragraph = False
        elif tag in ("script", "style"):
            self.hidden = False

    def handle_data(self, data):
        if self.quote and self.paragraph and not self.hidden:
            self.parts.append(data)


async def _get_json(client, url, hosts):
    response = await client.get(url, content_types={"application/json"}, allowed_hosts=hosts)
    try:
        data = json.loads(response.body)
    except (ValueError, RecursionError) as exc:
        raise LocalToolError("invalid_web_response") from exc
    if not isinstance(data, dict):
        raise LocalToolError("invalid_web_response")
    return data


class XPostAdapter:
    def match(self, url: str) -> XPostTarget | None:
        parts = urlsplit(url)
        if parts.hostname not in X_HOSTS:
            return None
        match = POST_PATH.fullmatch(parts.path)
        if not match:
            return None
        post_id = match["id"]
        handle = match["handle"] or ""
        # Discard tracking/query/fragment information, including when contacting
        # the third-party public API. Fx v2 only needs the numeric post ID.
        return XPostTarget(post_id, _post_url(post_id, "" if handle == "i" else handle))

    async def _fx(self, client, target, scope):
        endpoint = "status" if scope == "post" else scope
        async with asyncio.timeout(min(3.5, max(0.01, client.remaining() - 0.2))):
            raw = await _get_json(
                client, f"https://api.fxtwitter.com/2/{endpoint}/{target.id}", FX_HOST,
            )
        if raw.get("code") != 200:
            if raw.get("code") in (404, 410):
                raise LocalToolError("post_unavailable")
            raise LocalToolError("invalid_web_response")
        focal = _dict(raw.get("status"))
        if focal.get("type") == "tombstone" or _dict(focal.get("author")).get("protected") is True:
            raise LocalToolError("post_unavailable")
        post = _project_post(focal, text_limit=3000)
        if not post or post["id"] != target.id:
            raise LocalToolError("invalid_web_response")
        output = {
            "url": post["url"], "text": post["text"], "post": post,
            "source": "fxtwitter", "scope": scope, "untrusted": True,
        }
        if scope != "post":
            seen = {target.id}
            rows = _list(raw.get("thread"))
            focal_index = next((i for i, row in enumerate(rows)
                                if _dict(row).get("id") == target.id), None)
            if focal_index is not None:
                # Preserve nearby context rather than only the beginning of a
                # long thread. Leave room for the focal row (deduplicated).
                start = max(0, focal_index - MAX_THREAD_POSTS // 2)
                start = min(start, max(0, len(rows) - MAX_THREAD_POSTS - 1))
                window = rows[start:start + MAX_THREAD_POSTS + 1]
            else:
                window = rows[:MAX_THREAD_POSTS]
            output["thread"] = _project_rows(window, count=MAX_THREAD_POSTS, seen=seen)
            output["thread_focal_index"] = focal_index
            output["thread_status"] = "bounded_sample" if isinstance(raw.get("thread"), list) else "unavailable"
        if scope == "conversation":
            output["replies"] = _project_rows(raw.get("replies"), count=MAX_REPLIES, seen=seen)
            output["replies_status"] = "bounded_sample" if isinstance(raw.get("replies"), list) else "unavailable"
            output["has_more_replies"] = bool(
                _dict(raw.get("cursor")).get("bottom")
                or len(_list(raw.get("replies"))) > len(output["replies"])
            )
        return output

    async def _oembed(self, client, target, scope):
        query = urlencode({"url": target.url, "omit_script": "true", "hide_thread": "true"})
        async with asyncio.timeout(min(2.5, max(0.01, client.remaining() - 0.2))):
            raw = await _get_json(client, f"https://publish.x.com/oembed?{query}", OEMBED_HOSTS)
        try:
            canonical = self.match(public_url(raw.get("url")))
        except LocalToolError:
            canonical = None
        if not canonical or canonical.id != target.id or not isinstance(raw.get("html"), str):
            raise LocalToolError("invalid_web_response")
        parser = _EmbedText()
        parser.feed(raw["html"])
        parser.close()
        body = "".join(parser.parts).strip()[:3000]
        if not body:
            raise LocalToolError("empty_page")
        return {
            "url": canonical.url, "text": body, "source": "x_oembed", "scope": scope,
            "post": {"id": target.id, "url": canonical.url, "text": body,
                     "author": {"name": _string(raw.get("author_name"), 120)},
                     "media_status": "unknown", "quote_status": "unknown"},
            "context_status": "post_only", "untrusted": True,
        }

    async def _resolve(self, client, target, scope):
        # No repeated requests for explicit deleted/private/tombstone results.
        for candidate in dict.fromkeys((scope, "post")):
            try:
                result = await self._fx(client, target, candidate)
                if candidate != scope:
                    result.update(scope=scope, context_status="post_only")
                return result
            except WebHTTPError as exc:
                if exc.status in (404, 410) and candidate == "post":
                    raise LocalToolError("post_unavailable") from exc
            except LocalToolError as exc:
                if exc.code == "post_unavailable":
                    raise
            except TimeoutError:
                pass
        try:
            return await self._oembed(client, target, scope)
        except (WebHTTPError, TimeoutError) as exc:
            if isinstance(exc, WebHTTPError) and exc.status in (404, 410):
                raise LocalToolError("post_unavailable") from exc
            raise LocalToolError("url_fetch_failed") from exc

    async def read(self, client: PublicWebClient, target: XPostTarget, *, scope: str,
                   media_support: ToolMediaSupport | None, media_budget: WebMediaBudget):
        result = await self._resolve(client, target, scope)
        support = media_support or ToolMediaSupport()
        parts = []
        post = result["post"]
        # Focal and quoted media get priority, followed by thread/reply image
        # evidence inside the same hard per-turn budget.
        posts = [post]
        if isinstance(post.get("quote"), dict):
            posts.append(post["quote"])
        posts.extend(result.get("thread", []))
        posts.extend(result.get("replies", []))
        for item in posts:
            for media in item.get("media", []):
                block = await self._deliver_media(client, media, support, media_budget)
                if block is not None:
                    # The structural label is sent immediately before its media.
                    parts.extend((
                        {"type": "input_text", "text": json.dumps({
                            "post_id": item["id"], "media_url": media["url"],
                            "delivery": media["delivery"],
                        }, ensure_ascii=False)},
                        block,
                    ))
        if parts:
            return LocalMediaOutput(result, tuple(parts))
        return result

    async def _deliver_media(self, client, item, support, budget):
        if not support.images and not support.video:
            item["delivery"] = "unsupported_provider"
            return None
        duration = item.get("duration")
        if (
            support.video and item.get("video_url") and type(duration) in (int, float)
            and math.isfinite(duration) and 0 < duration <= MAX_VIDEO_SECONDS
        ):
            try:
                block = await budget.fetch(client, item["video_url"], kind="video", allowed_hosts=VIDEO_HOSTS)
                block["_hina_video_limit"] = min(MAX_VIDEO_SECONDS, math.ceil(duration))
                item["delivery"] = "native_video"
                return block
            except LocalToolError as exc:
                item["video_error"] = exc.code
        if support.images:
            is_photo = item["kind"] == "photo"
            url = item["url"] if is_photo else item.get("thumbnail_url") or (
                item["url"] if _media_url(item["url"], IMAGE_HOSTS) else ""
            )
            if url:
                try:
                    block = await budget.fetch(client, url, kind="image", allowed_hosts=IMAGE_HOSTS)
                    item["delivery"] = "native_image" if is_photo else "thumbnail_only"
                    return block
                except LocalToolError as exc:
                    item["media_error"] = exc.code
        return None
