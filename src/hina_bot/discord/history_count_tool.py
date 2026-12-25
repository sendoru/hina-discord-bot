"""Bounded exact-as-traversed counts of live, policy-eligible Discord messages."""

import asyncio
import time
from datetime import datetime, timedelta

import discord

from hina_bot.ai.local_tools import LocalToolError, LocalToolSpec
from hina_bot.ai.prompts import load_prompt
from hina_bot.core.memory_context import CURRENT_CONTEXT_PROVENANCE

from .extended_history_lookup import LiveReads, _bounds, _check, _include, _selected_channels
from .owner_history_count import count_owner_history
from .turn_provenance import CURRENT_TURN_PROVENANCE

HISTORY_COUNT_TOOL = LocalToolSpec(
    name='count_chat_history',
    description=load_prompt('history_count_tool.md', section='integration').strip(),
    parameters={
        'type': 'object',
        'properties': {
            'mode': {'type': 'string', 'enum': ['owner', 'live']},
            'start_at': {'type': 'string'},
            'end_at': {'type': 'string'},
            'query': {'type': 'string', 'maxLength': 200},
            'author_user_ids': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': 5},
            'channel_ids': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': 5},
            'include_before_reset': {'type': 'boolean'},
            'group_by': {'type': 'string', 'enum': ['none', 'day', 'author', 'day_author', 'guild', 'channel', 'day_guild', 'day_channel']},
        },
        'required': ['start_at', 'end_at'],
        'additionalProperties': False,
    },
)


def mark_history_reference(*, kind, message_id=None, before_reset=False):
    """Count/media results must not become new personal/server memory evidence."""
    provenance = dict(CURRENT_CONTEXT_PROVENANCE.get() or {})
    history = dict(provenance.get('history_lookup') or {})
    history[kind] = True
    if message_id is not None:
        history['message_ids'] = list(dict.fromkeys([
            *history.get('message_ids', []), str(message_id),
        ]))[:36]
    history['contains_before_reset'] = bool(history.get('contains_before_reset')) or before_reset
    provenance['history_lookup'] = history
    CURRENT_CONTEXT_PROVENANCE.set(provenance)
    turn = CURRENT_TURN_PROVENANCE.get()
    if turn is not None:
        turn['history_lookup'] = history


