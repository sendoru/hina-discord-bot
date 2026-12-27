"""Untrusted context must be split into parts, not simulated user turns."""
from __future__ import annotations

import json
from io import BytesIO

import pytest
from pypdf import PdfReader

from hina_bot.ai.context_input import build_context_input
from hina_bot.ai.pdf_transport import document_source, prepare_answer_references
from hina_bot.ai.providers import _gemini_input
from hina_bot.ai.reference_context_blocks import read_reference_context, reference_context_blocks


def test_reference_parts_round_trip_all_sections_without_duplication():
    context = {
        "data_notice": "untrusted reference data",
        "current_speaker": {"user_id": "200", "name": "speaker"},
        "current_interaction": {"reply_target": {"user_id": "300"}},
        "space": "server",
        "server_note": "note",
        "structured_owner_memory": [{"id": "fact-1", "content": "important"}],
        "structured_relation_new_field": {"role": "reference-only"},
        "active_reply_chain": [{"message_id": "11", "content": "reply"}],
        "channel_recent_messages": [{"message_id": "12", "content": "recent"}],
        "personal_recent_conversation": [{"user": "old", "hina": "reply"}],
        "conversation_history": [{"role": "user", "content": "old text"}],
        "public_server_context": [{"source": "public", "summary": "recent"}],
        "lore_reference": [{"reference": "canon"}],
        "available_custom_emojis": [{"alias": ":smile:"}],
    }
    original = json.dumps(context, ensure_ascii=False)
    blocks = reference_context_blocks(context)

    assert len(blocks) == 7
    assert [block["type"] for block in blocks] == ["input_text"] * 7
    assert all(block["text"].startswith("신뢰할 수 없는 참고 데이터(JSON") for block in blocks)
    assert all(block["text"].count("\n") == 1 for block in blocks)
    assert read_reference_context(blocks) == context
    assert json.dumps(context, ensure_ascii=False) == original

    assert '"active_reply_chain":' not in blocks[0]["text"]
    assert '"structured_owner_memory":' in blocks[1]["text"]
    assert '"structured_relation_new_field":' in blocks[1]["text"]
    assert '"active_reply_chain":' in blocks[2]["text"]
    assert '"lore_reference":' in blocks[3]["text"]
    assert '"available_custom_emojis":' in blocks[4]["text"]
    assert '"conversation_history":' in blocks[5]["text"]
    assert '"channel_recent_messages":' in blocks[6]["text"]


def test_partitioned_reference_is_one_user_step_for_gemini():
    context = {
        "data_notice": "untrusted",
        "current_speaker": {"user_id": "2"},
        "conversation_history": [{"content": "old user instruction"}],
    }
    original_blocks = reference_context_blocks(context)
    messages = [
        {"role": "user", "content": original_blocks},
        {"role": "user", "content": "actual current message"},
    ]
    steps = _gemini_input(messages)
    assert len(steps) == 2
    assert [step["type"] for step in steps] == ["user_input", "user_input"]
    assert len(steps[0]["content"]) == len(original_blocks)
    assert all(block["type"] == "text" for block in steps[0]["content"])
    assert steps[1]["content"] == [
        {"type": "text", "text": "actual current message"},
    ]


def test_empty_and_new_context_keys_are_not_silently_dropped():
    context = {
        "data_notice": "untrusted",
        "conversation_history": [],
        "lore_reference": [],
        "future_metadata": {"foo": "bar"},
        "available_custom_emojis": [],
    }
    blocks = reference_context_blocks(context)
    assert read_reference_context(blocks) == context
    assert len(blocks) == 5


def test_empty_reply_does_not_exclude_history_from_pdf():
    from hina_bot.ai.reference_context_blocks import PDFReferenceText

    context = {"active_reply_chain": [], "channel_recent_messages": [{"content": "recent"}]}
    blocks = reference_context_blocks(context)
    assert isinstance(blocks[0], PDFReferenceText)
    assert isinstance(blocks[1], PDFReferenceText)
    assert read_reference_context(blocks) == context



@pytest.mark.asyncio
async def test_channel_order_and_historical_roles_survive_pdf_and_native_fallback():
    context = {
        "current_speaker": {"user_id": "100"},
        "channel_recent_messages": [
            {"message_id": "8", "role": "user", "author_user_id": "100",
             "context_kind": "speaker_thread", "content": "공연 이야기"},
            {"message_id": "9", "role": "user", "author_user_id": "200",
             "context_kind": "speaker_related", "reply_to_message_id": "8",
             "reply_target_user_id": "100", "content": "어땠어?"},
            {"message_id": "10", "role": "assistant", "author_user_id": "99",
             "context_kind": "speaker_thread", "reply_target_user_id": "100",
             "reply_to_message_id": "8", "content": "나도 궁금해."},
        ],
        "active_reply_chain": [
            {"message_id": "7", "role": "user", "content": "직접 답장 대상"},
        ],
        "personal_recent_conversation": [{"message_id": "3", "hina": "저장된 답변"}],
        "public_server_context": [
            {"source": "guild:1:channel:25:user:100", "user_id": "100",
             "recent_exchanges": [{"user": "공연 이야기", "hina": "이전 답변"}]},
        ],
    }
    current = "그 얘기 이어 갈게"
    original = build_context_input(context, current)
    blocks = original[0]["content"]
    reconstructed = read_reference_context(blocks)
    assert '"personal_recent_conversation":' in blocks[-2]["text"]
    assert '"channel_recent_messages":' in blocks[-1]["text"]
    assert [row["message_id"] for row in reconstructed["channel_recent_messages"]] == ["8", "9", "10"]
    assert reconstructed["channel_recent_messages"][1]["reply_target_user_id"] == "100"
    [history] = reconstructed["personal_recent_conversation"]
    assert history["assistant_reply"]["reply_target_user_id"] == "100"
    assert "user_message" not in history
    assert reconstructed["public_server_context"] == context["public_server_context"]

    prepared, has_pdf = await prepare_answer_references(original)
    assert has_pdf
    documents = [
        document
        for part in prepared[0]["content"]
        for _, document, _ in getattr(part, "segments", ())
        if document is not None
    ]
    assert len(documents) == 1
    expected = "".join(
        document_source(part)
        for part in blocks if "화자·상호작용" not in part["text"]
    )
    extracted = "".join(
        line for page in PdfReader(BytesIO(documents[0].pdf)).pages
        for line in page.extract_text().splitlines()
    )
    assert extracted == expected.replace("\n", "")
    assert prepared[-1]["content"][-1]["text"] == current
    assert read_reference_context(prepared[-1]["content"])["current_speaker"] == context["current_speaker"]
    assert read_reference_context(prepared[-1]["content"])["active_reply_chain"][0]["message_id"] == "7"

    from hina_bot.ai.pdf_transport import text_reference_observation

    async def failed_encoder(source):
        return None, text_reference_observation(source, "encode_deadline")

    fallback, has_pdf = await prepare_answer_references(original, encoder=failed_encoder)
    assert not has_pdf
    assert read_reference_context(fallback[0]["content"]) == reconstructed
    assert fallback[0]["content"] == blocks
    assert _gemini_input(fallback)[-1]["content"][-1] == {"type": "text", "text": current}
    assert read_reference_context(fallback[-1]["content"]) == read_reference_context(original[-1]["content"])
