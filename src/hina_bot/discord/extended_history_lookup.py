"""Indexed guild search and targeted live reads sharing ChatHistoryLookup's budget."""

import asyncio
import json
import math
import re
import secrets
from urllib.parse import urlsplit

import discord
from discord.http import Route

from hina_bot.ai.local_tools import LocalToolError

HAS = ('image', 'sound', 'video', 'file', 'sticker', 'embed', 'link', 'poll', 'snapshot')
ID_FILTERS = {
    'author_user_ids': 'author_id',
    'mentioned_user_ids': 'mentions',
    'replied_to_user_ids': 'replied_to_user_id',
    'replied_to_message_ids': 'replied_to_message_id',
}
TEXT_FILTERS = ('link_hostname', 'attachment_filename', 'attachment_extension')
EXTENDED_PROPERTIES = {
    'mode': {'type': 'string', 'enum': ['indexed', 'message', 'around', 'channels']},
    'search_scope': {'type': 'string', 'enum': ['current', 'server'], 'description': 'indexed only'},
    'message_id': {'type': 'string', 'pattern': '^[0-9]{1,19}$', 'description': 'message only'},
    'around_message_id': {'type': 'string', 'pattern': '^[0-9]{1,19}$', 'description': 'around only'},
    **{key: {'type': 'array', 'items': {'type': 'string'}, 'maxItems': 5}
       for key in ID_FILTERS if key != 'author_user_ids'},
    'has': {'type': 'array', 'items': {'type': 'string', 'enum': list(HAS)}, 'maxItems': 5},
    **{key: {'type': 'string', 'maxLength': 200} for key in TEXT_FILTERS},
    'sort_by': {'type': 'string', 'enum': ['timestamp', 'relevance'], 'description': 'indexed only'},
    'sort_order': {'type': 'string', 'enum': ['asc', 'desc'], 'description': 'indexed or owner only'},
}
INDEX_KEYS = {'mode', 'search_scope', 'query', 'channel_ids', 'start_at', 'end_at',
              'before_message_id', 'include_before_reset', *ID_FILTERS, *TEXT_FILTERS,
              'has', 'sort_by', 'sort_order', 'cursor'}
TARGET_KEYS = {
    'message': {'mode', 'message_id', 'channel_ids', 'include_before_reset'},
    'around': {'mode', 'around_message_id', 'channel_ids', 'include_before_reset'},
}
DIRECTORY_KEYS = {'mode', 'query'}
PAGE_SIZE = 12
MAX_OFFSET = 9975
MAX_CHANNELS = 500  # Discord API limit; never send an unscoped guild request.


def _snowflake(value):
    if type(value) is int and 0 < value < 2**63:
        return value
    if isinstance(value, str) and len(value) <= 19 and value.isascii() and value.isdecimal():
        number = int(value)
        if 0 < number < 2**63:
            return number
    return None


def _text(value, limit=200):
    if not isinstance(value, str) or len(value) > limit:
        raise LocalToolError('invalid_arguments')
    return value.strip()


def _include(arguments):
    value = arguments.get('include_before_reset', False)
    if type(value) is not bool:
        raise LocalToolError('invalid_arguments')
    return value


def _bounds(lookup, args):
    if any(key in args and args[key] is None for key in ('start_at', 'end_at')):
        raise LocalToolError('invalid_arguments')
    cutoff = lookup.store.latest_conversation_reset_cutoff()
    lower = 0 if _include(args) else cutoff
    upper = lookup.message.id
    start = lookup._timestamp(args.get('start_at'))
    end = lookup._timestamp(args.get('end_at'))
    if start is not None and end is not None and start >= end:
        raise LocalToolError('invalid_arguments')
    if start is not None:
        lower = max(lower, discord.utils.time_snowflake(start) - 1)
    if end is not None:
        upper = min(upper, discord.utils.time_snowflake(end))
    if 'before_message_id' in args:
        upper = min(upper, lookup._ids([args['before_message_id']])[0])
    return cutoff, max(0, lower), max(0, upper)


