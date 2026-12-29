import json
import wave
from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from PIL import Image

from hina_bot.ai.local_tools import (
    CURRENT_LOCAL_TOOLS,
    LocalToolCall,
    LocalToolError,
    LocalToolExecutor,
    LocalToolRegistry,
    LocalToolSpec,
)
from hina_bot.ai.prompts import load_prompt
from hina_bot.ai.request_assembly import DIALOGUE_CONTEXT_POLICY, TURN_RESPONSE_POLICY
from hina_bot.ai.runtime_llm import LLM
from hina_bot.core.config import Settings
from hina_bot.core.memory_context import CURRENT_CONTEXT_PROVENANCE
from hina_bot.core.routing import Scope
from hina_bot.core.store import Store
from hina_bot.discord.chat_history_tool import ChatHistoryLookup, register_chat_history_tool
from hina_bot.discord.chatlog_capture import set_capture_mode_override
from hina_bot.discord.history_count_tool import HistoryCountLookup
from hina_bot.discord.history_media_tool import HistoryMediaLookup
from hina_bot.discord.history_tool_contract import (
    ALL_HISTORY_TOOLS,
    CHAT_HISTORY_TOOL,
    COMMON_TOOLS,
    DM_TOOLS,
    GUILD_TOOLS,
    INTERACTION_HISTORY_TOOL,
)
from hina_bot.discord.member_directory import channel_member_tool_registry
from hina_bot.discord.turn_provenance import CURRENT_TURN_PROVENANCE
from hina_bot.tooling.conversation_reset_epochs import ensure_epoch_schema
from hina_bot.tooling.reset_conversation import _archive_debug_rows


def old(message_id, content='히나야 과거 발언', author_id=100, *, bot=False, reply_to=None):
    return NS(id=message_id, content=content,
              author=NS(id=author_id, bot=bot, display_name=f'user-{author_id}'),
              created_at=datetime.now(UTC), guild=NS(id=1), channel=NS(id=10),
              mentions=[], webhook_id=None,
              reference=NS(message_id=reply_to) if reply_to else None)


@pytest.fixture
def runtime():
    store = Store.create(':memory:')
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 10
    channel.permissions_for.return_value = NS(view_channel=True, read_message_history=True)
    author = NS(id=100, bot=False, display_name='caller')
    guild = NS(id=1, unavailable=False, me=NS(id=99), get_member=lambda _: author,
               chunked=True, members=[])
    message = NS(id=1000, author=author, guild=guild, channel=channel,
                 created_at=datetime.now(UTC))
    settings = NS(external_context_policy='full', dm_always_reply=False,
                  call_prefixes=('히나야',), always_reply_channel_ids=frozenset())
    messages = []
    calls = []

    def history(**kwargs):
        calls.append(kwargs)

        async def rows():
            before = kwargs['before'].id
            after = kwargs['after'].id if kwargs.get('after') else 0
            eligible = sorted((m for m in messages if after < m.id < before),
                              key=lambda m: m.id, reverse=True)
            for value in eligible[:kwargs['limit']]:
                yield value
        return rows()

    channel.history.side_effect = history
    tokens = (CURRENT_CONTEXT_PROVENANCE.set(None), CURRENT_TURN_PROVENANCE.set(None))
    yield NS(store=store, message=message, settings=settings, messages=messages, calls=calls,
             scope=Scope(1, 10, 100), channel=channel,
             lookup=lambda: ChatHistoryLookup(message, 99, store, settings))
    CURRENT_CONTEXT_PROVENANCE.reset(tokens[0])
    CURRENT_TURN_PROVENANCE.reset(tokens[1])
    store.close()


def reset_cutoff(runtime, cutoff=100):
    with runtime.store.db:
        ensure_epoch_schema(runtime.store.db)
        runtime.store.db.execute(
            'INSERT INTO conversation_reset_epochs(reset_at,cutoff_message_id,backup_sha256) '
            'VALUES (?,?,?)', (datetime.now(UTC).isoformat(), cutoff, 'test'),
        )


def indexed_hit(message, *, channel_id=10, **overrides):
    return [{
        'id': str(message.id), 'channel_id': str(channel_id), 'content': message.content,
        'attachments': [{'id': str(a.id), 'filename': a.filename}
                        for a in getattr(message, 'attachments', ())],
    } | overrides]


def extended_runtime(runtime, *pages):
    runtime.channel.name = 'general'
    runtime.channel.guild = runtime.message.guild
    runtime.channel.is_nsfw.return_value = False
    runtime.message.guild.default_role = NS(id=1)
    runtime.message.guild.text_channels = [runtime.channel]
    runtime.message.guild.threads = []
    runtime.message.guild.get_channel_or_thread = lambda cid: (
        runtime.channel if cid == runtime.channel.id else None)

    async def fetch(mid):
        for message in runtime.messages:
            if message.id == mid:
                return message
        raise discord.NotFound(NS(status=404, reason='Not Found'), 'missing')

    runtime.channel.fetch_message = AsyncMock(side_effect=fetch)
    request = AsyncMock(side_effect=list(pages))
    lookup = runtime.lookup()
    lookup.client = NS(http=NS(request=request))
    return lookup, request


def count_fixture(runtime):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=2)
    runtime.message.created_at = end + timedelta(days=1)
    runtime.message.id = discord.utils.time_snowflake(runtime.message.created_at)

    def add(at, content, author=100, **kwargs):
        message = old(discord.utils.time_snowflake(at), content, author, **kwargs)
        message.created_at = at
        runtime.messages.append(message)
        return message

    add(start - timedelta(seconds=1), 'match')
    add(start, 'MATCH matchmatch')
    add(start + timedelta(days=1), 'match', 200)
    add(start + timedelta(days=1, seconds=1), '', 200)
    add(end, 'match')
    return {'start_at': start.isoformat(), 'end_at': end.isoformat()}, add


@pytest.mark.asyncio
async def test_count_exact_occurrences_messages_and_groups(runtime):
    args, _ = count_fixture(runtime)
    counter = HistoryCountLookup(runtime.lookup())
    result = await counter({**args, 'query': 'match', 'group_by': 'day_author'})
    assert result['complete'] and result['groups_complete']
    assert result['message_count'] == 2 and result['occurrence_count'] == 4
    assert result['groups'] == [
        {'day': '2026-01-01', 'author_user_id': '100', 'message_count': 1, 'occurrence_count': 3},
        {'day': '2026-01-02', 'author_user_id': '200', 'message_count': 1, 'occurrence_count': 1},
    ]
    assert CURRENT_CONTEXT_PROVENANCE.get()['history_lookup']['aggregate']
    assert 'MATCH' not in json.dumps(result)
    result = await counter({**args, 'author_user_ids': ['200']})
    assert result['complete'] and result['message_count'] == 2
    assert result['occurrence_count'] is None  # attachment-only/empty messages still count
    with pytest.raises(LocalToolError, match='budget_exhausted'):
        await counter(args)


@pytest.mark.asyncio
async def test_count_budget_never_claims_full_coverage(runtime, monkeypatch):
    args, _ = count_fixture(runtime)
    monkeypatch.setattr(HistoryCountLookup, 'MAX_SCAN', 2)
    result = await HistoryCountLookup(runtime.lookup())({**args, 'query': 'match'})
    assert not result['complete'] and not result['groups_complete']
    assert result['stop_reason'] == 'budget_exhausted'
    assert result['message_count'] == 1 and result['occurrence_count'] == 1


@pytest.mark.asyncio
async def test_count_discord_failure_returns_only_partial_count(runtime):
    args, _ = count_fixture(runtime)
    original = runtime.channel.history.side_effect
    async def fail(**kwargs):
        async for message in original(**kwargs):
            yield message
            raise discord.HTTPException(NS(status=503, reason='unavailable'), 'failed')
    runtime.channel.history.side_effect = fail
    result = await HistoryCountLookup(runtime.lookup())(args)
    assert not result['complete'] and result['stop_reason'] == 'source_unavailable'
    assert result['message_count'] == 1


@pytest.mark.asyncio
async def test_count_reset_and_partial_permission_revocation(runtime):
    args, _ = count_fixture(runtime)
    reset_cutoff(runtime, runtime.messages[1].id)
    result = await HistoryCountLookup(runtime.lookup())({**args, 'query': 'match'})
    assert result['range']['reset_clipped'] and not result['complete']
    assert result['message_count'] == 1
    counter = HistoryCountLookup(runtime.lookup())
    original = runtime.channel.history.side_effect

    async def revoke(**kwargs):
        async for message in original(**kwargs):
            yield message
        runtime.channel.permissions_for.return_value = NS(
            view_channel=False, read_message_history=False)

    runtime.channel.history.side_effect = revoke
    with pytest.raises(LocalToolError, match='permission_denied'):
        await counter({**args, 'include_before_reset': True})


@pytest.mark.asyncio
async def test_count_strict_checks_live_reply_origin_outside_interval(runtime):
    args, add = count_fixture(runtime)
    runtime.settings.external_context_policy = 'bot_interactions_only'
    start = datetime.fromisoformat(args['start_at'])
    trigger = add(start - timedelta(minutes=1), '히나야 match')
    answer = add(start + timedelta(minutes=1), 'match match', 99, bot=True, reply_to=trigger.id)
    add(start + timedelta(minutes=2), 'match', 99, bot=True)
    runtime.store.add(runtime.scope, trigger.id, trigger.content, answer.content,
                      context_provenance={'assistant_message_ids': [str(answer.id)]})
    lookup, _ = extended_runtime(runtime)
    result = await HistoryCountLookup(lookup)({**args, 'query': 'match'})
    assert result['complete']
    assert result['message_count'] == 1 and result['occurrence_count'] == 2


def media_fixture(runtime, *, mime='image/png'):
    runtime.settings.history_media_tool_enabled = True
    runtime.settings.provider = 'gemini'
    buffer = BytesIO()
    if mime == 'image/png':
        Image.new('RGB', (8, 8), 'red').save(buffer, 'PNG')
    else:
        with wave.open(buffer, 'wb') as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(8000)
            stream.writeframes(b'\0' * 32000)
    data = buffer.getvalue()
    item = NS(id=45, filename='media', content_type=mime, size=len(data), duration_secs=None,
              url='https://cdn.discordapp.com/attachments/10/45/media')
    message = old(20, '')
    message.attachments = [item]
    runtime.messages.append(message)
    history, _ = extended_runtime(runtime)
    lookup = HistoryMediaLookup(runtime.lookup(), history, confirmed_ids=['20'])
    lookup._download = AsyncMock(return_value=data)
    return lookup, history, message, item, data


