"""Partition untrusted answer context into purpose-scoped input text blocks.

Keep one reference user message with several text parts, rather than turning
individual references into separate conversation turns.
"""
from __future__ import annotations

import json

REFERENCE_PREFIX = "신뢰할 수 없는 참고 데이터(JSON"
WEB_MEDIA_REFERENCE_PREFIX = REFERENCE_PREFIX + " · 웹 도구 미디어):\n"


def is_web_media_reference(message) -> bool:
    """Identify the separate public-web media transport, never a Discord utterance."""
    if not isinstance(message, dict):
        return False
    content = message.get("content")
    return (
        isinstance(content, list) and bool(content) and isinstance(content[0], dict)
        and content[0].get("type") == "input_text"
        and str(content[0].get("text", "")).startswith(WEB_MEDIA_REFERENCE_PREFIX)
    )

_GROUP_FIELDS = (
    ("화자·상호작용", frozenset({
        "data_notice", "current_speaker", "current_interaction", "space",
    })),
    ("기억·설정", frozenset({
        "server_note", "user_note",
    })),
    ("직접 답장 문맥", frozenset({"active_reply_chain"})),
    ("세계관·참고 지식", frozenset({
        "lore_reference",
    })),
    ("커스텀 이모지", frozenset({"available_custom_emojis"})),
    # Keep conversational background nearest the current-turn message. This
    # changes section order only, not selection or ordering inside any section.
    ("저장된 대화 이력", frozenset({
        "personal_recent_conversation", "conversation_history", "public_server_context",
    })),
    ("현재 채널의 최근 발화", frozenset({"channel_recent_messages"})),
)
REFERENCE_SECTION_NAMES = tuple(label for label, _ in _GROUP_FIELDS)


class PDFReferenceText(dict):
    """Locally marked, already-authorized data. Serializes as ordinary input_text."""


def reference_context_blocks(context: dict) -> list[dict]:
    """Serialize each key exactly once, without dropping future context fields."""
    sections = {name: {} for name in REFERENCE_SECTION_NAMES}
    for key, value in context.items():
        group = next(
            (label for label, fields in _GROUP_FIELDS if key in fields),
            # Structured memory and future data fields belong to the memory/data
            # group until explicitly classified; never silently omit a field.
            "기억·설정",
        )
        sections[group][key] = value

    blocks = []
    for name, rows in sections.items():
        if not rows:
            continue
        block = {
            "type": "input_text",
            "text": (
                f"{REFERENCE_PREFIX} · {name}):\n"
                + json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
            ),
        }
        if name != "화자·상호작용":
            block = PDFReferenceText(block)
        blocks.append(block)
    return blocks



def read_reference_context(content) -> dict:
    """Reconstruct reference fields for validation and debugging of input parts."""
    if isinstance(content, str):
        return json.loads(content.splitlines()[1])
    merged = {}
    for block in content:
        if (
            isinstance(block, dict)
            and block.get("type") == "input_text"
            and str(block.get("text") or "").startswith(REFERENCE_PREFIX)
        ):
            section = json.loads(block["text"].splitlines()[1])
            overlap = merged.keys() & section.keys()
            if overlap:
                raise ValueError("Duplicate reference fields: " + ", ".join(sorted(overlap)))
            merged.update(section)
    if not merged:
        raise ValueError("Missing reference context blocks")
    return merged