def _public(lookup, channel):
    guild = lookup.message.guild
    if guild is None or getattr(getattr(channel, 'guild', None), 'id', None) != guild.id:
        return False
    if not isinstance(channel, (discord.TextChannel, discord.Thread)):
        return False
    if isinstance(channel, discord.Thread) and channel.type == discord.ChannelType.private_thread:
        return False
    role = getattr(guild, 'default_role', None)
    if role is None or channel.is_nsfw():
        return False
    perms = channel.permissions_for(role)
    return perms.view_channel is True and perms.read_message_history is True


async def _check(lookup, channel, *, public=False):
    visibility = lookup._visibility(channel)
    # New cross-channel reads cannot disclose private/age-restricted material into
    # another channel. Existing legacy explicit history contract is unchanged.
    if (public or channel.id != lookup.message.channel.id) and not _public(lookup, channel):
        raise LocalToolError('permission_denied')
    await lookup._verify_private_thread_access(channel)
    return visibility


def _public_candidates(lookup):
    guild = lookup.message.guild
    if guild is None:
        raise LocalToolError('unsupported_scope')
    candidates = {}
    for channel in (*getattr(guild, 'text_channels', ()), *getattr(guild, 'threads', ())):
        if not _public(lookup, channel):
            continue
        try:
            lookup._visibility(channel)
        except LocalToolError:
            continue
        candidates[channel.id] = channel
    return [candidates[key] for key in sorted(candidates)]


async def _selected_channels(lookup, args):
    scope = args.get('search_scope', 'current')
    ids = args.get('channel_ids')
    if scope not in ('current', 'server') or (scope == 'server' and ids is not None):
        raise LocalToolError('invalid_arguments')
    if 'channel_ids' in args and ids is None:
        raise LocalToolError('invalid_arguments')
    if scope == 'server':
        # Cache may omit archived threads; mark results partial rather than claim
        # that this is an exhaustive directory. Do not silently drop >500 channels.
        channels = _public_candidates(lookup)
        if len(channels) > MAX_CHANNELS:
            raise LocalToolError('scope_too_large')
    else:
        channels = await lookup._channels(lookup._ids(ids) or (lookup.message.channel.id,))
    for channel in channels:
        await _check(lookup, channel, public=scope == 'server')
    return channels


def _result(lookup, *, backend, rows=(), reason, initial, lower=0, upper=None,
            include=False, more=False, cursor=None, status='partial', **extra):
    return {
        'backend': backend, 'status': status, 'messages': list(rows),
        'has_more': more, 'next_cursor': cursor, 'stop_reason': reason,
        'range': {'before_message_id': str(lookup.message.id if upper is None else upper),
                  'after_message_id': str(lower), 'include_before_reset': include,
                  'contains_before_reset': any(row['before_reset'] for row in rows),
                  'discord_messages_scanned': lookup.scanned - initial,
                  'channel_ids': list(dict.fromkeys(row['channel_id'] for row in rows))},
        **extra,
    }