@pytest.mark.asyncio
async def test_media_attachment_only_discovery_and_original_lookup(runtime):
    lookup, history, message, item, data = media_fixture(runtime)
    result = await history({'has': ['image']})
    assert result['messages'][0]['message_id'] == str(message.id)
    assert result['messages'][0]['attachments'][0]['attachment_id'] == str(item.id)
    assert 'cdn.discordapp.com' not in json.dumps(result)
    lookup.confirmed_ids.clear()  # now authorized by the actual lookup result
    result = await lookup({'message_id': '20', 'attachment_ids': ['45']})
    assert result.output['media'][0]['author_user_id'] == '100'
    assert result.media[0]['type'] == 'input_image'
    assert result.media[0]['image_url'].startswith('data:image/png;base64,')
    assert 'base64' not in json.dumps(result.output)
    assert CURRENT_CONTEXT_PROVENANCE.get()['history_lookup']['media']
    runtime.channel.fetch_message.assert_awaited()  # live pre/post verification
    with pytest.raises(LocalToolError, match='duplicate_media'):
        await lookup({'message_id': '20', 'attachment_ids': ['45']})
    lookup._download.assert_awaited_once_with(10, item, len(data))


@pytest.mark.asyncio
async def test_media_audio_uses_duration_budget_and_native_block(runtime):
    lookup, _, _, _, _ = media_fixture(runtime, mime='audio/wav')
    result = await lookup({'message_id': '20', 'attachment_ids': ['45']})
    assert result.output['media'][0]['duration_seconds'] == 2
    assert result.media[0]['type'] == 'input_audio'
    assert result.media[0]['_hina_audio_limit'] == 2
    runtime.settings.history_media_max_audio_seconds = 1
    other = HistoryMediaLookup(runtime.lookup(), runtime.lookup(), confirmed_ids=['20'])
    other._download = lookup._download
    with pytest.raises(LocalToolError, match='budget_exhausted'):
        await other({'message_id': '20', 'attachment_ids': ['45']})


@pytest.mark.asyncio
async def test_media_requires_confirmation_permission_and_matching_live_attachment(runtime):
    lookup, _, message, _, _ = media_fixture(runtime)
    lookup.confirmed_ids.clear()
    with pytest.raises(LocalToolError, match='unconfirmed_message'):
        await lookup({'message_id': '20', 'attachment_ids': ['45']})
    lookup.confirmed_ids.add('20')
    runtime.channel.permissions_for.return_value = NS(view_channel=False, read_message_history=True)
    with pytest.raises(LocalToolError, match='permission_denied'):
        await lookup({'message_id': '20', 'attachment_ids': ['45']})
    lookup._download.assert_not_awaited()
    runtime.channel.permissions_for.return_value = NS(view_channel=True, read_message_history=True)
    other = HistoryMediaLookup(runtime.lookup(), runtime.lookup(), confirmed_ids=['20'])
    async def delete_attachment(*_):
        message.attachments = []
        return await lookup._download()
    other._download = delete_attachment
    with pytest.raises(LocalToolError, match='media_unavailable'):
        await other({'message_id': '20', 'attachment_ids': ['45']})


@pytest.mark.asyncio
async def test_media_rejects_external_urls_and_disabled_tool(runtime):
    lookup, _, _, item, _ = media_fixture(runtime)
    item.url = 'https://example.org/attachments/10/45/media'
    with pytest.raises(LocalToolError, match='unsupported_media'):
        await HistoryMediaLookup._download(lookup, 10, item, item.size)
    registry = LocalToolRegistry()
    runtime.settings.history_media_tool_enabled = False
    register_chat_history_tool(registry, runtime.message, 99, runtime.store, runtime.settings)
    assert 'get_message_media' not in {schema['name'] for schema in registry.schemas()}
    runtime.settings.history_media_tool_enabled = True
    registry = LocalToolRegistry()
    register_chat_history_tool(registry, runtime.message, 99, runtime.store, runtime.settings)
    assert 'get_message_media' in {schema['name'] for schema in registry.schemas()}
    result = await registry.execute(LocalToolCall('1', 'get_message_media', {}))
    assert result.is_error and result.output == {'error': 'unsupported_provider'}


@pytest.mark.asyncio
async def test_media_strict_does_not_download_ambient_attachment(runtime):
    lookup, _, message, _, _ = media_fixture(runtime)
    runtime.settings.external_context_policy = 'bot_interactions_only'
    message.author.id = 200
    with pytest.raises(LocalToolError, match='message_unavailable'):
        await lookup({'message_id': '20', 'attachment_ids': ['45']})
    lookup._download.assert_not_awaited()


@pytest.mark.asyncio
async def test_media_dm_uses_same_live_attachment_metadata(runtime):
    _, _, message, _, data = media_fixture(runtime)
    old_channel = runtime.channel
    dm = MagicMock(spec=discord.DMChannel)
    dm.id = 10
    dm.recipient = runtime.message.author
    dm.history.side_effect = old_channel.history.side_effect
    dm.fetch_message = old_channel.fetch_message
    runtime.message.guild = message.guild = None
    runtime.message.channel = dm
    history = runtime.lookup()
    found = await history({'has': ['image']})
    assert found['messages'][0]['attachments'][0]['attachment_id'] == '45'
    media = HistoryMediaLookup(runtime.lookup(), history)
    media._download = AsyncMock(return_value=data)
    result = await media({'message_id': '20', 'attachment_ids': ['45']})
    assert result.media[0]['type'] == 'input_image'
    dm.recipient = NS(id=999)
    with pytest.raises(LocalToolError, match='permission_denied'):
        await HistoryMediaLookup(runtime.lookup(), history)({'message_id': '20', 'attachment_ids': ['45']})


@pytest.mark.asyncio
async def test_indexed_search_uses_server_filter_and_live_message(runtime):
    message = old(20, 'very old match')
    runtime.messages.append(message)
    lookup, request = extended_runtime(runtime, {
        'messages': [indexed_hit(message)], 'total_results': 1,
    })
    result = await lookup({'mode': 'indexed', 'query': 'match', 'author_user_ids': ['100'],
                           'sort_by': 'relevance'})
    route = request.call_args.args[0]
    params = request.call_args.kwargs['params']
    assert route.url.endswith('/guilds/1/messages/search')
    assert ('channel_id', '10') in params and ('author_id', '100') in params
    assert ('content', 'match') in params and ('max_id', '1000') in params
    assert ('sort_by', 'relevance') in params and not any(k == 'sort_order' for k, _ in params)
    assert result['status'] == 'partial' and result['backend'] == 'discord_index'
    assert [row['message_id'] for row in result['messages']] == ['20']
    assert result['messages'][0]['jump_url'] == 'https://discord.com/channels/1/10/20'
    assert 'total_results' not in result and not runtime.calls
    runtime.channel.fetch_message.assert_awaited_once_with(20)
    assert CURRENT_CONTEXT_PROVENANCE.get()['history_lookup']['message_ids'] == ['20']


@pytest.mark.asyncio
async def test_indexed_short_page_cursor_and_scope_binding(runtime):
    first, second = old(100, 'first'), old(80, 'second')
    runtime.messages.extend([first, second])
    lookup, request = extended_runtime(runtime,
        {'messages': [indexed_hit(first)], 'total_results': 13},
        {'messages': [indexed_hit(first), indexed_hit(second)], 'total_results': 13})
    page = await lookup({'mode': 'indexed', 'query': 'x'})
    cursor = page['next_cursor']
    assert cursor and page['has_more']
    with pytest.raises(LocalToolError, match='invalid_cursor'):
        await lookup({'cursor': cursor, 'query': 'different'})
    later = await lookup({'cursor': cursor})
    assert ('offset', '12') in request.call_args.kwargs['params']
    assert [row['message_id'] for row in page['messages'] + later['messages']] == ['100', '80']


@pytest.mark.asyncio
async def test_indexed_does_not_disclose_unverified_or_edited_candidates(runtime):
    edited = old(50, 'edited')
    live = old(60, 'matching')
    runtime.messages.extend([edited, live])
    reset_cutoff(runtime, 30)
    lookup, _ = extended_runtime(runtime, {'messages': [
        indexed_hit(old(10), content='deleted before reset'), indexed_hit(old(300)),
        indexed_hit(edited, content='previous text'), indexed_hit(live, channel_id=77),
        indexed_hit(live), indexed_hit(old(1000)),
    ], 'total_results': 20000})
    result = await lookup({'mode': 'indexed', 'query': 'matching', 'include_before_reset': False})
    assert [row['message_id'] for row in result['messages']] == ['60']
    assert {call.args[0] for call in runtime.channel.fetch_message.await_args_list} == {300, 50, 60}
    assert '20000' not in json.dumps(result)


@pytest.mark.asyncio
async def test_indexed_strict_bot_reply_validates_origin_outside_search_page(runtime):
    runtime.settings.external_context_policy = 'bot_interactions_only'
    trigger = old(20, '히나야 질문')
    answer = old(30, 'answer', 99, bot=True)
    unrelated = old(40, 'secret ordinary message')
    runtime.messages.extend([trigger, answer, unrelated])
    runtime.store.add(runtime.scope, 20, trigger.content, answer.content,
                      context_provenance={'assistant_message_ids': ['30']})
    lookup, _ = extended_runtime(runtime, {'messages': [
        indexed_hit(answer), indexed_hit(unrelated)], 'total_results': 2})
    result = await lookup({'mode': 'indexed'})
    assert [row['message_id'] for row in result['messages']] == ['30']
    assert result['messages'][0]['source_turn_message_id'] == '20'
    assert result['messages'][0]['reply_to_message_id'] is None
    assert {call.args[0] for call in runtime.channel.fetch_message.await_args_list} == {20, 30, 40}


@pytest.mark.asyncio
async def test_indexed_media_metadata_without_binary_or_url(runtime):
    message = old(20, '')
    message.attachments = [NS(id=123, filename='photo.png', content_type='image/png',
                              size=100, url='https://secret.example/photo')]
    runtime.messages.append(message)
    lookup, request = extended_runtime(runtime, {'messages': [indexed_hit(message)],
                                                 'total_results': 1})
    result = await lookup({'mode': 'indexed', 'has': ['image'], 'attachment_extension': 'png'})
    assert ('has', 'image') in request.call_args.kwargs['params']
    row = result['messages'][0]
    assert row['content'] == '' and row['attachments'][0]['filename'] == 'photo.png'
    assert 'secret.example' not in json.dumps(result)


@pytest.mark.asyncio
async def test_indexed_permission_revocation_fails_before_return(runtime):
    message = old(20, 'secret')
    lookup, _ = extended_runtime(runtime, {'messages': [indexed_hit(message)]})

    async def fetch(mid):
        runtime.channel.permissions_for.return_value.view_channel = False
        return message

    runtime.channel.fetch_message.side_effect = fetch
    with pytest.raises(LocalToolError, match='permission_denied'):
        await lookup({'mode': 'indexed'})
    assert CURRENT_CONTEXT_PROVENANCE.get() is None


