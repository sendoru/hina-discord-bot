import asyncio
import shutil
import subprocess
from io import BytesIO
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from hina_bot.discord.animated_visual import AnimationError, image_frames, video_frames
from hina_bot.discord.vision import (
    VisionFetchCache,
    VisionLimits,
    VisualContextRef,
    collect_visual_inputs,
    message_has_visual,
)

VIDEO = "https://images-ext-1.discordapp.net/external/test/video.mp4"
PREVIEW = "https://images-ext-1.discordapp.net/external/test/thumb.png"


def animation(fmt="GIF", durations=(100, 300, 600)):
    frames = [Image.new("RGB", (32, 24), color) for color in ("black", "red", "blue")]
    output = BytesIO()
    frames[0].save(
        output, fmt, save_all=True, append_images=frames[1:], duration=list(durations),
        loop=0, lossless=True,
    )
    return output.getvalue()


def gifv(video_url=VIDEO):
    return NS(
        type="gifv",
        video=NS(proxy_url=video_url, url="https://external.test/video.mp4"),
        image=None,
        thumbnail=NS(proxy_url=PREVIEW, url="https://external.test/thumb.png"),
    )


def preview():
    output = BytesIO()
    Image.new("RGB", (32, 24), "black").save(output, "PNG")
    return output.getvalue()


@pytest.mark.parametrize("fmt", ["GIF", "WEBP"])
async def test_animation_is_one_inline_chronological_image(fmt):
    data = animation(fmt)
    attachment = NS(
        content_type=f"image/{fmt.lower()}", size=len(data), filename="reaction",
        url="https://cdn.discordapp.com/attachments/1/2/reaction",
        read=AsyncMock(return_value=data),
    )
    message = NS(id=7, content="", attachments=[attachment], stickers=[])
    diagnostics = {}
    result = await collect_visual_inputs(
        message, limits=VisionLimits(attachments=1), diagnostics=diagnostics,
    )
    assert len(result) == 1
    visual = result[0]
    assert visual.animation_frame_count == 3
    assert visual.mime_type == "image/png"
    assert visual.input_url().startswith("data:image/png;base64,")
    assert visual.uri == attachment.url
    assert "3프레임" in visual.label(1)
    assert diagnostics == {"animation_sampled": 1}
    with Image.open(BytesIO(visual.data)) as sheet:
        assert sheet.getpixel((10, 10)) == (0, 0, 0)
        assert sheet.getpixel((46, 10)) == (255, 0, 0)
        assert sheet.getpixel((82, 10)) == (0, 0, 255)


def test_time_sampling_and_animation_work_limits(monkeypatch):
    output = BytesIO()
    originals = [Image.new("RGB", (16, 16), (i * 20, 0, 0)) for i in range(9)]
    originals[0].save(output, "GIF", save_all=True, append_images=originals[1:],
                      duration=[100] * 7 + [2000, 100])
    frames = image_frames(output.getvalue())
    colors = [frame.getpixel((1, 1))[0] for frame in frames]
    assert colors == sorted(set(colors))
    assert colors[0] == 0 and colors[-1] == 160
    assert len(colors) < 6  # The long seventh interval owns multiple sample times.
    monkeypatch.setattr("hina_bot.discord.animated_visual.MAX_FRAMES", 2)
    with pytest.raises(AnimationError, match="animation_work_limit"):
        image_frames(animation())


@pytest.fixture
def mp4(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg not installed")
    path = tmp_path / "test.mp4"
    raw = b"".join(
        Image.new("RGB", (32, 24), color).tobytes() * 6
        for color in ("black", "red", "blue")
    )
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "rawvideo", "-pixel_format", "rgb24",
         "-video_size", "32x24", "-framerate", "6", "-i", "pipe:0",
         "-c:v", "mpeg4", "-pix_fmt", "yuv420p", str(path)],
        input=raw, check=True, timeout=10,
    )
    return path.read_bytes()


def test_mp4_sampling_reads_later_frames(mp4):
    frames = video_frames(mp4)
    assert 2 <= len(frames) <= 6
    assert max(frames[0].getpixel((1, 1))[:3]) < 10
    assert any(frame.getpixel((1, 1))[0] > 200 for frame in frames[1:])
    assert any(frame.getpixel((1, 1))[2] > 200 for frame in frames[1:])