class LiveReads:
    """Live messages, scoped to one invocation; only verified references are exposed."""

    def __init__(self, lookup, lower, upper):
        self.lookup = lookup
        self.lower, self.upper = lower, upper
        self.initial = lookup.scanned
        self.limit = min(lookup.MAX_SCANNED, self.initial + lookup.MAX_SCAN_PER_CALL)
        self.cache = {}

    def valid(self, channel, message, mid=None):
        return (self.lower < message.id < self.upper
                and (mid is None or message.id == mid)
                and getattr(getattr(message, 'channel', None), 'id', None) == channel.id)

    def charge(self):
        if self.lookup.scanned >= self.limit:
            raise LocalToolError('budget_exhausted')
        self.lookup.scanned += 1

    async def fetch(self, channel, mid):
        if not self.lower < mid < self.upper:
            return None
        key = (channel.id, mid)
        if key not in self.cache:
            self.charge()
            try:
                old = await channel.fetch_message(mid)
            except discord.NotFound:
                old = None
            self.cache[key] = old if old is not None and self.valid(channel, old, mid) else None
        return self.cache[key]

    def seed(self, channel, old):
        self.charge()
        if self.valid(channel, old):
            self.cache[(channel.id, old.id)] = old
            return True
        return False

    async def reply_origin(self, channel, old, visibility):
        ref = getattr(old, 'reference', None)
        ref_id = _snowflake(getattr(ref, 'message_id', None))
        ref_channel = getattr(ref, 'channel_id', None) or channel.id
        origin_id = ref_id if ref_channel == channel.id else None
        stored = None
        if old.author.id == self.lookup.bot_id:
            stored = self.lookup.store.assistant_delivery_origin(
                self.lookup._scope(channel), old.id)
            if stored:
                # A split delivery may reference an earlier sibling. Conflicting
                # explicit references are not evidence of the stored relation.
                if ref_id is None or (ref_channel == channel.id and (
                    ref_id == stored[0] or str(ref_id) in stored[2]
                )):
                    origin_id = stored[0]
                else:
                    stored = None
        if origin_id is None or origin_id >= old.id:
            return None
        origin = await self.fetch(channel, origin_id)
        if origin is None or getattr(origin, 'webhook_id', None) is not None:
            return None
        if stored and origin.author.id != stored[1]:
            return None
        if old.author.id == self.lookup.bot_id:
            if getattr(origin.author, 'bot', False) or origin.author.id == self.lookup.bot_id:
                return None
            if not self.lookup._eligible(origin, visibility, set(), {}):
                return None
        elif origin.author.id == self.lookup.bot_id and visibility == 'direct':
            if await self.reply_origin(channel, origin, visibility) is None:
                return None
        elif not self.lookup._eligible(origin, visibility, set(), {}):
            return None
        return origin

    async def eligible(self, channel, old, visibility, *, resolve_reply):
        # Strict/direct bot replies need a live verified origin even if it was
        # not in the search hit page. Other bots/webhooks remain excluded.
        origin = None
        if (old.author.id == self.lookup.bot_id and (visibility == 'direct' or resolve_reply)
                or resolve_reply and getattr(old, 'reference', None) is not None):
            origin = await self.reply_origin(channel, old, visibility)
        verified = {str(old.id): True} if origin is not None else {}
        return self.lookup._eligible(old, visibility, set(), verified), origin


def _attachments(message):
    rows = []
    for item in getattr(message, 'attachments', ())[:4]:
        mime = str(getattr(item, 'content_type', None) or '')[:80]
        duration = getattr(item, 'duration_secs', None)
        rows.append({
            'attachment_id': str(item.id), 'filename': str(item.filename)[:160],
            'content_type': mime, 'size': item.size,
            'media_kind': ('image' if mime.startswith('image/') else 'audio'
                           if mime.startswith('audio/') or mime == 'application/ogg'
                           or type(duration) in (float, int) else 'file'),
            **({'duration_seconds': float(duration)} if type(duration) in (float, int)
               and math.isfinite(duration) and 0 < duration < 86400 else {}),
        })
    return rows


def _row(lookup, channel, old, origin, cutoff, *, match, remaining):
    content = str(getattr(old, 'content', '') or '').strip()
    attachments = _attachments(old)
    role = 'assistant' if old.author.id == lookup.bot_id else 'user'
    row = {
        'role': role, 'author_user_id': str(old.author.id),
        'author_name': str(getattr(old.author, 'display_name', ''))[:100],
        'channel_id': str(channel.id), 'channel_name': str(getattr(channel, 'name', '') or '')[:100],
        'message_id': str(old.id), 'source_turn_message_id': (
            str(origin.id) if origin is not None and role == 'assistant' else None),
        'reply_to_message_id': (str(origin.id) if origin is not None and
                                getattr(getattr(old, 'reference', None), 'message_id', None)
                                == origin.id else None),
        'jump_url': f'https://discord.com/channels/{lookup.scope.guild_id or "@me"}/{channel.id}/{old.id}',
        'at': old.created_at.isoformat(), 'timestamp_basis': 'discord_message',
        'content_kind': 'discord_original', 'source': 'discord',
        'before_reset': bool(cutoff and old.id <= cutoff),
        'provenance_class': 'reference_material', 'match': match,
        'attachments': attachments,
        'has_embed': bool(getattr(old, 'embeds', ())),
        'has_sticker': bool(getattr(old, 'stickers', ())),
        'has_poll': getattr(old, 'poll', None) is not None,
    }
    # Charge additional model output against the same character budget. Never
    # expose attachment URLs, raw embeds, or binary data here.
    overhead = len(json.dumps(row, ensure_ascii=False, separators=(',', ':')))
    if overhead > remaining:
        return None, 0
    available = min(2000, remaining - overhead)
    row['content'] = content[:available]
    row['truncated'] = len(content) > available or len(getattr(old, 'attachments', ())) > 4
    return row, overhead + len(row['content'])