@pytest.mark.asyncio
async def test_indexed_index_not_ready_respects_retry_budget(runtime):
    lookup, request = extended_runtime(runtime, {'code': 110000, 'retry_after': 20})
    with pytest.raises(LocalToolError, match='index_not_ready'):
        await lookup({'mode': 'indexed'})
    request.assert_awaited_once()
    assert not runtime.calls


@pytest.mark.asyncio
async def test_extended_targeted_around_context_is_distinct_and_bounded(runtime):
    anchor, earlier = old(30, 'anchor'), old(20, 'earlier')
    reply = old(40, 'reply', 99, bot=True, reply_to=30)
    runtime.messages.extend([anchor, earlier, reply, old(1001, 'future')])
    lookup, _ = extended_runtime(runtime)

    def history(**kwargs):
        assert kwargs['around'].id == 30 and kwargs['limit'] == 11

        async def rows():
            for message in runtime.messages:
                yield message
        return rows()

    runtime.channel.history.side_effect = history
    direct = await lookup({'mode': 'message', 'message_id': '30'})
    assert direct['messages'][0]['message_id'] == '30'
    around = await lookup({'mode': 'around', 'around_message_id': '30'})
    assert [(row['message_id'], row['match']) for row in around['messages']] == [
        ('20', False), ('30', True), ('40', False)]
    assert around['messages'][-1]['reply_to_message_id'] == '30'
    assert around['messages'][-1]['source_turn_message_id'] == '30'


@pytest.mark.asyncio
async def test_extended_server_scope_and_channel_discovery_exclude_private(runtime):
    lookup, request = extended_runtime(runtime, {'messages': [], 'total_results': 9999})
    private = MagicMock(spec=discord.TextChannel)
    private.id, private.name, private.guild = 20, 'secret', runtime.message.guild
    private.is_nsfw.return_value = False
    private.permissions_for.side_effect = lambda member: NS(
        view_channel=member.id != 1, read_message_history=True)
    runtime.message.guild.text_channels.append(private)
    found = await lookup({'mode': 'channels', 'query': ''})
    assert [row['channel_id'] for row in found['channels']] == ['10']
    assert 'secret' not in json.dumps(found)
    await lookup({'mode': 'indexed', 'search_scope': 'server'})
    assert [value for key, value in request.call_args.kwargs['params'] if key == 'channel_id'] == ['10']


@pytest.mark.asyncio
async def test_extended_modes_share_call_budget_and_legacy_cursor_contract(runtime):
    runtime.messages.append(old(20))
    lookup, _ = extended_runtime(runtime)
    await lookup({'mode': 'channels'})
    await lookup({'mode': 'message', 'message_id': '20'})
    await lookup({})
    with pytest.raises(LocalToolError, match='budget_exhausted'):
        await lookup({'mode': 'channels'})


@pytest.mark.asyncio
async def test_extended_invalid_inputs_do_not_read_messages(runtime):
    for args in ({'mode': 'indexed', 'has': [['file']]},
                 {'mode': 'indexed', 'search_scope': 'server', 'channel_ids': ['10']},
                 {'mode': 'around', 'around_message_id': '0'},
                 {'mode': 'message', 'message_id': '12', 'query': 'x'}):
        lookup, request = extended_runtime(runtime)
        with pytest.raises(LocalToolError, match='invalid_arguments'):
            await lookup(args)
        request.assert_not_awaited()
        runtime.channel.fetch_message.assert_not_awaited()


def test_history_tool_description_covers_conversation_resumption_and_opt_out():
    """Prompt-only P0 guidance must preserve the expected model tool-choice contract."""
    description = CHAT_HISTORY_TOOL.description
    assert all(phrase in description for phrase in (
        '몇 시간 전', '아까 그거', '전에 제안한 방법',
        '추측하거나 다시 설명해 달라고 하기 전에 조회',
        '현재 문맥만으로 충분', '독립적인 새 질문',
        'query 없이', '부분/빈 결과', 'recall_memory',
        '특정 표현이 이전 채팅에 있었는지', '최대 600개 메시지',
        '전체의 정확한', '부분 검색 결과를 전체 통계로 단정하지 마세요',
    ))
    assert INTERACTION_HISTORY_TOOL.description == load_prompt('interaction_history_tool.md')
    assert '나 기억해?' in INTERACTION_HISTORY_TOOL.description
    assert 'include_before_reset=false' in DIALOGUE_CONTEXT_POLICY
    assert 'find_past_interactions' in DIALOGUE_CONTEXT_POLICY
    assert 'get_chat_history의 interaction_order' not in DIALOGUE_CONTEXT_POLICY
    assert set(INTERACTION_HISTORY_TOOL.parameters['properties']) == {
        'order', 'scope', 'limit', 'start_at', 'end_at', 'include_before_reset',
    }
    assert INTERACTION_HISTORY_TOOL.parameters['additionalProperties'] is False
    assert 'required' not in CHAT_HISTORY_TOOL.parameters
    assert set(CHAT_HISTORY_TOOL.parameters['properties']) == {
        'query', 'include_before_reset', 'before_message_id', 'start_at', 'end_at',
        'author_user_ids', 'channel_ids', 'has',
    }
    assert CHAT_HISTORY_TOOL.parameters['properties']['include_before_reset']['default'] is True
    assert INTERACTION_HISTORY_TOOL.parameters['properties']['include_before_reset']['default'] is True
    assert all(tool.parameters['additionalProperties'] is False for tool in ALL_HISTORY_TOOLS)
    assert all('mode' not in tool.parameters['properties'] for tool in ALL_HISTORY_TOOLS)



@pytest.mark.asyncio
async def test_schema_registration_does_not_read_history_and_coexists_with_members(runtime):
    registry = LocalToolRegistry()
    channel_member_tool_registry(runtime.message, 99, registry=registry)
    register_chat_history_tool(registry, runtime.message, 99, runtime.store, runtime.settings)
    assert {s['name'] for s in registry.schemas()} == {
        *(tool.name for tool in (*COMMON_TOOLS, *GUILD_TOOLS)),
        'get_current_channel_members', 'count_chat_history',
    }
    assert runtime.calls == []
    result = await registry.execute(LocalToolCall('one', 'get_current_channel_members', {}))
    assert not result.is_error
    assert runtime.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(('channel_cls', 'has_guild', 'supported'), [
    (discord.TextChannel, True, True),
    (discord.Thread, True, True),
    (discord.VoiceChannel, True, False),
    (discord.DMChannel, False, True),
    (discord.GroupChannel, False, False),
])
async def test_history_and_member_schemas_reach_model_regardless_of_channel_type(
    runtime, channel_cls, has_guild, supported,
):
    channel = MagicMock(spec=channel_cls)
    channel.id = 10
    if channel_cls is discord.Thread:
        channel.type = discord.ChannelType.public_thread
    channel.permissions_for.return_value = NS(view_channel=True, read_message_history=True)
    if hasattr(channel, 'history'):
        channel.history.side_effect = runtime.channel.history.side_effect
    if channel_cls is discord.DMChannel:
        channel.recipient = runtime.message.author
    runtime.message.channel = channel
    if not has_guild:
        runtime.message.guild = None

    registry = LocalToolRegistry()
    channel_member_tool_registry(runtime.message, 99, registry=registry)
    register_chat_history_tool(registry, runtime.message, 99, runtime.store, runtime.settings)
    expected = (*COMMON_TOOLS, *(GUILD_TOOLS if has_guild else DM_TOOLS))
    assert {s['name'] for s in registry.schemas()} == {
        *(tool.name for tool in expected), 'get_current_channel_members', 'count_chat_history',
    }
    assert runtime.calls == []

    client = NS(provider_name='gemini', responses=NS(), close=AsyncMock())
    llm = LLM(Settings(discord_token='test', provider='gemini',
                       model='gemini-3-flash-preview', model_routing_mode='fixed',
                       routing_classifier_mode='off', web_search_backend="off"), client=client)
    llm.usage.request = AsyncMock(return_value=NS(
        status='completed', output_text='확인했어.', output=[],
    ))
    token = CURRENT_LOCAL_TOOLS.set(registry)
    try:
        scope = Scope(1 if has_guild else None, 10, 100)
        result = await llm.answer(runtime.store, scope, 'caller',
                                  '그냥 새로운 질문이야', use_memory=False)
        assert result == '확인했어.'
        sent = llm.usage.request.await_args.kwargs
        assert sent['tool_choice'] == 'auto'
        assert TURN_RESPONSE_POLICY.strip() in sent['instructions']
        assert {tool['name'] for tool in sent['tools'] if tool['type'] == 'function'} >= {
            'get_chat_history', 'find_past_interactions', 'get_current_channel_members',
        }
        assert runtime.calls == []
    finally:
        CURRENT_LOCAL_TOOLS.reset(token)
        await llm.close()

    result = await registry.execute(LocalToolCall('history', 'get_chat_history', {}))
    if supported:
        assert result.is_error is False
    else:
        assert result.is_error is True
        assert result.output == {'error': 'unsupported_scope'}
        assert runtime.calls == []


def private_thread_runtime(runtime, *, member_ids=(99, 100, 200)):
    thread = MagicMock(spec=discord.Thread)
    thread.id = runtime.message.channel.id
    thread.type = discord.ChannelType.private_thread
    thread.member_count = len(member_ids)
    thread.permissions_for.return_value = NS(
        view_channel=True, read_message_history=True, manage_threads=False,
    )
    thread.fetch_members = AsyncMock(return_value=[NS(id=value) for value in member_ids])
    thread.history.side_effect = runtime.channel.history.side_effect
    runtime.message.channel = thread
    return thread