async def test_gifv_prefers_mp4_and_does_not_download_preview(mp4):
    item = gifv()
    message = NS(id=7, content="link", attachments=[], stickers=[], embeds=[item])
    fetch = AsyncMock(return_value=mp4)
    assert message_has_visual(message)
    visuals = await collect_visual_inputs(message, embed_downloader=fetch)
    fetch.assert_awaited_once_with(VIDEO)
    assert len(visuals) == 1
    assert visuals[0].animation_frame_count >= 2
    assert visuals[0].source == "embed"
    assert visuals[0].message_id == "7"
    assert visuals[0].input_url().startswith("data:image/png;base64,")


async def test_gifv_failed_video_falls_back_to_preview():
    fetch = AsyncMock(side_effect=[b"bad video", preview()])
    message = NS(content="link", attachments=[], stickers=[], embeds=[gifv()])
    result = await collect_visual_inputs(message, embed_downloader=fetch)
    assert [call.args[0] for call in fetch.await_args_list] == [VIDEO, PREVIEW]
    assert len(result) == 1
    assert result[0].animation_frame_count == 0
    assert result[0].data == preview()
    assert "GIF" in result[0].name
    assert result[0].animation_preview_reason == "unsupported_video"


async def test_gifv_untrusted_video_does_not_get_fetched():
    fetch = AsyncMock(return_value=preview())
    message = NS(content="link", attachments=[], stickers=[],
                 embeds=[gifv("https://example.org/video.mp4")])
    assert len(await collect_visual_inputs(message, embed_downloader=fetch)) == 1
    fetch.assert_awaited_once_with(PREVIEW)


async def test_animated_historical_cache_preserves_frame_label_and_provenance():
    ref = VisualContextRef("10", "speaker_thread", "same_speaker")
    img = NS(content_type="image/gif", size=len(animation()), filename="animated.gif",
             read=AsyncMock(return_value=animation()))
    previous = NS(id=10, content="", attachments=[img], stickers=[])
    channel = NS(id=1, fetch_message=AsyncMock(return_value=previous))
    message = NS(id=11, content="", channel=channel, attachments=[], stickers=[])
    cache = VisionFetchCache()
    first = await collect_visual_inputs(message, context_refs=[ref], cache=cache)
    second = await collect_visual_inputs(message, context_refs=[ref], cache=cache)
    assert first == second
    assert first[0].animation_frame_count == 3
    img.read.assert_awaited_once()


async def test_animation_respects_total_budget_and_invalid_gif():
    data = animation()
    item = NS(content_type="image/gif", size=len(data), filename="gif",
              read=AsyncMock(return_value=data))
    message = NS(content="", attachments=[item], stickers=[])
    diagnostics = {}
    assert await collect_visual_inputs(
        message, limits=VisionLimits(max_image_bytes=8, max_total_bytes=8),
        diagnostics=diagnostics,
    ) == []
    assert diagnostics
    item.read.return_value = b"GIF89a" + b"broken"
    assert await collect_visual_inputs(message) == []


async def test_gifv_missing_decoder_falls_back(mp4, monkeypatch):
    def unavailable(*args, **kwargs):
        raise AnimationError("video_decoder_unavailable")

    monkeypatch.setattr("hina_bot.discord.vision.video_frames", unavailable)
    fetch = AsyncMock(side_effect=[mp4, preview()])
    message = NS(content="link", attachments=[], stickers=[], embeds=[gifv()])
    diagnostics = {}
    visuals = await collect_visual_inputs(
        message, embed_downloader=fetch, diagnostics=diagnostics,
    )
    assert len(visuals) == 1 and visuals[0].data == preview()
    assert diagnostics == {"video_decoder_unavailable": 1}