def _append(lookup, rows, channel, old, origin, cutoff, *, match, chars, allow_repeat=False):
    if not allow_repeat and str(old.id) in lookup.returned_ids:
        return chars, True
    if len(rows) >= lookup.MAX_ROWS:
        return chars, False
    remaining = min(lookup.MAX_CHARS_PER_CALL - chars,
                    lookup.MAX_CHARS_PER_REQUEST - lookup.returned_chars - chars)
    row, cost = _row(lookup, channel, old, origin, cutoff, match=match, remaining=remaining)
    if row is None:
        return chars, False
    rows.append(row)
    return chars + cost, True


def _commit_rows(lookup, rows, chars):
    lookup.returned_chars += chars
    lookup.returned_ids.update(row['message_id'] for row in rows)


def _index_args(lookup, args):
    if set(args) - INDEX_KEYS:
        raise LocalToolError('invalid_arguments')
    cursor = args.get('cursor')
    if cursor is not None:
        if not isinstance(cursor, str) or len(cursor) > 64:
            raise LocalToolError('invalid_cursor')
        saved = lookup.indexed_cursors.get(cursor)
        if saved is None or any(key != 'cursor' and saved['args'].get(key) != value
                                for key, value in args.items()):
            raise LocalToolError('invalid_cursor')
        return saved['args'], saved['offset'], saved['channels']
    args = dict(args, mode='indexed')
    args.pop('cursor', None)
    _text(args.get('query', ''), 200)
    for key in ID_FILTERS:
        if key in args and (args[key] is None or not lookup._ids(args[key])):
            raise LocalToolError('invalid_arguments')
    for key in TEXT_FILTERS:
        if key in args and not _text(args[key]):
            raise LocalToolError('invalid_arguments')
    if 'has' in args:
        values = args['has']
        if (type(values) is not list or not 1 <= len(values) <= 5
                or not all(isinstance(v, str) and v in HAS for v in values)
                or len(set(values)) != len(values)):
            raise LocalToolError('invalid_arguments')
    if (args.get('sort_by', 'timestamp') not in ('timestamp', 'relevance')
            or args.get('sort_order', 'desc') not in ('asc', 'desc')):
        raise LocalToolError('invalid_arguments')
    _bounds(lookup, args)
    return args, 0, None


def _params(args, channels, lower, upper, offset):
    values = [('limit', str(PAGE_SIZE)), ('offset', str(offset)),
              ('max_id', str(upper)),
              ('include_nsfw', 'false'), ('sort_by', args.get('sort_by', 'timestamp'))]
    if lower:
        values.append(('min_id', str(lower)))
    if args.get('sort_by') != 'relevance':
        values.append(('sort_order', args.get('sort_order', 'desc')))
    values.extend(('channel_id', str(channel.id)) for channel in channels)
    if args.get('query', '').strip():
        values.append(('content', args['query'].strip()))
    for key, wire in ID_FILTERS.items():
        values.extend((wire, value) for value in args.get(key, ()))
    for key in TEXT_FILTERS:
        if key in args:
            values.append((key, args[key].strip()))
    values.extend(('has', kind) for kind in args.get('has', ()))
    return values