class HistoryCountLookup:
    """Independent, small request-wide budget; never infer totals from search index hits."""

    MAX_CALLS = 2
    MAX_SCAN = 2000
    MAX_SECONDS = 15
    MAX_GROUPS = 100
    MAX_DAYS = 31

    def __init__(self, lookup):
        self.lookup = lookup
        # A separate read budget prevents aggregate scans from consuming the
        # ordinary lookup's text budget, or vice versa. LiveReads charges both
        # history traversal and explicit reply-origin reads against this cap.
        lookup.MAX_SCANNED = lookup.MAX_SCAN_PER_CALL = self.MAX_SCAN
        self.calls = 0
        self.elapsed = 0.0

    async def __call__(self, args):
        started = time.perf_counter()
        self.calls += 1
        initial = self.lookup.scanned
        try:
            if (self.calls > self.MAX_CALLS or initial >= self.MAX_SCAN
                    or self.elapsed >= self.MAX_SECONDS):
                raise LocalToolError('budget_exhausted')
            if isinstance(args, dict) and args.get('mode') == 'owner':
                result = count_owner_history(self.lookup, args, max_groups=self.MAX_GROUPS)
            else:
                result = await self._count(args)
            mark_history_reference(kind='aggregate', before_reset=result['contains_before_reset'])
            if self.lookup.events is not None:
                self.lookup.events.emit(
                    'history.count', status=result['status'], complete=result['complete'],
                    backend=result.get('backend', 'discord_live'),
                    scanned_count=self.lookup.scanned - initial,
                    elapsed_ms=round((time.perf_counter() - started) * 1000),
                )
            return result
        except LocalToolError as exc:
            if self.lookup.events is not None:
                self.lookup.events.emit('history.count', status='error', error_code=exc.code,
                                        scanned_count=self.lookup.scanned - initial)
            raise
        finally:
            self.elapsed += time.perf_counter() - started
            self.lookup.elapsed = self.elapsed

    async def _count(self, args):
        lookup = self.lookup
        if (not isinstance(args, dict) or set(args) - set(HISTORY_COUNT_TOOL.parameters['properties'])
                or not {'start_at', 'end_at'} <= set(args)
                or args.get('mode', 'live') != 'live'):
            raise LocalToolError('invalid_arguments')
        start, end = lookup._timestamp(args['start_at']), lookup._timestamp(args['end_at'])
        if start is None or end is None or not start < end <= start + timedelta(days=self.MAX_DAYS):
            raise LocalToolError('invalid_arguments')
        query = args.get('query', '')
        group_by = args.get('group_by', 'none')
        if (not isinstance(query, str) or len(query) > 200
                or group_by not in ('none', 'day', 'author', 'day_author')):
            raise LocalToolError('invalid_arguments')
        for key in ('channel_ids', 'author_user_ids'):
            if key in args and args[key] is None:
                raise LocalToolError('invalid_arguments')
        authors = lookup._ids(args.get('author_user_ids'))
        query = query.casefold()
        day_tz = datetime.fromisoformat(args['start_at']).tzinfo
        cutoff, lower, upper = _bounds(lookup, args)
        if end.microsecond % 1000:
            # Discord timestamps have millisecond precision. A sub-ms
            # exclusive end includes the entire preceding snowflake millisecond.
            upper = max(0, min(lookup.message.id, discord.utils.time_snowflake(end, high=True) + 1))
        include = _include(args)
        # Reply origins can predate the requested count interval, but still
        # must be on the allowed side of the conversation reset boundary.
        reads = LiveReads(lookup, 0 if include else cutoff, lookup.message.id)
        matched = occurrences = 0
        groups = {}
        groups_complete = True
        before_reset = False
        reason = 'range_exhausted'
        channels, visibility = [], {}
        current_visibility = None
        try:
            async with asyncio.timeout(max(0.01, self.MAX_SECONDS - self.elapsed)):
                current_visibility = await _check(lookup, lookup.message.channel)
                channels = await _selected_channels(lookup, args)
                visibility = {channel.id: await _check(lookup, channel) for channel in channels}
                for channel in channels:
                    if upper <= lower:
                        continue
                    remaining = self.MAX_SCAN - lookup.scanned
                    if remaining <= 0:
                        raise LocalToolError('budget_exhausted')
                    previous = upper
                    # No extra probe beyond the cap: reaching it is conservatively
                    # partial even if the final page happened to end exactly there.
                    async for old in channel.history(
                        limit=remaining, before=discord.Object(id=upper),
                        after=discord.Object(id=lower) if lower else None, oldest_first=False,
                    ):
                        reads.charge()
                        if not lower < old.id < previous or not reads.valid(channel, old):
                            raise LocalToolError('inconsistent_history')
                        previous = old.id
                        if not start <= old.created_at < end:
                            continue
                        if authors is not None and old.author.id not in authors:
                            continue
                        eligible, _ = await reads.eligible(
                            channel, old, visibility[channel.id], resolve_reply=False,
                        )
                        if not eligible:
                            continue
                        count = str(getattr(old, 'content', '') or '').casefold().count(query) if query else 0
                        if query and not count:
                            continue
                        matched += 1
                        occurrences += count
                        before_reset |= bool(cutoff and old.id <= cutoff)
                        if group_by != 'none':
                            key = (
                                old.created_at.astimezone(day_tz).date().isoformat()
                                if group_by in ('day', 'day_author') else '',
                                str(old.author.id) if group_by in ('author', 'day_author') else '',
                            )
                            if key not in groups and len(groups) >= self.MAX_GROUPS:
                                groups_complete = False
                            else:
                                totals = groups.setdefault(key, [0, 0])
                                totals[0] += 1
                                totals[1] += count
                    if lookup.scanned >= self.MAX_SCAN:
                        raise LocalToolError('budget_exhausted')
        except (discord.Forbidden, discord.NotFound):
            raise LocalToolError('permission_denied') from None
        except (discord.HTTPException, TimeoutError):
            reason = 'source_unavailable'
        except LocalToolError as exc:
            if exc.code not in ('budget_exhausted', 'inconsistent_history'):
                raise
            reason = exc.code
        # Never disclose even aggregate counts if authorization could have
        # changed, if validation failed partway through, or a reset intervened.
        if current_visibility is None or not visibility or len(visibility) != len(channels):
            raise LocalToolError('source_unavailable')
        try:
            async with asyncio.timeout(2):
                if (await _check(lookup, lookup.message.channel) != current_visibility
                        or lookup.store.latest_conversation_reset_cutoff() != cutoff):
                    raise LocalToolError('permission_denied')
                for channel in channels:
                    if await _check(lookup, channel) != visibility[channel.id]:
                        raise LocalToolError('permission_denied')
        except (discord.Forbidden, discord.NotFound):
            raise LocalToolError('permission_denied') from None
        except (discord.HTTPException, TimeoutError):
            raise LocalToolError('source_unavailable') from None
        reset_clipped = not include and cutoff >= discord.utils.time_snowflake(start)
        end_clipped = end > lookup.message.created_at
        complete = reason == 'range_exhausted' and not reset_clipped and not end_clipped
        if reason == 'range_exhausted' and (reset_clipped or end_clipped):
            reason = 'range_clipped'
        return {
            'status': 'ok' if complete else 'partial', 'complete': complete,
            'stop_reason': reason, 'message_count': matched,
            'occurrence_count': occurrences if query else None,
            'group_by': group_by, 'groups_complete': complete and groups_complete,
            'groups': [
                {**({'day': day} if day else {}), **({'author_user_id': author} if author else {}),
                 'message_count': counts[0], 'occurrence_count': counts[1] if query else None}
                for (day, author), counts in sorted(groups.items())
            ],
            'day_timezone': str(day_tz), 'contains_before_reset': before_reset,
            'range': {'start_at': args['start_at'], 'end_at': args['end_at'],
                      'after_message_id': str(lower), 'before_message_id': str(upper),
                      'channel_ids': [str(channel.id) for channel in channels],
                      'author_user_ids': list(map(str, authors)) if authors else None,
                      'include_before_reset': include, 'reset_clipped': reset_clipped,
                      'end_clipped': end_clipped},
            'exactness': 'live_policy_eligible_nonoverlapping_casefolded_substring',
        }
