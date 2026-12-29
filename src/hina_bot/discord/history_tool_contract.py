"""Closed, provider-neutral schemas for the individual history operations."""

from hina_bot.ai.local_tools import LocalToolSpec
from hina_bot.ai.prompts import load_prompt

from .extended_history_lookup import HAS, ID_FILTERS, TEXT_FILTERS

_ID = {'type': 'string', 'pattern': '^[0-9]{1,19}$'}
_IDS = {'type': 'array', 'items': _ID, 'minItems': 1, 'maxItems': 5}
_QUERY = {'type': 'string', 'maxLength': 200}
_DATES = {
    'start_at': {'type': 'string', 'maxLength': 40,
                 'description': 'Inclusive ISO 8601 timestamp with timezone'},
    'end_at': {'type': 'string', 'maxLength': 40,
               'description': 'Exclusive ISO 8601 timestamp with timezone'},
}
_RESET = {'include_before_reset': {
    'type': 'boolean', 'default': True,
    'description': 'Default true for explicit live lookup; false restricts to after reset',
}}
_PERIOD = {'query': _QUERY, **_DATES, 'before_message_id': _ID}
_LIVE = {**_PERIOD, **_RESET, 'author_user_ids': _IDS, 'channel_ids': _IDS}
_SORT_ORDER = {'type': 'string', 'enum': ['asc', 'desc'], 'description': 'Default desc'}
_INDEX = {
    **_PERIOD, **_RESET, **{key: _IDS for key in ID_FILTERS},
    'has': {'type': 'array', 'items': {'type': 'string', 'enum': list(HAS)},
            'minItems': 1, 'maxItems': 5},
    **{key: {'type': 'string', 'minLength': 1, 'maxLength': 200} for key in TEXT_FILTERS},
    'sort_by': {'type': 'string', 'enum': ['timestamp', 'relevance'], 'description': 'Default timestamp'},
    'sort_order': _SORT_ORDER,
}


def _spec(name, filename, properties, required=()):
    parameters = {'type': 'object', 'properties': properties, 'additionalProperties': False}
    if required:
        parameters['required'] = list(required)
    return LocalToolSpec(name, load_prompt(filename).strip(), parameters)


CHAT_HISTORY_TOOL = _spec('get_chat_history', 'chat_history_tool.md', {
    **_LIVE,
    'has': {'type': 'array', 'items': {'type': 'string', 'enum': ['image', 'sound', 'file']},
            'minItems': 1, 'maxItems': 3},
})
INDEXED_HISTORY_TOOL = _spec('search_chat_history', 'indexed_history_tool.md', {
    **_INDEX, 'channel_ids': _IDS,
})
SERVER_HISTORY_TOOL = _spec('search_server_history', 'server_history_tool.md', _INDEX)
MESSAGE_HISTORY_TOOL = _spec('get_chat_message', 'chat_message_tool.md', {
    'message_id': _ID, 'channel_id': _ID,
    'include_surrounding': {'type': 'boolean', 'default': False},
    **_RESET,
}, ('message_id',))
CHANNEL_DIRECTORY_TOOL = _spec('find_chat_channels', 'chat_channels_tool.md', {'query': _QUERY})
PERSONAL_HISTORY_TOOL = _spec('search_personal_history', 'personal_history_tool.md', {
    **_PERIOD, 'channel_ids': _IDS, 'sort_order': _SORT_ORDER,
})
CONTINUE_HISTORY_TOOL = _spec('continue_chat_history', 'history_continue_tool.md', {
    'cursor': {'type': 'string', 'minLength': 1, 'maxLength': 64},
}, ('cursor',))
INTERACTION_HISTORY_TOOL = _spec('find_past_interactions', 'interaction_history_tool.md', {
    'order': {'type': 'string', 'enum': ['oldest_first', 'latest_first'],
              'description': 'Default latest_first'},
    'scope': {'type': 'string', 'enum': ['current', 'accessible'],
              'description': 'Default current'},
    'limit': {'type': 'integer', 'minimum': 1, 'maximum': 5,
              'description': 'Maximum exchanges; default 3'},
    **_DATES, **_RESET,
})

COMMON_TOOLS = (CHAT_HISTORY_TOOL, INTERACTION_HISTORY_TOOL, MESSAGE_HISTORY_TOOL,
                CONTINUE_HISTORY_TOOL)