async def _search_page(lookup, params, deadline):
    """Use discord.py's existing bot authentication and HTTP rate-limit buckets."""
    if lookup.client is None:
        raise LocalToolError('source_unavailable')
    route = Route('GET', '/guilds/{guild_id}/messages/search', guild_id=lookup.scope.guild_id)
    for attempt in range(2):
        result = await lookup.client.http.request(route, params=params)
        if not isinstance(result, dict):
            raise LocalToolError('source_unavailable')
        if result.get('code') != 110000:
            if not isinstance(result.get('messages'), list):
                raise LocalToolError('source_unavailable')
            return result
        retry = result.get('retry_after', 0)
        if type(retry) not in (int, float) or not math.isfinite(retry) or retry < 0:
            raise LocalToolError('index_not_ready')
        delay = max(0.25, retry)
        if attempt or asyncio.get_running_loop().time() + delay + 0.25 >= deadline:
            raise LocalToolError('index_not_ready')
        await asyncio.sleep(delay)
    raise LocalToolError('index_not_ready')


def _hit(group):
    if not isinstance(group, list) or not all(isinstance(item, dict) for item in group):
        raise LocalToolError('source_unavailable')
    if len(group) == 1:
        return group[0]
    # The public endpoint no longer returns context. If a provider still sends
    # context, only an unambiguous explicit hit is usable.
    hits = [item for item in group if item.get('hit') is True]
    return hits[0] if len(hits) == 1 else None


def _live_matches(args, old, hit, origin):
    if 'author_user_ids' in args and str(old.author.id) not in args['author_user_ids']:
        return False
    if args.get('query', '').strip() and hit.get('content') != getattr(old, 'content', None):
        # Discord's token matching cannot be reproduced locally. An edited hit
        # is not evidence that the current text still matches the index query.
        return False
    if 'mentioned_user_ids' in args and not set(args['mentioned_user_ids']).intersection(
        str(user.id) for user in getattr(old, 'mentions', ())
    ):
        return False
    if 'replied_to_user_ids' in args and (origin is None or str(origin.author.id)
                                        not in args['replied_to_user_ids']):
        return False
    if 'replied_to_message_ids' in args and (origin is None or str(origin.id)
                                           not in args['replied_to_message_ids'] or
            getattr(getattr(old, 'reference', None), 'message_id', None) != origin.id):
        return False
    # For indexed attachment/has/link filters, reject changed payloads rather
    # than claiming an indexed match for content that has since been edited.
    if any(key in args for key in (*TEXT_FILTERS, 'has')):
        if hit.get('content') != getattr(old, 'content', None):
            return False
        raw_attachments = hit.get('attachments', [])
        if not isinstance(raw_attachments, list):
            return False
        indexed = [(str(a.get('id')), a.get('filename')) for a in raw_attachments
                   if isinstance(a, dict)]
        live = [(str(a.id), a.filename) for a in getattr(old, 'attachments', ())]
        if indexed != live:
            return False
        urls = re.findall(r'https?://[^\s<>]+', str(old.content or ''))
        embeds = getattr(old, 'embeds', ())
        urls.extend(str(e.url or '') for e in embeds)
        if 'has' in args:
            attachments = getattr(old, 'attachments', ())
            media = {str(getattr(a, 'content_type', '') or '').split('/')[0]
                     for a in attachments}
            kinds = {
                'file': bool(attachments), 'image': 'image' in media or any(
                    getattr(e, 'type', '') in ('image', 'gifv') or
                    bool(getattr(getattr(e, 'image', None), 'url', None)) for e in embeds),
                'sound': 'audio' in media or any(getattr(a, 'duration_secs', None) is not None
                                                 for a in attachments),
                'video': 'video' in media or any(getattr(e, 'type', '') in ('video', 'gifv')
                                                for e in embeds),
                'embed': bool(embeds), 'link': bool(urls),
                'sticker': bool(getattr(old, 'stickers', ())),
                'poll': getattr(old, 'poll', None) is not None,
                'snapshot': bool(getattr(old, 'message_snapshots', ())),
            }
            if not all(kinds[kind] for kind in args['has']):
                return False
        # Use an actual live link or embed URL, not an arbitrary string suffix.
        if 'link_hostname' in args:
            hostname = args['link_hostname'].strip().casefold()
            found = False
            for url in urls:
                try:
                    parsed = urlsplit(url.strip('<>()[]{}.,!?'))
                    found |= parsed.scheme in ('https', 'http') and parsed.hostname == hostname
                except ValueError:
                    continue
            if not found:
                return False
    return True