@pytest.mark.asyncio
async def test_private_thread_history_reads_only_when_caller_and_bot_have_access(runtime):
    thread = private_thread_runtime(runtime)
    runtime.messages.append(old(10, 'private thread message'))
    registry = LocalToolRegistry()
    register_chat_history_tool(registry, runtime.message, 99, runtime.store, runtime.settings)
    assert [schema['name'] for schema in registry.schemas()] == [
        *(tool.name for tool in (*COMMON_TOOLS, *GUILD_TOOLS)), 'count_chat_history',
    ]
    result = await registry.execute(LocalToolCall('private', 'get_chat_history', {}))
    assert result.is_error is False
    assert [row['content'] for row in result.output['messages']] == ['private thread message']
    assert thread.fetch_members.await_count == 2
    assert len(runtime.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('member_ids', [(99, 200), (100, 200)])
async def test_private_thread_history_rejects_missing_member_before_read(runtime, member_ids):
    thread = private_thread_runtime(runtime, member_ids=member_ids)
    runtime.messages.append(old(10, 'must not read'))
    with pytest.raises(LocalToolError, match='permission_denied'):
        await runtime.lookup()({})
    thread.fetch_members.assert_awaited_once()
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_private_thread_history_rechecks_membership_after_history_io(runtime):
    thread = private_thread_runtime(runtime)
    snapshots = [
        [NS(id=99), NS(id=100), NS(id=200)],
        [NS(id=99), NS(id=200)],
    ]

    async def members_after_access_change():
        snapshot = snapshots.pop(0)
        thread.member_count = len(snapshot)
        return snapshot

    thread.fetch_members.side_effect = members_after_access_change
    runtime.messages.append(old(10, 'must not return'))
    with pytest.raises(LocalToolError, match='permission_denied'):
        await runtime.lookup()({})
    assert thread.fetch_members.await_count == 2
    assert len(runtime.calls) == 1
    assert CURRENT_CONTEXT_PROVENANCE.get() is None


@pytest.mark.asyncio
async def test_private_thread_history_allows_manage_threads_for_nonparticipant(runtime):
    thread = private_thread_runtime(runtime, member_ids=(99, 200))
    thread.permissions_for.side_effect = lambda person: NS(
        view_channel=True, read_message_history=True,
        manage_threads=person.id == 100,
    )
    runtime.messages.append(old(10, 'mod readable'))
    result = await runtime.lookup()({})
    assert [row['content'] for row in result['messages']] == ['mod readable']


@pytest.mark.asyncio
async def test_private_thread_history_fails_closed_if_member_list_unavailable(runtime):
    thread = private_thread_runtime(runtime)
    thread.fetch_members.side_effect = discord.Forbidden(
        MagicMock(status=403, reason='forbidden'), 'forbidden',
    )
    with pytest.raises(LocalToolError, match='permission_denied'):
        await runtime.lookup()({})
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_explicit_cutoff_and_default_direct_jump_before_reset_with_discord_only(runtime):
    reset_cutoff(runtime)
    runtime.messages.extend([old(90), old(150), old(1000), old(1001)])
    lookup = runtime.lookup()
    recent = await lookup({'include_before_reset': False})
    assert [m['message_id'] for m in recent['messages']] == ['150']
    assert runtime.store.history(runtime.scope) == []
    past = await lookup({'before_message_id': '100'})
    assert [m['message_id'] for m in past['messages']] == ['90']
    assert past['messages'][0]['source'] == 'discord'
    assert past['messages'][0]['before_reset'] is True
    assert runtime.store.history(runtime.scope) == []
    assert runtime.store.latest_conversation_reset_cutoff() == 100


@pytest.mark.asyncio
async def test_past_does_not_require_failed_recent_lookup(runtime):
    reset_cutoff(runtime)
    runtime.messages.append(old(90))
    result = await runtime.lookup()({})
    assert result['range']['contains_before_reset'] is True
    assert len(runtime.calls) == 1


@pytest.mark.asyncio
async def test_archive_only_verified_utterance_and_live_edits_win(runtime):
    for message_id in (80, 81, 82):
        runtime.store.add(runtime.scope, message_id, f'original-{message_id}', 'private reply',
                          memory_context=[{'content': 'secret memory'}],
                          context_provenance={'private_prompt': 'secret prompt'})
    with runtime.store.db:
        _archive_debug_rows(runtime.store.db, 1)
        runtime.store.db.execute('DELETE FROM turns')
    runtime.messages.extend([old(80, 'original-80'), old(81, 'edited')])
    result = await runtime.lookup()({'include_before_reset': True})
    assert [(m['message_id'], m['source']) for m in result['messages']] == [
        ('80', 'archive'), ('81', 'discord'),
    ]
    assert result['messages'][1]['content'] == 'edited'
    encoded = json.dumps(result)
    assert 'secret' not in encoded and 'private reply' not in encoded
    assert '82' not in [m['message_id'] for m in result['messages']]


@pytest.mark.asyncio
@pytest.mark.parametrize('policy,capture', [('full', 'direct'), ('bot_interactions_only', 'all')])
async def test_direct_policy_requires_evidence_even_for_other_users_and_bot_replies(
    runtime, policy, capture,
):
    runtime.settings.external_context_policy = policy
    set_capture_mode_override(runtime.store, runtime.scope.channel, capture)
    runtime.messages.extend([
        old(10, 'ordinary third party', 200), old(11, '히나야 third party call', 200),
        old(12, 'verified answer', 99, bot=True, reply_to=11),
        old(13, 'unverified answer', 99, bot=True),
        old(14, 'other bot', 201, bot=True),
    ])
    # Presence in SQLite is not direct-call evidence.
    runtime.store.add(Scope(1, 10, 200), 10, 'ordinary third party', 'not permission')
    result = await runtime.lookup()({})
    assert [m['message_id'] for m in result['messages']] == ['11', '12']
    assert result['messages'][0]['author_user_id'] == '200'


@pytest.mark.asyncio
async def test_sqlite_pairing_uses_actual_delivered_ids_and_discord_timestamps(runtime):
    runtime.settings.external_context_policy = 'bot_interactions_only'
    runtime.store.add(runtime.scope, 10, '히나야 질문', '답변', context_provenance={
        'assistant_message_ids': ['11', '12'],
    })
    runtime.messages.extend([old(10, '히나야 질문'), old(11, '답변', 99, bot=True),
                             old(12, '추가 답변', 99, bot=True)])
    result = await runtime.lookup()({})
    assert [m['message_id'] for m in result['messages']] == ['10', '11', '12']
    assert [m['source_turn_message_id'] for m in result['messages']] == ['10', '10', '10']
    assert result['messages'][0]['source'] == 'sqlite'
    assert result['messages'][1]['timestamp_basis'] == 'discord_message'
    assert result['messages'][1]['at'] == runtime.messages[1].created_at.isoformat()


@pytest.mark.asyncio
async def test_chatlog_off_blocks_all_reads(runtime):
    runtime.store.set_chat_log_mode_override(runtime.scope.channel, 'off')
    with pytest.raises(LocalToolError, match='history_disabled'):
        await runtime.lookup()({})
    assert runtime.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize('member_id', [100, 99])
@pytest.mark.parametrize('permission', ['view_channel', 'read_message_history'])
async def test_caller_and_bot_permissions_fail_closed(runtime, member_id, permission):
    def permissions(member):
        return NS(**{p: not (member.id == member_id and p == permission)
                     for p in ('view_channel', 'read_message_history')})
    runtime.channel.permissions_for.side_effect = permissions
    with pytest.raises(LocalToolError, match='permission_denied'):
        await runtime.lookup()({})
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_permission_or_capture_change_during_io_is_checked_before_return(runtime):
    runtime.messages.append(old(10, 'passive text', 200))
    original = runtime.channel.history.side_effect

    def history(**kwargs):
        async def changed():
            async for value in original(**kwargs):
                yield value
            set_capture_mode_override(runtime.store, runtime.scope.channel, 'direct')
        return changed()
    runtime.channel.history.side_effect = history
    assert (await runtime.lookup()({}))['messages'] == []

    def denied(**kwargs):
        async def changed():
            async for value in original(**kwargs):
                yield value
            runtime.channel.permissions_for.return_value.view_channel = False
        return changed()
    runtime.channel.history.side_effect = denied
    with pytest.raises(LocalToolError, match='permission_denied'):
        await runtime.lookup()({})


@pytest.mark.asyncio
async def test_dm_owner_and_recipient_are_bound(runtime):
    runtime.message.guild = None
    channel = MagicMock(spec=discord.DMChannel)
    channel.id = 10
    channel.recipient = runtime.message.author
    channel.history.side_effect = runtime.channel.history.side_effect
    runtime.message.channel = channel
    for message in [old(10), old(11, 'another DM owner', 200)]:
        message.guild = None
        runtime.messages.append(message)
    registry = LocalToolRegistry()
    register_chat_history_tool(registry, runtime.message, 99, runtime.store, runtime.settings)
    result = await registry.execute(LocalToolCall('dm', 'get_chat_history', {}))
    assert [m['message_id'] for m in result.output['messages']] == ['10']
    channel.recipient = NS(id=200)
    with pytest.raises(LocalToolError, match='permission_denied'):
        await runtime.lookup()({})


@pytest.mark.asyncio
async def test_keyword_empty_pages_advance_and_cursors_are_request_bound(runtime):
    runtime.messages.extend(old(i, 'needle' if i == 50 else 'hay') for i in range(1, 251))
    lookup = runtime.lookup()
    first = await lookup({'query': 'needle'})
    assert first['messages'] == [] and first['has_more']
    second = await lookup({'cursor': first['next_cursor']})
    assert [m['message_id'] for m in second['messages']] == ['50']
    assert second['has_more'] is False
    with pytest.raises(LocalToolError, match='invalid_cursor'):
        await runtime.lookup()({'cursor': first['next_cursor']})


@pytest.mark.asyncio
async def test_result_page_boundaries_do_not_skip_or_duplicate_matches(runtime):
    runtime.messages.extend(old(i) for i in range(1, 31))
    lookup = runtime.lookup()
    first = await lookup({})
    second = await lookup({'cursor': first['next_cursor']})
    third = await lookup({'cursor': second['next_cursor']})
    ids = [m['message_id'] for r in (first, second, third) for m in r['messages']]
    assert len(ids) == len(set(ids)) == 30
    assert len(first['messages']) == len(second['messages']) == 12
    with pytest.raises(LocalToolError, match='budget_exhausted'):
        await lookup({})


@pytest.mark.asyncio
async def test_truncation_and_aggregate_character_budget(runtime):
    runtime.messages.extend(old(i, 'x' * 5000) for i in range(1, 10))
    lookup = runtime.lookup()
    first = await lookup({})
    assert sum(len(m['content']) for m in first['messages']) == 6000
    assert all(m['truncated'] for m in first['messages'])
    await lookup({'cursor': first['next_cursor']})
    with pytest.raises(LocalToolError, match='budget_exhausted'):
        await lookup({})


@pytest.mark.asyncio
@pytest.mark.parametrize('arguments', [
    {'channel_id': '20'}, {'user_id': '200'}, {'include_before_reset': 1}, {'query': []},
    {'query': 'x' * 201}, {'before_message_id': '-1'}, {'before_message_id': '１２'},
    {'before_message_id': str(2**63)}, {'cursor': 'unknown'},
])
async def test_untrusted_arguments_do_not_read_history(runtime, arguments):
    with pytest.raises(LocalToolError):
        await runtime.lookup()(arguments)
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_source_failure_is_distinct_from_empty_and_partial_results(runtime):
    def unavailable(**kwargs):
        async def rows():
            raise TimeoutError
            yield
        return rows()
    runtime.channel.history.side_effect = unavailable
    with pytest.raises(LocalToolError, match='source_unavailable'):
        await runtime.lookup()({})

    def partial(**kwargs):
        async def rows():
            yield old(10)
            raise TimeoutError
        return rows()
    runtime.channel.history.side_effect = partial
    result = await runtime.lookup()({})
    assert result['status'] == 'partial' and len(result['messages']) == 1


@pytest.mark.asyncio
async def test_multiple_calls_in_one_round_share_budget_and_return_safe_errors(runtime):
    registry = LocalToolRegistry()
    register_chat_history_tool(registry, runtime.message, 99, runtime.store, runtime.settings)
    registry.register(
        LocalToolSpec('search_web', 'fixture', {'type': 'object', 'properties': {}}),
        lambda _: {},
    )
    requests = []

    async def send(request):
        requests.append(request)
        if len(requests) == 1:
            return NS(output=[
                {'type': 'function_call', 'call_id': f'call-{i}', 'name': name, 'arguments': '{}'}
                for i, name in enumerate([
                    'get_chat_history', 'find_past_interactions',
                    'get_chat_history', 'find_past_interactions',
                ])
            ])
        return NS(output=[])

    result = await LocalToolExecutor(registry).run(
        send, {'input': [], 'tool_choice': 'auto', 'tools': registry.schemas(),
               'instructions': 'web guidance'},
        tool_policy_groups=((frozenset({'search_web', 'read_url'}), ('web guidance',)),),
    )
    assert result.local_calls == 4
    assert len(runtime.calls) == 2
    assert 'budget_exhausted' in requests[-1]['input'][-1]['output']
    assert [s['name'] for s in requests[-1]['tools']] == ['count_chat_history', 'search_web']
    assert [s['name'] for s in registry.schemas()] == ['count_chat_history', 'search_web']
    assert requests[-1]['instructions'] == 'web guidance'


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['gemini', 'openrouter'])
async def test_history_trace_invalid_calls_recover_before_reset(runtime, provider):
    """Trace 92635245: three invalid calls must not consume three real searches."""
    runtime.store.record_completed_turn(
        runtime.scope, 30, "stored text", "stored reply",
        context_provenance={"assistant_message_ids": ["31"]},
    )
    with runtime.store.db:
        _archive_debug_rows(runtime.store.db, 1)
        runtime.store.db.execute("DELETE FROM turns")
    reset_cutoff(runtime, 100)
    runtime.channel.fetch_message = AsyncMock(side_effect={
        30: old(30, "히나야 previous conversation"),
        31: old(31, "verified reply", author_id=99, bot=True),
    }.__getitem__)
    runtime.messages.append(old(40, "additional past chat"))
    events = NS(emit=MagicMock())
    registry = LocalToolRegistry()
    register_chat_history_tool(registry, runtime.message, 99, runtime.store, runtime.settings,
                               events=events)
    requests = []
    calls_by_round = [
        [
            ('get_chat_history', {'author_user_ids': ['100'], 'interaction_limit': 3}),
            ('get_chat_history', {'author_user_ids': ['100'], 'interaction_limit': 3,
                                  'sort_order': 'desc'}),
        ],
        [('get_chat_history', {'author_user_ids': ['100'], 'sort_order': 'desc'})],
        [
            ('find_past_interactions', {'order': 'latest_first', 'scope': 'current'}),
            ('get_chat_history', {'query': 'additional'}),
        ],
    ]

    async def send(request):
        requests.append(request)
        idx = len(requests) - 1
        if idx >= len(calls_by_round):
            return NS(output=[])
        assert runtime.calls == []
        runtime.channel.fetch_message.assert_not_awaited()
        assert {'get_chat_history', 'find_past_interactions'} <= {
            tool['name'] for tool in request['tools']
        }
        return NS(output=[
            {'type': 'function_call', 'call_id': f'{idx}-{i}',
             'name': name, 'arguments': json.dumps(args)}
            for i, (name, args) in enumerate(calls_by_round[idx])
        ], openrouter_metadata={'endpoints': {'available': [
            {'provider': 'fixture', 'selected': True},
        ]}})

    result = await LocalToolExecutor(registry).run(
        send, {'input': [], 'tool_choice': 'auto', 'tools': registry.schemas()}, provider=provider,
    )
    outputs = [json.loads(item['output']) for item in requests[-1]['input']
               if item['type'] == 'function_call_output']
    assert result.local_calls == 5
    assert [output['ok'] for output in outputs] == [False, False, False, True, True]
    assert all(output['result']['error'] == 'invalid_arguments' for output in outputs[:3])
    assert 'unsupported_fields=interaction_limit' in outputs[0]['result']['detail']
    assert 'alternative_tool=find_past_interactions' in outputs[0]['result']['detail']
    assert 'unsupported_fields=sort_order' in outputs[2]['result']['detail']
    assert [row['message_id'] for row in outputs[3]['result']['messages']] == ['30', '31']
    assert outputs[3]['result']['range']['contains_before_reset']
    assert [row['message_id'] for row in outputs[4]['result']['messages']] == ['40']
    assert len(runtime.calls) == 1
    assert runtime.channel.fetch_message.await_count == 2
    assert CURRENT_CONTEXT_PROVENANCE.get()['history_lookup']['message_ids'] == ['30', '31', '40']
    errors = [call.kwargs for call in events.emit.call_args_list if call.kwargs['status'] == 'error']
    assert [error['lookup_calls'] for error in errors] == [0, 0, 0]
    assert [error['invalid_calls'] for error in errors] == [1, 2, 3]


