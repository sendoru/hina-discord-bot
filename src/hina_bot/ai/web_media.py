"""Request-local bounded media retrieval shared by public URL adapters."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from io import BytesIO

from PIL import Image

from hina_bot.core.image_mime import sniff_image_mime

from .local_tools import LocalToolError
from .web_fetch import MAX_BYTES, PublicWebClient

IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}
MAX_MEDIA_BYTES = 8 * MAX_BYTES
MAX_MEDIA_ITEMS = 4
MAX_MEDIA_ATTEMPTS = 6
MAX_IMAGE_BYTES = 4 * MAX_BYTES
MAX_VIDEO_BYTES = 6 * MAX_BYTES
MAX_VIDEO_SECONDS = 30
MAX_PIXELS = 32_000_000


def _validate_image(data: bytes, content_type: str):
    if sniff_image_mime(data) != content_type:
        raise LocalToolError("unsupported_media")
    try:
        with Image.open(BytesIO(data)) as image:
            if image.width * image.height > MAX_PIXELS or getattr(image, "n_frames", 1) != 1:
                raise LocalToolError("unsupported_media")
            image.verify()
    except (OSError, ValueError, Image.DecompressionBombError, SyntaxError) as exc:
        raise LocalToolError("unsupported_media") from exc


@dataclass
class WebMediaBudget:
    """One budget for all read_url calls in a model turn, not per adapter."""

    bytes_read: int = 0
    items: int = 0
    attempts: int = 0
    videos: int = 0

    async def fetch(self, client: PublicWebClient, url: str, *, kind: str,
                    allowed_hosts: frozenset[str]) -> dict:
        if (self.items >= MAX_MEDIA_ITEMS or self.attempts >= MAX_MEDIA_ATTEMPTS
                or self.bytes_read >= MAX_MEDIA_BYTES or kind == "video" and self.videos):
            raise LocalToolError("media_budget_exhausted")
        remaining = client.remaining() - 0.2
        if remaining <= 0:
            raise LocalToolError("media_budget_exhausted")
        self.attempts += 1
        before = client.bytes_read
        image = kind == "image"
        try:
            # A slow CDN should not make an already fetched post disappear.
            async with asyncio.timeout(min(2.5, remaining)):
                response = await client.get(
                    url, allowed_hosts=allowed_hosts,
                    max_bytes=min(MAX_MEDIA_BYTES - self.bytes_read,
                                  MAX_IMAGE_BYTES if image else MAX_VIDEO_BYTES),
                    content_types=IMAGE_TYPES if image else {"video/mp4"},
                )
                if image:
                    await asyncio.to_thread(_validate_image, response.body, response.content_type)
                elif len(response.body) < 12 or response.body[4:8] != b"ftyp":
                    raise LocalToolError("unsupported_media")
        except TimeoutError as exc:
            raise LocalToolError("media_fetch_failed") from exc
        finally:
            self.bytes_read += client.bytes_read - before
        self.items += 1
        self.videos += int(not image)
        encoded = base64.b64encode(response.body).decode("ascii")
        return {
            "type": "input_image" if image else "input_video",
            "image_url" if image else "video_url": f"data:{response.content_type};base64,{encoded}",
            **({"detail": "auto"} if image else {"_hina_video_limit": MAX_VIDEO_SECONDS}),
        }