async def _indexed(lookup, args, deadline):
    if lookup.scope.guild_id is None:
        raise LocalToolError('unsupported_scope')
    initial = lookup.scanned
    args, offset, saved_channels = _index_args(lookup, args)
    channels = await _selected_channels(lookup, args)
    channel_ids = tuple(channel.id for channel in channels)
    if saved_channels is not None and channel_ids != saved_channels:
        raise LocalToolError('invalid_cursor')
    cutoff, lower, upper = _bounds(lookup, args)
    base = {'backend': 'discord_index', 'initial': initial, 'lower': lower, 'upper': upper,
            'include': _include(args)}
    if not channels or upper <= lower + 1:
        return _result(lookup, reason='no_searchable_range', **base)
    selected = {channel.id: channel for channel in channels}
    visibility = {channel.id: await _check(lookup, channel) for channel in channels}
    result = await _search_page(lookup, _params(args, channels, lower, upper, offset), deadline)
    groups = result['messages']
    if len(groups) > PAGE_SIZE:
        raise LocalToolError('source_unavailable')
    reads = LiveReads(lookup, lower, upper)
    rows, chars, consumed, seen = [], 0, 0, set()
    for group in groups:
        reads.charge()  # Search candidates count too, even when not disclosed.
        hit = _hit(group)
        if hit is None:
            consumed += 1
            continue
        cid, mid = _snowflake(hit.get('channel_id')), _snowflake(hit.get('id'))
        if cid not in selected or mid is None or mid in seen:
            consumed += 1
            continue
        if str(mid) in lookup.returned_ids:
            consumed += 1
            continue
        seen.add(mid)
        channel = selected[cid]
        old = await reads.fetch(channel, mid)
        if old is not None:
            eligible, origin = await reads.eligible(channel, old, visibility[cid], resolve_reply=True)
            if eligible and _live_matches(args, old, hit, origin):
                chars, accepted = _append(lookup, rows, channel, old, origin, cutoff,
                                          match=True, chars=chars)
                if not accepted:
                    break
        consumed += 1
    # A shortened page is not proof of exhaustion. Advance by the requested
    # page width, except when output caps interrupted processing this page.
    next_offset = offset + (PAGE_SIZE if consumed == len(groups) else consumed)
    total = result.get('total_results')  # Internal paging hint only; never disclose.
    more = (consumed < len(groups) or len(groups) == PAGE_SIZE
            or type(total) is int and total > next_offset
            or result.get('doing_deep_historical_index') is True)
    more = bool(more and offset < next_offset <= MAX_OFFSET)
    cursor = None
    if more:
        cursor = secrets.token_urlsafe(18)
    for channel in channels:
        if await _check(lookup, channel) != visibility[channel.id]:
            raise LocalToolError('permission_denied')
    await _check(lookup, lookup.message.channel)
    if cursor:
        lookup.indexed_cursors[cursor] = {'args': args, 'offset': next_offset,
                                          'channels': channel_ids}
    _commit_rows(lookup, rows, chars)
    return _result(lookup, rows=rows, more=more, cursor=cursor,
                   reason='index_page_limit' if more else 'index_page_end',
                   search_scope=args.get('search_scope', 'current'), **base)


