"""Recognize raw tool protocol in visible prose, without interpreting it."""

import re

from hina_bot.discord.message_split import MESSAGE_SPLIT_DELIMITER

_TOOL_PROTOCOL = re.compile(
    r"</?(?:tool_calls?|function_calls?|arg_key|arg_value)(?=[\s/>]|$)"
    r"|<function=|<\|(?:tool_calls?|function_calls?)\|>|\[TOOL_CALLS\]",
    re.IGNORECASE,
)
_LITERAL_TEXT = re.compile(
    r"^ {0,3}(?P<fence>`{3,})[^`\r\n]*\r?\n[\s\S]*?"
    r"^ {0,3}(?P=fence)`*[ \t]*(?=\r?$)"
    r"|^ {0,3}(?P<tilde>~{3,})[^\r\n]*\r?\n[\s\S]*?"
    r"^ {0,3}(?P=tilde)~*[ \t]*(?=\r?$)"
    rf"|^ {{0,3}}>>>[ \t][\s\S]*?(?=^[ \t]*{re.escape(MESSAGE_SPLIT_DELIMITER)}[ \t]*\r?$|\Z)"
    r"|^ {0,3}>[ \t][^\r\n]*"
    r"|(?<![\\`])(?P<inline>`+)(?!`)[^\r\n]+?(?<!`)(?P=inline)(?!`)"
    r"""|(?<!\w)(?:"[^"\r\n]+"|'[^'\r\n]+'|“[^”\r\n]+”|‘[^’\r\n]+’)""",
    re.MULTILINE,
)


class RawToolProtocolError(RuntimeError):
    """The model's output still contains raw tool protocol after regeneration."""


def contains_raw_tool_protocol(text: str) -> bool:
    if not _TOOL_PROTOCOL.search(text):
        return False
    start = 0
    for literal in _LITERAL_TEXT.finditer(text):
        if _TOOL_PROTOCOL.search(text, start, literal.start()):
            return True
        start = literal.end()
    return bool(_TOOL_PROTOCOL.search(text, start))
