"""Explicit, request-local retrieval of original Discord attachment media."""

import asyncio
import base64
import math
import time
from io import BytesIO
from urllib.parse import urlsplit

import discord
import httpx
from PIL import Image

from hina_bot.ai.local_tools import (
    HISTORY_MEDIA_TOOL_NAME,
    LocalMediaOutput,
    LocalToolError,
    LocalToolSpec,
)
from hina_bot.ai.prompts import load_prompt
from hina_bot.core.audio_mime import sniff_audio_mime
from hina_bot.core.image_mime import sniff_image_mime

from .audio import _audio_duration
from .extended_history_lookup import LiveReads, _check, _include
from .history_count_tool import mark_history_reference
from .owner_history_original import owner_original_channel, valid_owner_original
from .vision import MAX_DECODE_PIXELS

MEDIA_TOOL = LocalToolSpec(
    HISTORY_MEDIA_TOOL_NAME,
    load_prompt('history_media_tool.md', section='integration').strip(),
    {
        'type': 'object',
        'properties': {
            'channel_id': {'type': 'string', 'pattern': '^[0-9]{1,19}$'},
            'message_id': {'type': 'string', 'pattern': '^[0-9]{1,19}$'},
            'attachment_ids': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': 3},
            'include_before_reset': {'type': 'boolean'},
        },
        'required': ['message_id', 'attachment_ids'],
        'additionalProperties': False,
    },
)

MIB = 1024 * 1024
IMAGE_TYPES = {'image/png', 'image/jpeg', 'image/webp'}
AUDIO_TYPES = {'audio/wav', 'audio/mpeg', 'audio/ogg', 'audio/flac'}
AUDIO_ALIASES = {'audio/mp3': 'audio/mpeg', 'audio/x-wav': 'audio/wav',
                 'application/ogg': 'audio/ogg', 'audio/opus': 'audio/ogg'}


def _mime(attachment):
    value = str(getattr(attachment, 'content_type', '') or '').split(';', 1)[0].lower()
    return AUDIO_ALIASES.get(value, value)


def _signature(attachment):
    return (attachment.id, attachment.size, _mime(attachment), attachment.filename)


def _validated_image(data, mime):
    if sniff_image_mime(data) != mime:
        raise LocalToolError('unsupported_media')
    try:
        with Image.open(BytesIO(data)) as image:
            if image.width * image.height > MAX_DECODE_PIXELS or getattr(image, 'n_frames', 1) != 1:
                raise LocalToolError('unsupported_media')
            image.verify()
    except (OSError, ValueError, Image.DecompressionBombError):
        raise LocalToolError('unsupported_media') from None


def _validated_audio(data, mime, attachment):
    if sniff_audio_mime(data) != mime:
        raise LocalToolError('unsupported_media')
    duration = _audio_duration(data, mime)
    declared = getattr(attachment, 'duration_secs', None)
    if duration is None or not math.isfinite(duration) or duration <= 0:
        raise LocalToolError('unsupported_media')
    if type(declared) in (int, float):
        if not math.isfinite(declared) or declared <= 0:
            raise LocalToolError('unsupported_media')
        duration = max(duration, declared)
    # Round upward; the provider also receives a playback clip cap so malformed
    # container metadata cannot increase requested audio processing duration.
    return math.ceil(duration)


