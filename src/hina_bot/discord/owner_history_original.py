"""Revalidate one owner-retained message before accessing its live Discord original."""

import discord

from hina_bot.ai.local_tools import LocalToolError

from .private_thread_access import check_private_thread_access, private_thread_member_ids


def _retained(lookup, source, mid):
    lookup._visibility(lookup.message.channel)
    cutoff = lookup.store.latest_conversation_reset_cutoff()
    if not cutoff < mid < lookup.message.id:
        raise LocalToolError('message_unavailable')
    rows = lookup.store.dm_owner_history_page(
        lookup.scope, include_guilds=getattr(lookup.settings, 'public_memory_in_dm', False),
        allowed_guild_ids=getattr(lookup.settings, 'allowed_guild_ids', ()),
        channel_ids=(source.channel_id,), lower=mid - 1, upper=mid + 1,
        oldest=True, query='', limit=1,
    )
    if not rows or rows[0][0] != source or rows[0][1]['message_id'] != str(mid):
        raise LocalToolError('permission_denied')


def _permissions(guild, channel, source, bot_id):
    member, bot = guild.get_member(source.user_id), guild.me
    if member is None or member.id != source.user_id or bot is None or bot.id != bot_id:
        raise LocalToolError('permission_denied')
    for actor in (member, bot):
        perms = channel.permissions_for(actor)
        if perms.view_channel is not True or perms.read_message_history is not True:
            raise LocalToolError('permission_denied')


async def owner_original_channel(lookup, source, mid):
    """Only a previously returned owner locator may drive a cross-guild original read.

    A retained text record is not an authorization to read Discord. Current DM,
    retained-record policy, current guild membership, bot/channel permissions and
    private-thread participation must all be independently satisfied.
    """
    if (lookup.scope.guild_id is not None or source.guild_id is None
            or source.user_id != lookup.scope.user_id or lookup.client is None):
        raise LocalToolError('unsupported_scope')
    _retained(lookup, source, mid)
    guild = lookup.client.get_guild(source.guild_id)
    if guild is None or getattr(guild, 'unavailable', True):
        raise LocalToolError('permission_denied')
    member, bot = guild.get_member(source.user_id), guild.me
    if member is None or member.id != source.user_id or bot is None or bot.id != lookup.bot_id:
        raise LocalToolError('permission_denied')
    channel = guild.get_channel_or_thread(source.channel_id)
    cached = channel is not None
    if channel is None:
        channel = await guild.fetch_channel(source.channel_id)
    if (not isinstance(channel, (discord.TextChannel, discord.Thread))
            or channel.id != source.channel_id
            or getattr(getattr(channel, 'guild', None), 'id', None) != source.guild_id
            or channel.is_nsfw()):
        raise LocalToolError('permission_denied')
    _permissions(guild, channel, source, lookup.bot_id)
    if isinstance(channel, discord.Thread) and channel.type == discord.ChannelType.private_thread:
        members = await private_thread_member_ids(channel)
        check_private_thread_access(channel, guild, source.user_id, lookup.bot_id, members)
    # A policy/membership change during asynchronous channel/thread resolution
    # must not authorize disclosure from a stale snapshot.
    if lookup.client.get_guild(source.guild_id) is not guild or getattr(guild, 'unavailable', True):
        raise LocalToolError('permission_denied')
    current = guild.get_channel_or_thread(source.channel_id)
    if ((cached or current is not None) and current is not channel) or channel.is_nsfw():
        raise LocalToolError('permission_denied')
    _permissions(guild, channel, source, lookup.bot_id)
    _retained(lookup, source, mid)
    return channel


def valid_owner_original(message, source, mid):
    """No adjacent messages, reference expansion, or assistant/third-party originals."""
    return (message is not None and message.id == mid
            and getattr(getattr(message, 'channel', None), 'id', None) == source.channel_id
            and getattr(getattr(message, 'guild', None), 'id', None) == source.guild_id
            and message.author.id == source.user_id and not getattr(message.author, 'bot', False)
            and getattr(message, 'webhook_id', None) is None)