GUILD_TOOLS = (INDEXED_HISTORY_TOOL, SERVER_HISTORY_TOOL, CHANNEL_DIRECTORY_TOOL)
DM_TOOLS = (PERSONAL_HISTORY_TOOL,)
ALL_HISTORY_TOOLS = (*COMMON_TOOLS, *GUILD_TOOLS, *DM_TOOLS)
# Modes are private backend selectors, never exposed in the declarations.
BACKEND_BY_NAME = {
    CHAT_HISTORY_TOOL.name: 'history',
    INTERACTION_HISTORY_TOOL.name: 'interaction',
    MESSAGE_HISTORY_TOOL.name: 'message',
    CONTINUE_HISTORY_TOOL.name: 'cursor',
    INDEXED_HISTORY_TOOL.name: 'indexed',
    SERVER_HISTORY_TOOL.name: 'indexed',
    CHANNEL_DIRECTORY_TOOL.name: 'channels',
    PERSONAL_HISTORY_TOOL.name: 'owner',
}
TOOL_BY_BACKEND = {
    'history': CHAT_HISTORY_TOOL,
    'interaction': INTERACTION_HISTORY_TOOL,
    'message': MESSAGE_HISTORY_TOOL,
    'around': MESSAGE_HISTORY_TOOL,
    'indexed': INDEXED_HISTORY_TOOL,
    'channels': CHANNEL_DIRECTORY_TOOL,
    'owner': PERSONAL_HISTORY_TOOL,
    'cursor': CONTINUE_HISTORY_TOOL,
    'unknown': CHAT_HISTORY_TOOL,
}
# Legacy names are recognized for safe correction hints only, not accepted.
LEGACY_INTERACTION_KEYS = {'interaction_order', 'interaction_scope', 'interaction_limit'}
KNOWN_HISTORY_FIELDS = set().union(
    *(tool.parameters['properties'].keys() for tool in ALL_HISTORY_TOOLS),
    LEGACY_INTERACTION_KEYS, {'mode', 'search_scope', 'around_message_id'},
)


def argument_detail(tool, args, *, mode):
    """Use only declared names and fixed diagnostics; never echo input values."""
    fields = set(args) if isinstance(args, dict) else set()
    allowed = set(tool.parameters['properties'])
    parts = [f'tool={tool.name}', f'mode={mode}', 'allowed_fields=' + ','.join(sorted(allowed))]
    incompatible = sorted((fields & KNOWN_HISTORY_FIELDS) - allowed)
    if incompatible:
        parts.append('unsupported_fields=' + ','.join(incompatible))
    if fields - KNOWN_HISTORY_FIELDS:
        parts.append('unknown_fields_present=true')
    required = set(tool.parameters.get('required', ()))
    if required - fields:
        parts.append('missing_fields=' + ','.join(sorted(required - fields)))
    for field in sorted(fields & allowed):
        schema = tool.parameters['properties'][field]
        constraint = '|'.join(schema['enum']) if 'enum' in schema else schema['type']
        if schema['type'] == 'array':
            constraint += '[' + schema['items']['type'] + ']'
        if 'minimum' in schema:
            constraint += f" ({schema['minimum']}..{schema['maximum']})"
        if 'maxLength' in schema:
            constraint += f" (maxLength={schema['maxLength']})"
        parts.append(f'{field}: {constraint}')
    alternatives = fields - allowed
    if alternatives & (LEGACY_INTERACTION_KEYS | {'order', 'scope', 'limit'}):
        parts.append('alternative_tool=find_past_interactions(order,scope,limit,'
                     'include_before_reset,start_at,end_at)')
    if alternatives & {'message_id', 'around_message_id', 'include_surrounding'}:
        parts.append('alternative_tool=get_chat_message(message_id,channel_id,include_surrounding)')
    if alternatives & {'sort_by', 'sort_order', 'search_scope', *ID_FILTERS, *TEXT_FILTERS}:
        parts.append('alternative_tools=search_chat_history,search_server_history,search_personal_history')
    if 'cursor' in alternatives or tool is CONTINUE_HISTORY_TOOL:
        parts.append('cursor_constraints=continue_chat_history(cursor),request_local,unchanged_filters')
    if 'mode' in alternatives:
        parts.append('select_operation_by_tool_name_not_mode')
    if mode == 'owner':
        parts.append('retained_history_after_reset_only')
    return '; '.join(parts)