@pytest.mark.asyncio
async def test_invalid_correction_budget_bounded_and_shared(runtime):
    lookup = runtime.lookup()
    invalid = [
        (lookup, {'sort_order': 'asc'}, 'invalid_arguments'),
        (lookup.interactions, {'limit': 0}, 'invalid_arguments'),
        (lookup, {'cursor': 'private cursor'}, 'invalid_cursor'),
        (lookup.interactions, {'query': 'private message'}, 'invalid_arguments'),
    ]
    for handler, args, error in invalid:
        with pytest.raises(LocalToolError, match=error) as caught:
            await handler(args)
        assert caught.value.detail
        assert 'private cursor' not in caught.value.detail
        assert 'private message' not in caught.value.detail
        assert lookup.calls == 0
    assert lookup.invalid_calls == lookup.MAX_INVALID_CALLS
    assert lookup.exhausted()
    for handler in (lookup, lookup.interactions):
        with pytest.raises(LocalToolError, match='budget_exhausted'):
            await handler({})
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_lookup_permission_error_is_not_refunded(runtime):
    lookup = runtime.lookup()
    runtime.channel.permissions_for.return_value = NS(
        view_channel=False, read_message_history=False,
    )
    for handler in (lookup, lookup.interactions, lookup):
        with pytest.raises(LocalToolError, match='permission_denied'):
            await handler({})
    assert lookup.calls == lookup.MAX_CALLS
    assert lookup.invalid_calls == 0
    assert lookup.exhausted()


@pytest.mark.asyncio
@pytest.mark.parametrize('args', [
    {'mode': 'indexed'}, {'author_user_ids': ['100']}, {'query': 'old'},
    {'interaction_order': 'oldest_first'}, {'order': 'desc'}, {'scope': 'server'},
    {'limit': True}, {'limit': 6}, {'include_before_reset': 'true'}, {'start_at': None},
])
async def test_interaction_tool_rejects_foreign_arguments_without_reads(runtime, args):
    lookup = runtime.lookup()
    runtime.channel.fetch_message = AsyncMock()
    with pytest.raises(LocalToolError, match='invalid_arguments'):
        await lookup.interactions(args)
    assert lookup.calls == 0
    assert lookup.invalid_calls == 1
    assert not runtime.calls
    runtime.channel.fetch_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_provenance_and_telemetry_do_not_copy_original_content(runtime):
    runtime.messages.append(old(10, 'private past content'))
    trace = {'origin_request': {'message_id': '1000'}}
    CURRENT_TURN_PROVENANCE.set(trace)
    events = NS(emit=MagicMock())
    lookup = ChatHistoryLookup(runtime.message, 99, runtime.store, runtime.settings, events=events)
    await lookup({})
    snapshot = CURRENT_CONTEXT_PROVENANCE.get()
    assert snapshot['history_lookup']['message_ids'] == ['10']
    assert trace['history_lookup'] == snapshot['history_lookup']
    assert 'private past content' not in json.dumps(snapshot)
    assert 'private past content' not in str(events.emit.call_args)
    assert runtime.store.history(runtime.scope) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('use_tool', [False, True])
async def test_gemini_answer_requests_history_only_after_model_function_call(runtime, use_tool):
    runtime.messages.append(old(10, 'private past content'))
    registry = LocalToolRegistry()
    register_chat_history_tool(registry, runtime.message, 99, runtime.store, runtime.settings)
    client = NS(provider_name='gemini', responses=NS(), close=AsyncMock())
    llm = LLM(Settings(discord_token='test', provider='gemini', model='gemini-3-flash-preview',
                       model_routing_mode='fixed', routing_classifier_mode='off',
                       web_search_backend="off"), client=client)
    responses = [NS(status='completed', output_text='확인했어.', output=[])]
    if use_tool:
        responses.insert(0, NS(status='completed', output_text='', output=[{
            'type': 'function_call', 'call_id': 'history-1', 'name': 'get_chat_history',
            'arguments': '{}',
        }]))
    llm.usage.request = AsyncMock(side_effect=responses)
    token = CURRENT_LOCAL_TOOLS.set(registry)
    try:
        result = await llm.answer(runtime.store, runtime.scope, 'caller', '전에 무슨 말을 했어?',
                                  use_memory=False)
        assert result == '확인했어.'
        calls = llm.usage.request.await_args_list
        assert len(calls) == (2 if use_tool else 1)
        assert calls[0].kwargs['tool_choice'] == 'auto'
        assert 'private past content' not in json.dumps(calls[0].kwargs, ensure_ascii=False)
        assert len(runtime.calls) == (1 if use_tool else 0)
        if use_tool:
            payload = json.loads(calls[-1].kwargs['input'][-1]['output'])
            assert payload['result']['messages'][0]['content'] == 'private past content'
        assert runtime.store.history(runtime.scope) == []
    finally:
        CURRENT_LOCAL_TOOLS.reset(token)
        await llm.close()



def another_channel(runtime, *, channel_id=20):
    """Second channel with an independent API history and original scope."""
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.guild = runtime.message.guild
    channel.permissions_for.return_value = NS(view_channel=True, read_message_history=True)
    messages, calls = [], []

    def history(**kwargs):
        calls.append(kwargs)

        async def rows():
            before = kwargs['before'].id
            after = kwargs['after'].id if kwargs.get('after') else 0
            eligible = sorted((m for m in messages if after < m.id < before),
                              key=lambda m: m.id, reverse=True)
            for value in eligible[:kwargs['limit']]:
                yield value

        return rows()

    channel.history.side_effect = history
    runtime.message.guild.get_channel_or_thread = (
        lambda value: channel if value == channel_id else None
    )
    return NS(channel=channel, messages=messages, calls=calls)


