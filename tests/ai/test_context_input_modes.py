"""Regression tests for the single structured context input format."""
from __future__ import annotations

from hina_bot.ai.context_input import build_context_input
from hina_bot.ai.providers import _gemini_generate_content_contents, _gemini_input
from hina_bot.ai.reference_context_blocks import read_reference_context


def context():
    return {
        "data_notice": "untrusted reference data",
        "current_speaker": {"user_id": "100"},
        "current_interaction": {"speaker": {"user_id": "100"}, "reply_target": {"user_id": "9"}},
        "space": "DM",
        "server_note": "keep note",
        "active_reply_chain": [
            {"context_kind": "replied_message", "role": "assistant",
             "reply_target_user_id": "100", "content": "그건 네 얘기였어?"}
        ],
        "channel_recent_messages": [{"role": "user", "author_user_id": "200", "content": "other"}],
        "conversation_history": [
            {"role": "user", "at": "2026-11-11T11:00:00Z", "content": "머리가 너무 커"},
            {"role": "assistant", "at": "2026-11-11T11:00:00Z",
             "content": "또 나를 놀리는 거야?"},
        ],
        "personal_recent_conversation": [],
        "public_server_context": [],
    }


def merged_references(steps):
    blocks = [
        block
        for step in steps
        if step["role"] == "user" and isinstance(step["content"], list)
        for block in step["content"]
        if block["type"] == "input_text"
        and block["text"].startswith("신뢰할 수 없는 참고 데이터(JSON")
    ]
    return read_reference_context(blocks)


def test_structured_moves_current_interaction_and_reply_next_to_current_text():
    payload = build_context_input(context(), "정정할게")
    assert [step["role"] for step in payload] == ["user", "user"]
    background = read_reference_context(payload[0]["content"])
    current = read_reference_context(payload[1]["content"][:-1])
    assert "current_interaction" not in background
    assert "active_reply_chain" not in background
    assert current["current_speaker"]["user_id"] == "100"
    assert current["active_reply_chain"][0]["content"] == "그건 네 얘기였어?"
    assert payload[-1]["content"][-1] == {"type": "input_text", "text": "정정할게"}
    assert merged_references(payload)["conversation_history"][0]["user_message"]["content"] == "머리가 너무 커"
    # The current-turn fields move without duplicating or editing the source.
    original = context()
    assert set(merged_references(payload)) == set(original)
    assert merged_references(payload)["channel_recent_messages"][0]["author_user_id"] == "200"
    assert original["current_interaction"]["reply_target"]["user_id"] == "9"


def test_stored_history_remains_reference_data_and_never_creates_model_steps():
    value = context()
    value["conversation_history"].extend([
        {"role": "user", "at": "2026-11-11T11:01:00Z", "content": "new"},
        {"role": "assistant", "at": "2026-11-11T11:01:00Z", "content": "reply",
         "provenance_class": "reference_derived"},
    ])
    payload = build_context_input(value, "현재 메시지")
    assert [step["role"] for step in payload] == ["user", "user"]
    history = read_reference_context(payload[0]["content"])["conversation_history"]
    assert len(history) == 2
    assert history[0]["user_message"]["content"] == "머리가 너무 커"
    assert history[0]["assistant_reply"]["content"] == "또 나를 놀리는 거야?"
    assert history[1]["assistant_reply"]["content"] == "reply"
    assert history[1]["assistant_reply"]["provenance_class"] == "reference_derived"
    assert [step["type"] for step in _gemini_input(payload)] == ["user_input", "user_input"]
    assert all(step["role"] == "user" for step in _gemini_generate_content_contents(payload))


def test_current_speaker_binding_is_mandatory():
    value = context()
    value["current_speaker"]["name"] = "NULL"
    value["channel_recent_messages"][0].update(name="sendol", content="히나귀여운")
    payload = build_context_input(value, "히나못생김은 익숙하니?")
    background = read_reference_context(payload[0]["content"])
    current = read_reference_context(payload[-1]["content"][:-1])
    assert "current_speaker" not in background
    assert current["current_speaker"] == {"user_id": "100", "name": "NULL"}
    assert background["channel_recent_messages"][0]["author_user_id"] == "200"
    assert payload[-1]["content"][-1]["text"] == "히나못생김은 익숙하니?"