async def _targeted(lookup, args, mode):
    key = 'message_id' if mode == 'message' else 'around_message_id'
    if set(args) - TARGET_KEYS[mode] or key not in args:
        raise LocalToolError('invalid_arguments')
    mid = lookup._ids([args[key]])[0]
    channels = await _selected_channels(lookup, args)
    if len(channels) != 1:
        raise LocalToolError('invalid_arguments')
    channel = channels[0]
    visibility = await _check(lookup, channel)
    cutoff, lower, upper = _bounds(lookup, args)
    reads = LiveReads(lookup, lower, upper)
    anchor = await reads.fetch(channel, mid)
    if anchor is None:
        raise LocalToolError('message_unavailable')
    allowed, origin = await reads.eligible(channel, anchor, visibility, resolve_reply=True)
    if not allowed:
        raise LocalToolError('message_unavailable')
    rows, chars = [], 0
    chars, accepted = _append(lookup, rows, channel, anchor, origin, cutoff,
                              match=True, chars=chars, allow_repeat=True)
    if not accepted:
        raise LocalToolError('budget_exhausted')
    if mode == 'around':
        neighbors = []
        async for old in channel.history(limit=11, around=discord.Object(id=mid)):
            if reads.seed(channel, old) and old.id != mid:
                neighbors.append(old)
        for old in sorted(neighbors, key=lambda old: (abs(old.id - mid), old.id)):
            allowed, origin = await reads.eligible(channel, old, visibility, resolve_reply=True)
            if allowed:
                chars, accepted = _append(lookup, rows, channel, old, origin, cutoff,
                                          match=False, chars=chars)
                if not accepted:
                    break
    if await _check(lookup, channel) != visibility:
        raise LocalToolError('permission_denied')
    await _check(lookup, lookup.message.channel)
    _commit_rows(lookup, rows, chars)
    rows.sort(key=lambda row: int(row['message_id']))
    return _result(lookup, backend=mode, rows=rows, initial=reads.initial,
                   reason='bounded_window' if mode == 'around' else 'message_verified',
                   lower=lower, upper=upper, include=_include(args),
                   status='ok' if mode == 'message' and not rows[0]['truncated'] else 'partial')


async def _directory(lookup, args):
    if set(args) - DIRECTORY_KEYS:
        raise LocalToolError('invalid_arguments')
    query = _text(args.get('query', '')).casefold()
    rows, chars = [], 0
    for channel in _public_candidates(lookup):
        name = str(channel.name)[:100]
        category = str(getattr(getattr(channel, 'category', None), 'name', '') or '')[:100]
        if query and query not in (name + ' ' + category).casefold():
            continue
        row = {'channel_id': str(channel.id), 'name': name, 'category': category,
               'type': str(channel.type)}
        n = len(json.dumps(row, ensure_ascii=False))
        if len(rows) >= lookup.MAX_ROWS or chars + n > min(
            lookup.MAX_CHARS_PER_CALL, lookup.MAX_CHARS_PER_REQUEST - lookup.returned_chars
        ):
            break
        await _check(lookup, channel, public=True)
        rows.append((channel, row))
        chars += n
    for channel, _ in rows:
        await _check(lookup, channel, public=True)
    await _check(lookup, lookup.message.channel)
    lookup.returned_chars += chars
    return _result(lookup, backend='channels', reason='bounded_cached_directory',
                   initial=lookup.scanned, channels=[row for _, row in rows])


async def lookup_extended(lookup, args):
    mode = args.get('mode', 'indexed')
    deadline = asyncio.get_running_loop().time() + min(5, 10 - lookup.elapsed)
    # Timeout covers validation, retries, Discord reads and final permission checks.
    try:
        async with asyncio.timeout_at(deadline):
            await _check(lookup, lookup.message.channel)
            if mode == 'indexed':
                return await _indexed(lookup, args, deadline)
            if mode in ('message', 'around'):
                return await _targeted(lookup, args, mode)
            if mode == 'channels':
                return await _directory(lookup, args)
            raise LocalToolError('invalid_arguments')
    except (discord.Forbidden, discord.NotFound):
        raise LocalToolError('permission_denied') from None
    except (discord.HTTPException, TimeoutError):
        raise LocalToolError('source_unavailable') from None