@pytest.mark.asyncio
async def test_time_window_jumps_directly_to_bounded_snowflakes(runtime):
    now = datetime(2026, 11, 11, 12, tzinfo=UTC)
    runtime.message.id = discord.utils.time_snowflake(now)
    days = [now - timedelta(days=i) for i in range(1, 6)]
    for stamp in days:
        row = old(discord.utils.time_snowflake(stamp) + 1, f'message-{stamp.day}')
        row.created_at = stamp
        runtime.messages.append(row)
    start = days[3]
    end = days[1]
    result = await runtime.lookup()({
        'start_at': start.isoformat(), 'end_at': end.isoformat(),
    })
    assert [r['content'] for r in result['messages']] == [
        f'message-{days[3].day}', f'message-{days[2].day}',
    ]
    assert runtime.calls[0]['after'].id >= discord.utils.time_snowflake(start) - 1
    assert runtime.calls[0]['before'].id == discord.utils.time_snowflake(end)
    assert result['range']['start_at'] == start.isoformat()
    assert result['range']['end_at'] == end.isoformat()


@pytest.mark.asyncio
async def test_author_filter_and_bad_iso_timestamps(runtime):
    runtime.messages.extend([old(10, 'A', 100), old(11, 'B', 200), old(12, 'C', 200)])
    result = await runtime.lookup()({'author_user_ids': ['200']})
    assert [row['content'] for row in result['messages']] == ['B', 'C']
    assert result['range']['author_user_ids'] == ['200']
    for invalid in (
        {'start_at': '2026-11-10T12:00:00'},
        {'start_at': '2026-11-12T00:00:00Z', 'end_at': '2026-11-11T00:00:00Z'},
        {'author_user_ids': ['200', '200']},
        {'author_user_ids': [200]},
        {'channel_ids': []},
        {'start_at': None},
    ):
        with pytest.raises(LocalToolError, match='invalid_arguments'):
            await runtime.lookup()(invalid)


@pytest.mark.asyncio
async def test_multi_channel_history_sorted_and_cursor_resumes_without_skips(runtime):
    second = another_channel(runtime)
    runtime.messages.extend(old(i, f'first-{i}') for i in (10, 30, 50, 70, 90, 110, 130, 150))
    second.messages.extend(old(i, f'second-{i}', 200) for i in
                           (20, 40, 60, 80, 100, 120, 140, 160))
    lookup = runtime.lookup()
    first = await lookup({'channel_ids': ['10', '20']})
    assert len(first['messages']) == 12
    assert first['has_more']
    second_page = await lookup({'cursor': first['next_cursor']})
    found = first['messages'] + second_page['messages']
    assert len(found) == 16
    assert sorted(int(row['message_id']) for row in found) == list(range(10, 161, 10))
    assert len({row['message_id'] for row in found}) == 16
    assert second_page['has_more'] is False
    assert {row['channel_id'] for row in found} == {'10', '20'}
    with pytest.raises(LocalToolError, match='invalid_cursor'):
        await lookup({'cursor': first['next_cursor'], 'channel_ids': ['10']})


@pytest.mark.asyncio
async def test_multi_channel_permissions_and_guild_boundary_fail_closed(runtime):
    second = another_channel(runtime)
    second.messages.append(old(20, 'private', 200))
    second.channel.permissions_for.side_effect = lambda member: NS(
        view_channel=member.id != 100, read_message_history=True,
    )
    with pytest.raises(LocalToolError, match='permission_denied'):
        await runtime.lookup()({'channel_ids': ['10', '20']})
    assert runtime.calls == [] and second.calls == []

    second.channel.permissions_for.side_effect = None
    second.channel.guild = NS(id=2)
    with pytest.raises(LocalToolError, match='permission_denied'):
        await runtime.lookup()({'channel_ids': ['10', '20']})
    assert second.calls == []


@pytest.mark.asyncio
async def test_multi_channel_rechecks_access_after_read(runtime):
    second = another_channel(runtime)
    second.messages.append(old(20, 'secret', 200))

    def history(**kwargs):
        async def changed():
            yield second.messages[0]
            second.channel.permissions_for.return_value.view_channel = False
        return changed()

    second.channel.history.side_effect = history
    with pytest.raises(LocalToolError, match='permission_denied'):
        await runtime.lookup()({'channel_ids': ['10', '20']})
    assert CURRENT_CONTEXT_PROVENANCE.get() is None


@pytest.mark.asyncio
async def test_expanded_scan_batches_repository_ids_in_groups_of_100(runtime):
    runtime.messages.extend(old(i, f'message-{i}') for i in range(1, 251))
    result = await runtime.lookup()({'query': 'absent'})
    assert result['messages'] == []
    assert result['has_more'] is True
    assert len(runtime.calls) == 1
    assert runtime.calls[0]['limit'] == 200
    assert result['range']['discord_messages_scanned'] == 200


@pytest.mark.asyncio
async def test_time_and_author_filters_are_cursor_bound(runtime):
    runtime.messages.extend(old(i, 'match', author_id=200) for i in range(1, 21))
    lookup = runtime.lookup()
    first = await lookup({'author_user_ids': ['200'], 'query': 'MATCH'})
    assert first['has_more']
    page = await lookup({'cursor': first['next_cursor']})
    assert len(first['messages'] + page['messages']) == 20
    with pytest.raises(LocalToolError, match='invalid_cursor'):
        await lookup({'cursor': first['next_cursor'], 'author_user_ids': ['100']})


@pytest.mark.asyncio
async def test_interaction_mode_jumps_to_earliest_archive_and_verifies_discord(runtime):
    runtime.store.record_completed_turn(
        runtime.scope, 30, "old stored text", "old stored reply",
        context_provenance={"assistant_message_ids": ["31"]},
    )
    with runtime.store.db:
        _archive_debug_rows(runtime.store.db, 1)
        runtime.store.db.execute("DELETE FROM turns")
    runtime.store.record_completed_turn(runtime.scope, 200, "new stored text", "reply")
    reset_cutoff(runtime, 100)
    originals = {
        30: old(30, "히나야 first actual message"),
        31: old(31, "actual reply", author_id=99, bot=True),
        200: old(200, "히나야 new message"),
    }
    runtime.channel.fetch_message = AsyncMock(side_effect=lambda mid: originals[mid])
    result = await runtime.lookup().interactions({
        "order": "oldest_first", "limit": 1,
    })
    assert result["status"] == "partial"
    assert result["messages"][0]["reply_verified"] is True
    assert [row["content"] for row in result["messages"]] == ["히나야 first actual message", "actual reply"]
    assert result["range"]["contains_before_reset"]
    assert runtime.calls == []
    assert CURRENT_CONTEXT_PROVENANCE.get()["history_lookup"]["message_ids"] == ["30", "31"]


@pytest.mark.asyncio
async def test_interaction_mode_skips_unauthenticated_and_does_not_invent_reply(runtime):
    runtime.store.record_completed_turn(runtime.scope, 10, "old", "unverified answer")
    runtime.store.record_completed_turn(runtime.scope, 20, "old", "unverified answer")
    runtime.store.record_completed_turn(Scope(1, 10, 200), 5, "another owner", "reply")
    runtime.channel.fetch_message = AsyncMock(side_effect=lambda mid: {
        10: old(10, "히나야 wrong author", author_id=200),
        20: old(20, "히나야 real question"),
    }[mid])
    runtime.messages.append(old(21, "unrelated", author_id=99, bot=True))
    result = await runtime.lookup().interactions({"order": "oldest_first"})
    assert [row["message_id"] for row in result["messages"]] == ["20"]
    assert result["messages"][0]["reply_verified"] is False
    assert result["stop_reason"] == "verification_incomplete"


@pytest.mark.asyncio
async def test_interaction_mode_discovery_only_exposes_verified_public_channels(runtime):
    other = MagicMock(spec=discord.TextChannel)
    other.id = 20
    other.guild = runtime.message.guild
    other.permissions_for.return_value = NS(view_channel=True, read_message_history=True)
    runtime.message.guild.default_role = NS(id=1)
    runtime.message.guild.get_channel = lambda cid: other if cid == 20 else None
    runtime.store.record_completed_turn(Scope(1, 20, 100, True), 10, "public", "reply")
    runtime.store.record_completed_turn(Scope(1, 30, 100, False), 5, "private", "reply")
    msg = old(10, "히나야 public question")
    msg.channel = NS(id=20)
    other.fetch_message = AsyncMock(return_value=msg)
    async def empty(**kwargs):
        if False:
            yield kwargs
    other.history.side_effect = empty
    result = await runtime.lookup().interactions({"order": "oldest_first", "scope": "accessible"})
    assert [row["channel_id"] for row in result["messages"]] == ["20"]
    other.fetch_message.assert_awaited_once_with(10)
    other.permissions_for.return_value = NS(view_channel=False, read_message_history=False)
    result = await runtime.lookup().interactions({"order": "oldest_first", "scope": "accessible"})
    assert result["messages"] == []
    other.fetch_message.assert_awaited_once_with(10)


@pytest.mark.asyncio
async def test_interaction_mode_obeys_reset_and_memory_gate(runtime):
    runtime.store.record_completed_turn(runtime.scope, 10, "old", "reply")
    reset_cutoff(runtime, 100)
    runtime.channel.fetch_message = AsyncMock()
    result = await runtime.lookup().interactions({"order": "oldest_first", "include_before_reset": False})
    assert result["messages"] == []
    runtime.channel.fetch_message.assert_not_awaited()
    runtime.store.set_memory_mode_override(runtime.scope.channel, "off")
    with pytest.raises(LocalToolError, match="permission_denied"):
        await runtime.lookup().interactions({"order": "oldest_first", "include_before_reset": True})


@pytest.mark.asyncio
async def test_uncached_gateway_dm_allows_history_and_count(runtime, monkeypatch):
    # Use the real discord.py constructor, not a mock with recipient populated.
    channel = discord.DMChannel._from_message(NS(user=NS(id=99)), runtime.channel.id)
    assert channel.recipient is None
    runtime.message.guild = None
    runtime.message.channel = channel
    args, add = count_fixture(runtime)
    runtime.messages.clear()
    user_message = add(datetime(2026, 1, 2, tzinfo=UTC), 'history marker')
    user_message.channel = channel
    user_message.guild = None
    def history(self, **kwargs):
        return runtime.channel.history(**kwargs)
    monkeypatch.setattr(discord.DMChannel, 'history', history)
    result = await runtime.lookup()({'query': 'history marker'})
    assert [row['message_id'] for row in result['messages']] == [str(user_message.id)]
    result = await HistoryCountLookup(runtime.lookup())({**args, 'query': 'history marker'})
    assert result['message_count'] == 1
    channel.recipients = [NS(id=200)]
    with pytest.raises(LocalToolError, match='permission_denied'):
        await runtime.lookup()({})
    channel.recipients = []
    runtime.message.author.bot = True
    with pytest.raises(LocalToolError, match='permission_denied'):
        await runtime.lookup()({})
    runtime.message.author.bot = False
    runtime.message.webhook_id = 123
    with pytest.raises(LocalToolError, match='permission_denied'):
        await runtime.lookup()({})


