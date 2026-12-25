"""Bounded, local sampling of animated Discord media into one chronological image."""

from __future__ import annotations

import bisect
import json
import math
import subprocess
import tempfile
import time
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image

MAX_SAMPLES = 6
MAX_FRAME_SIDE = 384
MAX_DURATION_SECONDS = 30
MAX_FRAMES = 600
MAX_DECODE_WORK_PIXELS = 256_000_000
MAX_FRAME_PIXELS = 32_000_000
VIDEO_TIMEOUT_SECONDS = 8


class AnimationError(ValueError):
    """Content-free reason for an animation that cannot be safely sampled."""


def is_mp4(data: bytes) -> bool:
    return len(data) >= 12 and data[4:8] == b"ftyp"


def may_be_animated(data: bytes, mime: str | None) -> bool:
    # Animation flag in the extended WebP header (VP8X).
    return mime == "image/gif" or (
        mime == "image/webp" and len(data) > 20
        and data[12:16] == b"VP8X" and bool(data[20] & 0x02)
    )


def _sample_times(duration: float, count: int) -> list[float]:
    # Use the beginning and positions throughout the playback, including near
    # its end (not the container's exact EOF). This retains fades and transitions.
    return [duration * 0.95 * i / (count - 1) for i in range(count)] if count > 1 else [0.0]


def _small_frame(image: Image.Image) -> Image.Image:
    frame = image.convert("RGBA")
    frame.thumbnail((MAX_FRAME_SIDE, MAX_FRAME_SIDE), Image.Resampling.LANCZOS)
    return frame


def image_frames(data: bytes) -> list[Image.Image]:
    """Return unique time-selected, composited frames; empty for static images."""
    ends: list[float] = []
    try:
        with Image.open(BytesIO(data)) as image:
            pixels = image.width * image.height
            if pixels <= 0 or pixels > MAX_FRAME_PIXELS:
                raise AnimationError("animation_pixel_limit")
            if not getattr(image, "is_animated", False):
                return []
            # Walk at most a bounded number of frames, avoiding an unbounded
            # n_frames scan. Pillow applies GIF disposal/transparency on seek.
            elapsed = 0.0
            for index in range(MAX_FRAMES + 1):
                try:
                    image.seek(index)
                except EOFError:
                    break
                if index >= MAX_FRAMES or (index + 1) * pixels > MAX_DECODE_WORK_PIXELS:
                    raise AnimationError("animation_work_limit")
                image.load()  # WebP exposes the frame duration after decoding.
                elapsed += max(10, image.info.get("duration", 100) or 100) / 1000
                if elapsed > MAX_DURATION_SECONDS:
                    raise AnimationError("animation_duration_limit")
                ends.append(elapsed)
            if len(ends) < 2:
                return []
            if len(ends) <= MAX_SAMPLES:
                indices = list(range(len(ends)))
            else:
                indices = sorted({
                    bisect.bisect_right(ends, at)
                    for at in _sample_times(ends[-1], MAX_SAMPLES)
                } | {len(ends) - 1})
                # Include the final frame without increasing the six-frame cap.
                if len(indices) > MAX_SAMPLES:
                    indices.pop(-2)
            return [_small_frame_after_seek(image, index) for index in indices]
    except AnimationError:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise AnimationError("animation_decode_failed") from exc


def _small_frame_after_seek(image: Image.Image, index: int) -> Image.Image:
    image.seek(index)
    return _small_frame(image)


def _run(command: list[str], deadline: float) -> bytes:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise AnimationError("animation_timeout")
    try:
        return subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, check=True, timeout=remaining,
        ).stdout
    except FileNotFoundError as exc:
        raise AnimationError("video_decoder_unavailable") from exc
    except subprocess.TimeoutExpired as exc:
        raise AnimationError("animation_timeout") from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        raise AnimationError("animation_decode_failed") from exc


@dataclass(frozen=True)
class SampledVideo:
    frames: list[Image.Image]
    native_data: bytes = b""
    duration_seconds: int = 0
    native_reason: str = ""


def video_frames(data: bytes) -> list[Image.Image]:
    return video_media(data).frames


def video_media(data: bytes, *, native_budget: int = 0) -> SampledVideo:
    """Sample a short MP4 and optionally retain a bounded, silent MP4 copy."""
    if not is_mp4(data):
        raise AnimationError("unsupported_video")
    try:
        return _decode_video(data, native_budget=native_budget)
    except OSError as exc:
        raise AnimationError("animation_decode_failed") from exc