class HistoryMediaLookup:
    """No URLs, bytes or authorization decisions survive the active request."""

    def __init__(self, lookup, history, *, confirmed_ids=()):
        self.lookup = lookup
        self.history = history
        self.confirmed_ids = {str(mid) for mid in confirmed_ids}
        self.calls = self.images = self.audio_seconds = self.reserved_bytes = self.downloaded_bytes = 0
        self.elapsed = 0.0
        self.seen = set()
        lookup.MAX_SCANNED = lookup.MAX_SCAN_PER_CALL = 32

    def _limit(self, key, absolute):
        return max(0, min(absolute, int(getattr(self.lookup.settings, key, absolute))))

    def unavailable(self):
        if not getattr(self.lookup.settings, 'history_media_tool_enabled', False):
            return 'tool_disabled'
        if getattr(self.lookup.settings, 'provider', '') != 'gemini':
            return 'unsupported_provider'
        if (self.calls >= self._limit('history_media_max_calls', 2)
                or self.reserved_bytes >= self._limit('history_media_max_total_mb', 12) * MIB
                or self.elapsed >= self._limit('history_media_timeout_seconds', 15)
                or self.lookup.scanned >= 32):
            return 'budget_exhausted'
        return None

    async def _download(self, channel_id, attachment, size):
        # Use only the live Discord attachment's original CDN URL. Never follow
        # arbitrary model URLs, proxy URLs, redirects, or cached deleted media.
        try:
            url = urlsplit(str(attachment.url))
            if (url.scheme != 'https' or url.hostname != 'cdn.discordapp.com'
                    or url.port not in (None, 443) or url.username or url.password
                    or not url.path.startswith(f'/attachments/{channel_id}/{attachment.id}/')):
                raise LocalToolError('unsupported_media')
        except ValueError:
            raise LocalToolError('unsupported_media') from None
        body = bytearray()
        async with (
            httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client,
            client.stream('GET', attachment.url, headers={'Accept-Encoding': 'identity'}) as response,
        ):
            response.raise_for_status()
            length = response.headers.get('content-length')
            if (response.headers.get('content-encoding', 'identity') != 'identity'
                    or length is not None and (not length.isdecimal() or int(length) != size)):
                raise LocalToolError('media_unavailable')
            async for chunk in response.aiter_raw(chunk_size=65536):
                if len(body) + len(chunk) > size:
                    raise LocalToolError('budget_exhausted')
                self.downloaded_bytes += len(chunk)
                body.extend(chunk)
        if len(body) != size:
            raise LocalToolError('media_unavailable')
        return bytes(body)

    async def __call__(self, args):
        started = time.perf_counter()
        downloaded_before = self.downloaded_bytes
        image_before, audio_before = self.images, self.audio_seconds
        status = 'error'
        error_code = ''
        try:
            unavailable = self.unavailable()
            if unavailable:
                raise LocalToolError(unavailable)
            self.calls += 1
            async with asyncio.timeout(
                max(0.01, self._limit('history_media_timeout_seconds', 15) - self.elapsed),
            ):
                result = await self._read(args)
            status = 'ok'
            return result
        except LocalToolError as exc:
            error_code = exc.code
            raise
        except (discord.Forbidden, discord.NotFound):
            error_code = 'permission_denied'
            raise LocalToolError(error_code) from None
        except (discord.HTTPException, httpx.HTTPError, OSError, TimeoutError):
            error_code = 'media_unavailable'
            raise LocalToolError(error_code) from None
        finally:
            elapsed = time.perf_counter() - started
            self.elapsed += elapsed
            if self.lookup.events is not None:
                self.lookup.events.emit(
                    'history.media', status=status, calls=self.calls,
                    error_code=error_code or None,
                    image_count=self.images - image_before,
                    audio_seconds=self.audio_seconds - audio_before,
                    download_bytes=self.downloaded_bytes - downloaded_before,
                    elapsed_ms=round(elapsed * 1000),
                )

    async def _read(self, args):
        lookup = self.lookup
        if (not isinstance(args, dict) or set(args) - set(MEDIA_TOOL.parameters['properties'])
                or not {'message_id', 'attachment_ids'} <= set(args)):
            raise LocalToolError('invalid_arguments')
        mid = lookup._ids([args['message_id']])[0]
        source = self.history.owner_locators.get(str(mid))
        owner_source = source if (source is not None and source.guild_id is not None
                                  and lookup.scope.guild_id is None) else None
        cid = (lookup._ids([args['channel_id']])[0] if 'channel_id' in args else
               owner_source.channel_id if owner_source else lookup.message.channel.id)
        ids = lookup._ids(args['attachment_ids'])
        if not ids or len(ids) > 3:
            raise LocalToolError('invalid_arguments')
        if str(mid) not in (self.confirmed_ids | self.history.confirmed_ids):
            raise LocalToolError('unconfirmed_message')
        cutoff = lookup.store.latest_conversation_reset_cutoff()
        lower = 0 if _include(args) else cutoff
        if not lower < mid < lookup.message.id:
            raise LocalToolError('message_unavailable')
        current_visibility = await _check(lookup, lookup.message.channel)
        if owner_source:
            if cid != owner_source.channel_id or _include(args):
                raise LocalToolError('invalid_arguments')
            channel = await owner_original_channel(lookup, owner_source, mid)
            visibility = None
        else:
            channel = (await lookup._channels([cid]))[0]
            visibility = await _check(lookup, channel)
        reads = LiveReads(lookup, lower, lookup.message.id)
        old = await reads.fetch(channel, mid)
        if owner_source:
            eligible = valid_owner_original(old, owner_source, mid)
        else:
            eligible = old is not None and (await reads.eligible(
                channel, old, visibility, resolve_reply=False,
            ))[0]
        if not eligible:
            raise LocalToolError('message_unavailable')
        items = {attachment.id: attachment for attachment in getattr(old, 'attachments', ())}
        if not set(ids) <= items.keys():
            raise LocalToolError('media_unavailable')
        parts, metadata = [], []
        for aid in ids:
            attachment = items[aid]
            key = (cid, mid, aid)
            if key in self.seen:
                raise LocalToolError('duplicate_media')
            mime = _mime(attachment)
            image = mime in IMAGE_TYPES
            if not image and mime not in AUDIO_TYPES:
                raise LocalToolError('unsupported_media')
            size = attachment.size
            if (type(size) is not int or not 0 < size <= (5 if image else 12) * MIB
                    or size + self.reserved_bytes > self._limit('history_media_max_total_mb', 12) * MIB
                    or image and self.images >= self._limit('history_media_max_images', 3)
                    or not image and self.audio_seconds >= self._limit('history_media_max_audio_seconds', 300)):
                raise LocalToolError('budget_exhausted')
            declared = getattr(attachment, 'duration_secs', None)
            if (not image and type(declared) in (int, float)
                    and declared + self.audio_seconds > self._limit('history_media_max_audio_seconds', 300)):
                raise LocalToolError('budget_exhausted')
            self.seen.add(key)
            self.reserved_bytes += size
            data = await self._download(cid, attachment, size)
            if len(data) != size:
                raise LocalToolError('media_unavailable')
            duration = None
            if image:
                await asyncio.to_thread(_validated_image, data, mime)
                self.images += 1
            else:
                duration = await asyncio.to_thread(_validated_audio, data, mime, attachment)
                if duration + self.audio_seconds > self._limit('history_media_max_audio_seconds', 300):
                    raise LocalToolError('budget_exhausted')
                self.audio_seconds += duration
            info = {
                'channel_id': str(cid), 'message_id': str(mid), 'attachment_id': str(aid),
                'author_user_id': str(old.author.id), 'at': old.created_at.isoformat(),
                'filename': str(attachment.filename)[:160], 'mime_type': mime,
                'media_kind': 'image' if image else 'audio',
                'provenance_class': 'reference_material',
                **({'duration_seconds': duration} if duration is not None else {}),
            }
            encoded = base64.b64encode(data).decode('ascii')
            block_type, url_key = ('input_image', 'image_url') if image else ('input_audio', 'audio_url')
            parts.append({'type': block_type, url_key: f'data:{mime};base64,{encoded}',
                          **({'_hina_audio_limit': duration} if duration is not None else {})})
            metadata.append(info)
        # Refetch after download (including verified direct reply origins). A
        # deletion, edit removing the attachment or permission change fails closed.
        fresh_reads = LiveReads(lookup, lower, lookup.message.id)
        fresh = await fresh_reads.fetch(channel, mid)
        if owner_source:
            valid = valid_owner_original(fresh, owner_source, mid)
        else:
            valid = fresh is not None and fresh.author.id == old.author.id and (
                await fresh_reads.eligible(channel, fresh, visibility, resolve_reply=False)
            )[0]
        if not valid:
            raise LocalToolError('message_unavailable')
        fresh_items = {attachment.id: attachment for attachment in getattr(fresh, 'attachments', ())}
        if any(aid not in fresh_items or _signature(fresh_items[aid]) != _signature(items[aid]) for aid in ids):
            raise LocalToolError('media_unavailable')
        if owner_source:
            await owner_original_channel(lookup, owner_source, mid)
        elif await _check(lookup, channel) != visibility:
            raise LocalToolError('permission_denied')
        if (await _check(lookup, lookup.message.channel) != current_visibility
                or lookup.store.latest_conversation_reset_cutoff() != cutoff
                or not getattr(lookup.settings, 'history_media_tool_enabled', False)):
            raise LocalToolError('permission_denied')
        mark_history_reference(kind='media', message_id=mid, before_reset=bool(cutoff and mid <= cutoff))
        return LocalMediaOutput({'media': metadata, 'source': 'discord_original',
                                 'provenance_class': 'reference_material'}, tuple(parts))