async def test_gifv_video_only_is_a_visual_but_other_video_embeds_are_not(mp4):
    embed = gifv()
    embed.thumbnail = None
    embed.video.proxy_url = ""
    embed.video.url = VIDEO
    message = NS(content="link", attachments=[], stickers=[], embeds=[embed])
    fetch = AsyncMock(return_value=mp4)
    assert message_has_visual(message)
    assert len(await collect_visual_inputs(message, embed_downloader=fetch)) == 1
    fetch.assert_awaited_once_with(VIDEO)
    embed.type = "video"
    fetch.reset_mock()
    assert not message_has_visual(message)
    assert await collect_visual_inputs(message, embed_downloader=fetch) == []
    fetch.assert_not_awaited()


@pytest.fixture
def h264_with_audio(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg not installed")
    path = tmp_path / "audio.mp4"
    raw = b"".join(
        Image.new("RGB", (32, 24), color).tobytes() * 6
        for color in ("black", "red", "blue")
    )
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "rawvideo", "-pixel_format", "rgb24",
        "-video_size", "32x24", "-framerate", "6", "-i", "pipe:0",
        "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        "-shortest", str(path),
    ], input=raw, check=True, timeout=10)
    return path.read_bytes()


async def test_native_gifv_removes_audio_tracks_and_retains_sheet(h264_with_audio, tmp_path):
    import json

    fetch = AsyncMock(return_value=h264_with_audio)
    message = NS(id=7, content="link", attachments=[], stickers=[], embeds=[gifv()])
    result = await collect_visual_inputs(message, embed_downloader=fetch, retain_native_video=True)
    assert len(result) == 1
    visual = result[0]
    assert visual.original_mime_type == "video/mp4"
    assert visual.animation_frame_count >= 2
    assert visual.native_video_duration_seconds == 3
    assert visual.native_video_data
    path = tmp_path / "silent.mp4"
    path.write_bytes(visual.native_video_data)
    probe = await asyncio.to_thread(subprocess.check_output, [
        "ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", str(path),
    ], timeout=5)
    assert json.loads(probe)["streams"] == [{"codec_type": "video"}]
    assert len(await asyncio.to_thread(video_frames, visual.native_video_data)) >= 2
    assert visual.retained_bytes() == len(visual.data) + len(visual.native_video_data)
    budget = len(visual.data)
    limited = await collect_visual_inputs(
        message, embed_downloader=fetch, retain_native_video=True,
        limits=VisionLimits(max_total_bytes=budget, max_image_bytes=budget),
    )
    assert len(limited) == 1
    assert limited[0].native_video_reason == "native_byte_budget"
    assert not limited[0].native_video_data
    assert limited[0].retained_bytes() <= budget


async def test_native_gifv_unsupported_codec_uses_frames(mp4):
    message = NS(content="link", attachments=[], stickers=[], embeds=[gifv()])
    [visual] = await collect_visual_inputs(
        message, embed_downloader=AsyncMock(return_value=mp4), retain_native_video=True,
    )
    assert not visual.native_video_data
    assert visual.animation_frame_count >= 2
    assert visual.native_video_reason == "native_codec_unsupported"


async def test_native_historical_cache_preserves_both_formats_and_policy(h264_with_audio):
    old = NS(id=10, content="link", attachments=[], stickers=[], embeds=[gifv()])
    channel = NS(id=1, fetch_message=AsyncMock(return_value=old))
    message = NS(id=11, content="", channel=channel, attachments=[], stickers=[])
    ref = VisualContextRef("10", "reply_origin_source", "prior_explicit_reply")
    weak = VisualContextRef("10", "recent_channel_message", "passive_recent")
    fetch = AsyncMock(return_value=h264_with_audio)
    cache = VisionFetchCache()
    kwargs = {"cache": cache, "embed_downloader": fetch, "retain_native_video": True}
    first = await collect_visual_inputs(message, context_refs=[ref], **kwargs)
    second = await collect_visual_inputs(message, context_refs=[ref], **kwargs)
    assert first == second and first[0].native_video_data
    assert cache.total_bytes == first[0].retained_bytes()
    fetch.assert_awaited_once()
    passive = await collect_visual_inputs(message, context_refs=[weak], **kwargs)
    assert not passive[0].native_video_data
    assert cache.total_bytes == first[0].retained_bytes() + passive[0].retained_bytes()