def _decode_video(data: bytes, *, native_budget: int) -> SampledVideo:
    deadline = time.monotonic() + VIDEO_TIMEOUT_SECONDS
    # Seekable file is needed for MP4s with their moov atom at the end.
    with tempfile.TemporaryDirectory(prefix="hina-video-") as directory:
        path = str(Path(directory) / "input.mp4")
        Path(path).write_bytes(data)
        # Fixed demuxer, disabled external data references, no network protocols.
        options = [
            "-v", "error", "-max_alloc", "67108864",
            "-protocol_whitelist", "file,pipe", "-f", "mov", "-enable_drefs", "0",
        ]
        probe = _run([
            "ffprobe", *options, "-threads", "1", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,duration,codec_name:format=duration",
            "-of", "json", path,
        ], deadline)
        try:
            metadata = json.loads(probe)
            stream = metadata["streams"][0]
            width, height = int(stream["width"]), int(stream["height"])
            duration_value = stream.get("duration")
            if duration_value in (None, "", "N/A"):
                duration_value = metadata["format"]["duration"]
            duration = float(duration_value)
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            raise AnimationError("animation_decode_failed") from exc
        if width <= 0 or height <= 0 or width * height > MAX_FRAME_PIXELS:
            raise AnimationError("animation_pixel_limit")
        if not math.isfinite(duration) or not 0 < duration <= MAX_DURATION_SECONDS:
            raise AnimationError("animation_duration_limit")
        frames = []
        for at in _sample_times(duration, MAX_SAMPLES):
            raw = _run([
                "ffmpeg", *options, "-threads", "1", "-ss", f"{at:.6f}", "-i", path,
                "-map", "0:v:0", "-an", "-sn", "-dn", "-frames:v", "1",
                "-filter_threads", "1", "-vf",
                (f"scale='min(iw,{MAX_FRAME_SIDE})':'min(ih,{MAX_FRAME_SIDE})'"
                 ":force_original_aspect_ratio=decrease"),
                "-c:v", "png", "-threads", "1", "-f", "image2pipe", "pipe:1",
            ], deadline)
            if not raw:
                continue
            try:
                with Image.open(BytesIO(raw)) as image:
                    frames.append(_small_frame(image))
            except (OSError, ValueError) as exc:
                raise AnimationError("animation_decode_failed") from exc
        if len(frames) < 2:
            raise AnimationError("animation_decode_failed")
        if native_budget <= 0:
            return SampledVideo(frames, native_reason="native_not_requested")
        if len(data) > native_budget:
            return SampledVideo(frames, native_reason="native_byte_budget")
        # Restrict native video to widely supported H.264 and remove every
        # other stream (including audio). No transcode or extra decode pass.
        if stream.get("codec_name") != "h264":
            return SampledVideo(frames, native_reason="native_codec_unsupported")
        output = Path(directory) / "silent.mp4"
        try:
            _run([
                "ffmpeg", *options, "-threads", "1", "-i", path,
                "-map", "0:v:0", "-an", "-sn", "-dn",
                "-map_metadata", "-1", "-map_chapters", "-1",
                "-t", str(MAX_DURATION_SECONDS), "-c:v", "copy", "-movflags", "+faststart",
                "-f", "mp4", str(output),
            ], deadline)
            if output.stat().st_size > native_budget:
                return SampledVideo(frames, native_reason="native_byte_budget")
            native = output.read_bytes()
            if not is_mp4(native):
                return SampledVideo(frames, native_reason="native_remux_failed")
            return SampledVideo(frames, native, math.ceil(duration))
        except (AnimationError, OSError):
            # A remux failure must never discard the already decoded frames.
            return SampledVideo(frames, native_reason="native_remux_failed")


def frame_sheet(frames: list[Image.Image]) -> bytes:
    """One image, read left-to-right then top-to-bottom; no extra source quota."""
    width = max(frame.width for frame in frames)
    height = max(frame.height for frame in frames)
    columns = min(3, len(frames))
    rows = math.ceil(len(frames) / columns)
    gap = 4
    sheet = Image.new("RGB", (columns * (width + gap) - gap,
                              rows * (height + gap) - gap), "#888888")
    for index, frame in enumerate(frames):
        x = (index % columns) * (width + gap) + (width - frame.width) // 2
        y = (index // columns) * (height + gap) + (height - frame.height) // 2
        sheet.paste(frame, (x, y), frame)
    output = BytesIO()
    sheet.save(output, "PNG")
    return output.getvalue()