def owner_dm(runtime):
    runtime.message.guild = None
    runtime.message.channel = discord.DMChannel._from_message(NS(user=NS(id=99)), 10)
    return Scope(None, 10, 100)


@pytest.mark.asyncio
async def test_owner_search_retained_public_private_and_threads_independent_of_recent_budget(runtime):
    dm = owner_dm(runtime)
    runtime.store.history_turns = 1
    for scope, mid, text, reply in [
        (Scope(1, 11, 100, True), 11, 'public', 'reply'),
        (Scope(2, 22, 100, False), 22, 'private', 'reply'),
        (Scope(3, 33, 100, False), 33, 'thread', 'reply'),
        (dm, 44, 'DM', 'reply'),
        (Scope(None, 12, 100), 55, 'different DM', 'reply'),
        (Scope(1, 11, 200, True), 66, 'other owner', 'reply'),
    ]:
        runtime.store.record_completed_turn(
            scope, mid, text, reply, memory_context={'private': 'never inject'},
            context_provenance={'assistant_message_ids': [str(mid + 1)], 'internal': 'never inject'},
        )
    lookup = runtime.lookup()
    lookup.client = NS(get_guild=MagicMock(side_effect=AssertionError('no live guild access')))
    result = await lookup({'mode': 'owner'})
    assert [row['content'] for row in result['messages'][::2]] == ['DM', 'thread', 'private', 'public']
    assert all(row['source'] == 'sqlite' for row in result['messages'])
    assert all(row['message_id'] is None and row['content_kind'] == 'stored_reply'
               for row in result['messages'][1::2])
    assert result['range']['discord_messages_scanned'] == 0
    assert result['history_completeness'] == 'partial'
    assert 'never inject' not in json.dumps(result)
    assert lookup.confirmed_ids == set()
    assert CURRENT_CONTEXT_PROVENANCE.get()['history_lookup']['message_ids'] == ['44', '33', '22', '11']
    assert runtime.calls == []
    lookup.client.get_guild.assert_not_called()


@pytest.mark.asyncio
async def test_owner_search_dates_literal_query_both_halves_and_source_filter(runtime):
    dm = owner_dm(runtime)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    def mid(offset):
        return discord.utils.time_snowflake(base + timedelta(days=offset))
    runtime.message.id = mid(10)
    for scope, offset, text, reply in [
        (dm, 0, 'Straße 100%', 'reply'),
        (Scope(1, 20, 100), 1, 'hi', 'STRASSE 100%'),
        (Scope(1, 20, 100), 2, 'strasse 100X', 'other'),
        (Scope(1, 20, 100), 3, 'strasse 100%', 'out of range'),
        (Scope(1, 21, 100), 1.5, 'strasse 100%', 'other channel'),
    ]:
        runtime.store.record_completed_turn(scope, mid(offset), text, reply)
    result = await runtime.lookup()({
        'mode': 'owner', 'query': 'strasse 100%', 'sort_order': 'asc',
        'start_at': (base + timedelta(days=1)).isoformat(),
        'end_at': (base + timedelta(days=3)).isoformat(), 'channel_ids': ['20'],
    })
    assert [row['content'] for row in result['messages']] == ['hi', 'STRASSE 100%']
    assert result['messages'][0]['at'] == (base + timedelta(days=1)).isoformat()
    assert result['messages'][1]['timestamp_basis'] == 'turn_completed_at'


@pytest.mark.asyncio
@pytest.mark.parametrize('order', ['asc', 'desc'])
async def test_owner_search_cursor_preserves_filters_and_pairs(runtime, order):
    dm = owner_dm(runtime)
    for mid in range(1, 10):
        runtime.store.record_completed_turn(dm, mid, f'needle {mid}', 'answer')
    runtime.store.record_completed_turn(dm, 50, 'unmatched', 'answer')
    lookup = runtime.lookup()
    first = await lookup({'mode': 'owner', 'query': 'needle', 'sort_order': order})
    assert first['has_more'] and first['next_cursor']
    second = await lookup({'cursor': first['next_cursor']})
    ids = [int(row['message_id']) for row in first['messages'][::2] + second['messages'][::2]]
    assert ids == sorted(range(1, 10), reverse=order == 'desc')
    assert not second['has_more']
    assert all(row['role'] == 'assistant' for row in first['messages'][1::2] + second['messages'][1::2])
    with pytest.raises(LocalToolError, match='invalid_cursor'):
        await lookup({'mode': 'owner', 'cursor': first['next_cursor'], 'query': 'different'})
    with pytest.raises(LocalToolError, match='invalid_cursor'):
        await runtime.lookup()({'mode': 'owner', 'cursor': first['next_cursor']})


@pytest.mark.asyncio
async def test_owner_search_respects_gates_reset_and_withdrawal(runtime):
    dm = owner_dm(runtime)
    runtime.settings.allowed_guild_ids = [1]
    for scope, mid, text, provenance in [
        (dm, 1, 'archived', {}),
        (dm, 2, 'before reset', {}),
        (dm, 20, 'own DM', {}),
        (Scope(1, 20, 100), 21, 'allowed', {}),
        (Scope(1, 30, 100), 22, 'memory off', {}),
        (Scope(1, 40, 100), 23, 'chat log off', {}),
        (Scope(2, 50, 100), 24, 'guild not allowed', {}),
        (dm, 25, 'withdrawn', {'source_trigger_kind': 'withdrawn'}),
        (dm, 26, 'bot', {'source_trigger_kind': 'bot'}),
        (dm, 1001, 'future', {}),
    ]:
        runtime.store.record_completed_turn(scope, mid, text, 'reply', context_provenance=provenance)
    with runtime.store.db:
        _archive_debug_rows(runtime.store.db, 1)
        runtime.store.db.execute("DELETE FROM turns WHERE message_id='1'")
    reset_cutoff(runtime, 10)
    runtime.store.set_memory_mode_override(Scope(1, 30, 100).channel, 'off')
    runtime.store.set_chat_log_mode_override(Scope(1, 40, 100).channel, 'off')
    result = await runtime.lookup()({'mode': 'owner'})
    assert [row['content'] for row in result['messages'][::2]] == ['allowed', 'own DM']
    with pytest.raises(LocalToolError, match='invalid_arguments'):
        await runtime.lookup()({'mode': 'owner', 'include_before_reset': True})
    runtime.store.set_user_memory_mode(100, 'off')
    with pytest.raises(LocalToolError, match='permission_denied'):
        await runtime.lookup()({'mode': 'owner'})


@pytest.mark.asyncio
async def test_owner_cursor_rechecks_source_policy_and_keeps_complete_pairs(runtime):
    dm = owner_dm(runtime)
    private = Scope(1, 20, 100)
    for i in range(1, 6):
        runtime.store.record_completed_turn(private, i, 'u' * 3000, 'r' * 3000)
    runtime.store.record_completed_turn(dm, 20, 'DM', 'reply')
    lookup = runtime.lookup()
    first = await lookup({'mode': 'owner', 'sort_order': 'asc'})
    assert len(first['messages']) == 2
    assert all(row['truncated'] for row in first['messages'])
    assert first['next_cursor']
    runtime.store.set_chat_log_mode_override(private.channel, 'off')
    second = await lookup({'cursor': first['next_cursor']})
    assert [row['content'] for row in second['messages']] == ['DM', 'reply']


@pytest.mark.asyncio
async def test_owner_search_guild_denied_and_argument_diagnostics_model_safe(runtime):
    runtime.store.record_completed_turn(runtime.scope, 20, 'not for guild', 'reply')
    lookup = runtime.lookup()
    with pytest.raises(LocalToolError, match='unsupported_scope'):
        await lookup({'mode': 'owner'})
    owner_dm(runtime)
    registry = LocalToolRegistry()
    events = NS(emit=MagicMock())
    register_chat_history_tool(registry, runtime.message, 99, runtime.store, runtime.settings, events=events)
    result = await registry.execute(LocalToolCall('invalid', 'search_personal_history', {
        'interaction_order': 'latest_first', 'query': 'private secret',
        'unknown secret key': True,
    }))
    assert result.is_error and result.output['error'] == 'invalid_arguments'
    assert 'mode=owner' in result.output['detail']
    assert 'unsupported_fields=interaction_order' in result.output['detail']
    assert 'alternative_tool=find_past_interactions' in result.output['detail']
    assert 'unknown_fields_present=true' in result.output['detail']
    for secret in ('private secret', 'unknown secret key', 'latest_first'):
        assert secret not in str(events.emit.call_args)
        assert secret not in result.output['detail']
    assert events.emit.call_args.kwargs['argument_fields'] == ['interaction_order', 'query']


@pytest.mark.asyncio
async def test_owner_search_truncated_excerpt_keeps_literal_hit(runtime):
    dm = owner_dm(runtime)
    runtime.store.record_completed_turn(dm, 1, 'ß' * 2500 + 'unique needle', 'reply')
    result = await runtime.lookup()({'mode': 'owner', 'query': 'unique needle'})
    row = result['messages'][0]
    assert 'unique needle' in row['content']
    assert row['content_offset'] > 0 and row['truncated']
    assert len(row['content']) <= 2000


@pytest.mark.asyncio
async def test_uncached_gateway_dm_allows_live_media(runtime, monkeypatch):
    lookup, _, message, _, _ = media_fixture(runtime)
    dm = discord.DMChannel._from_message(NS(user=NS(id=99)), 10)
    runtime.message.guild = None
    runtime.message.channel = dm
    message.guild = None
    message.channel = dm
    async def fetch(self, mid):
        return await runtime.channel.fetch_message(mid)
    monkeypatch.setattr(discord.DMChannel, 'fetch_message', fetch)
    # Media fixture was constructed in a guild; use a DM-scoped adapter.
    history = runtime.lookup()
    adapter = HistoryMediaLookup(runtime.lookup(), history, confirmed_ids=['20'])
    adapter._download = lookup._download
    result = await adapter({'message_id': '20', 'attachment_ids': ['45']})
    assert result.media[0]['type'] == 'input_image'


async def test_registry_schema_rejection_charges_shared_correction_budget(runtime):
    registry = LocalToolRegistry()
    events = NS(emit=MagicMock())
    register_chat_history_tool(registry, runtime.message, 99, runtime.store, runtime.settings,
                               events=events)
    for args, name in [
        (None, 'get_chat_history'),
        ({'mode': ['private']}, 'search_chat_history'),
        ({'limit': True}, 'find_past_interactions'),
        ({'secret_input': 'private'}, 'continue_chat_history'),
    ]:
        result = await registry.execute(LocalToolCall('1', name, args))
        assert result.output['error'] == 'invalid_arguments'
        assert 'private' not in result.output['detail']
        assert 'secret_input' not in result.output['detail']
    assert not runtime.calls
    errors = [call.kwargs for call in events.emit.call_args_list]
    assert [error['invalid_calls'] for error in errors] == [1, 2, 3, 4]
    assert all(error['lookup_calls'] == 0 for error in errors)
    assert {tool['name'] for tool in registry.schemas()} == {'count_chat_history'}
    for tool in (*COMMON_TOOLS, *GUILD_TOOLS):
        result = await registry.execute(LocalToolCall('2', tool.name, {}))
        assert result.output == {'error': 'budget_exhausted'}


def _public_registry(runtime, *, client=None, events=None):
    registry = LocalToolRegistry()
    register_chat_history_tool(registry, runtime.message, 99, runtime.store, runtime.settings,
                               client=client, events=events)
    return registry


@pytest.mark.parametrize("name,args", [
    ("get_chat_history", {"mode": "indexed"}),
    ("get_chat_history", {"sort_by": "relevance"}),
    ("get_chat_history", {"has": ["video"]}),
    ("get_chat_history", {"author_user_ids": ["invalid"]}),
    ("get_chat_history", {"cursor": "previous", "before_message_id": "42"}),
    ("search_chat_history", {"search_scope": "server"}),
    ("search_server_history", {"channel_ids": ["10"]}),
    ("get_chat_message", {}),
    ("get_chat_message", {"message_id": "42", "query": "secret"}),
    ("get_chat_message", {"message_id": "42", "channel_ids": ["10", "20"]}),
    ("find_chat_channels", {"message_id": "42"}),
    ("continue_chat_history", {"cursor": "old", "query": "different"}),
    ("find_past_interactions", {"author_user_ids": ["100"]}),
])
async def test_operation_specific_schemas_reject_incompatible_fields_before_backend(runtime, name, args):
    lookup, request = extended_runtime(runtime)
    events = NS(emit=MagicMock())
    reg = _public_registry(runtime, client=lookup.client, events=events)
    result = await reg.execute(LocalToolCall("1", name, args))
    assert result.is_error and result.output["error"] == "invalid_arguments"
    assert "secret" not in result.output["detail"]
    assert f"tool={name}" in result.output["detail"]
    assert not runtime.calls
    request.assert_not_awaited()
    runtime.channel.fetch_message.assert_not_awaited()
    assert events.emit.call_args.kwargs["lookup_calls"] == 0
    assert events.emit.call_args.kwargs["invalid_calls"] == 1


@pytest.mark.parametrize("name", ["search_chat_history", "search_server_history", "get_chat_message"])
@pytest.mark.parametrize("include", [None, False, True])
async def test_live_operations_default_to_pre_reset_and_allow_explicit_opt_out(runtime, name, include):
    past, recent = old(80, "before reset"), old(150, "after reset")
    runtime.messages.extend([past, recent])
    reset_cutoff(runtime)
    lookup, request = extended_runtime(runtime, {
        "messages": [indexed_hit(past), indexed_hit(recent)], "total_results": 2,
    })
    reg = _public_registry(runtime, client=lookup.client)
    args = {} if include is None else {"include_before_reset": include}
    if name == "get_chat_message":
        args["message_id"] = "80"
    result = await reg.execute(LocalToolCall("1", name, args))
    permitted = include is not False
    if name == "get_chat_message" and not permitted:
        assert result.output["error"] == "message_unavailable"
        return
    assert not result.is_error
    assert result.output["range"]["include_before_reset"] is permitted
    assert result.output["range"]["contains_before_reset"] is permitted
    expected = ["80"] if name == "get_chat_message" else (["80", "150"] if permitted else ["150"])
    assert [row["message_id"] for row in result.output["messages"]] == expected
    if name != "get_chat_message":
        params = request.call_args.kwargs["params"]
        assert (("min_id", "100") in params) is not permitted
        assert result.output["search_scope"] == ("server" if name == "search_server_history" else "current")
    assert runtime.store.latest_conversation_reset_cutoff() == 100
    assert runtime.store.history(runtime.scope) == []


@pytest.mark.parametrize("include", [None, False])
async def test_interaction_registry_default_reset_behavior(runtime, include):
    runtime.store.record_completed_turn(runtime.scope, 80, "stored old", "reply")
    reset_cutoff(runtime)
    runtime.channel.fetch_message = AsyncMock(return_value=old(80, "히나야 actual old"))
    reg = _public_registry(runtime)
    args = {"order": "oldest_first"}
    if include is not None:
        args["include_before_reset"] = include
    result = await reg.execute(LocalToolCall("1", "find_past_interactions", args))
    assert not result.is_error
    assert result.output["range"]["include_before_reset"] is (include is None)
    assert result.output["range"]["contains_before_reset"] is (include is None)
    if include is None:
        assert result.output["messages"][0]["message_id"] == "80"
    else:
        assert result.output["messages"] == []
        runtime.channel.fetch_message.assert_not_awaited()


async def test_single_cursor_tool_preserves_raw_filters_and_reset_opt_out(runtime):
    reset_cutoff(runtime, 100)
    runtime.messages.extend(old(mid, "needle") for mid in range(80, 130))
    reg = _public_registry(runtime)
    first = await reg.execute(LocalToolCall("1", "get_chat_history", {
        "query": "needle", "include_before_reset": False,
    }))
    assert first.output["next_cursor"]
    cursor = first.output["next_cursor"]
    before = len(runtime.calls)
    bad = await reg.execute(LocalToolCall("2", "continue_chat_history", {
        "cursor": cursor, "include_before_reset": True,
    }))
    assert bad.output["error"] == "invalid_arguments" and len(runtime.calls) == before
    second = await reg.execute(LocalToolCall("3", "continue_chat_history", {"cursor": cursor}))
    assert not second.is_error
    assert second.output["range"]["include_before_reset"] is False
    ids = [int(row["message_id"]) for r in (first, second) for row in r.output["messages"]]
    assert all(mid > 100 for mid in ids)
    assert len(set(ids)) == len(ids)
    other = _public_registry(runtime)
    assert (await other.execute(LocalToolCall("4", "continue_chat_history", {
        "cursor": cursor,
    }))).output["error"] == "invalid_cursor"


@pytest.mark.parametrize("tool", ["search_chat_history", "search_server_history"])
async def test_cursor_tool_preserves_index_scope_and_filters(runtime, tool):
    reset_cutoff(runtime, 50)
    m1, m2 = old(100, "match"), old(80, "match")
    runtime.messages.extend([m1, m2])
    lookup, request = extended_runtime(runtime,
        {"messages": [indexed_hit(m1)], "total_results": 13},
        {"messages": [indexed_hit(m2)], "total_results": 13},
    )
    reg = _public_registry(runtime, client=lookup.client)
    first = await reg.execute(LocalToolCall("1", tool, {
        "query": "match", "include_before_reset": False,
    }))
    assert first.output["next_cursor"]
    later = await reg.execute(LocalToolCall("2", "continue_chat_history", {
        "cursor": first.output["next_cursor"],
    }))
    assert not later.is_error
    params = request.call_args.kwargs["params"]
    assert ("offset", "12") in params and ("content", "match") in params and ("min_id", "50") in params
    assert later.output["range"]["include_before_reset"] is False
    assert later.output["search_scope"] == ("server" if tool == "search_server_history" else "current")
    assert [row["message_id"] for row in later.output["messages"]] == ["80"]


async def test_personal_history_still_after_reset_and_cursor_only(runtime):
    dm = owner_dm(runtime)
    reset_cutoff(runtime, 100)
    runtime.store.record_completed_turn(dm, 80, "old private", "reply")
    for mid in range(101, 112):
        runtime.store.record_completed_turn(dm, mid, f"needle {mid}", "reply")
    reg = _public_registry(runtime)
    bad = await reg.execute(LocalToolCall("0", "search_personal_history", {"include_before_reset": True}))
    assert bad.output["error"] == "invalid_arguments"
    first = await reg.execute(LocalToolCall("1", "search_personal_history", {"sort_order": "asc"}))
    assert first.output["next_cursor"]
    later = await reg.execute(LocalToolCall("2", "continue_chat_history", {"cursor": first.output["next_cursor"]}))
    assert not later.is_error
    ids = [int(row["message_id"]) for r in (first, later) for row in r.output["messages"] if row["role"] == "user"]
    assert ids == list(range(101, 112))
    assert all(r.output["range"]["include_before_reset"] is False for r in (first, later))
    assert not runtime.calls


async def test_message_and_directory_tools_use_fixed_backends(runtime):
    center, neighbor = old(80, "center"), old(90, "neighbor")
    runtime.messages.extend([center, neighbor])
    lookup, request = extended_runtime(runtime)
    async def around(**kwargs):
        yield center
        yield neighbor
    runtime.channel.history.side_effect = around
    reg = _public_registry(runtime, client=lookup.client)
    found = await reg.execute(LocalToolCall("1", "get_chat_message", {
        "message_id": "80", "channel_id": "10", "include_surrounding": True,
    }))
    assert not found.is_error and found.output["backend"] == "around"
    assert [row["message_id"] for row in found.output["messages"]] == ["80", "90"]
    directory = await reg.execute(LocalToolCall("2", "find_chat_channels", {"query": "general"}))
    assert not directory.is_error
    assert [row["channel_id"] for row in directory.output["channels"]] == ["10"]
    request.assert_not_awaited()


@pytest.mark.parametrize("strict,include,expected", [
    (True, None, True),
    (True, False, False),
    (False, None, None),
])
async def test_reset_default_respects_strict_optional_nulls(runtime, strict, include, expected):
    runtime.messages.extend([old(80), old(150)])
    reset_cutoff(runtime)
    reg = _public_registry(runtime)
    result = await reg.execute(LocalToolCall("1", "get_chat_history", {
        "include_before_reset": include,
    }), strict=strict)
    if expected is None:
        assert result.output["error"] == "invalid_arguments"
        assert not runtime.calls
    else:
        assert not result.is_error
        assert result.output["range"]["include_before_reset"] is expected
        assert [row["message_id"] for row in result.output["messages"]] == (
            ["80", "150"] if expected else ["150"]
        )
