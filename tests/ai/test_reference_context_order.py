"""Keep recent conversation context close to the current utterance."""

from copy import deepcopy
from unittest import TestCase

from hina_bot.ai.context_input import build_context_input
from hina_bot.ai.dialogue_context import project_dialogue_context
from hina_bot.ai.reference_context_blocks import (
    PDFReferenceText,
    read_reference_context,
)


class ReferenceContextOrderTests(TestCase):
    def test_recent_channel_is_last_for_implicit_and_explicit_references(self):
        for explicit_reply in (False, True):
            with self.subTest(explicit_reply=explicit_reply):
                question = {
                    "message_id": "10", "role": "user", "author_user_id": "1",
                    "content": "어제 얘기했었나?",
                }
                answer = {
                    "message_id": "11", "role": "assistant", "author_user_id": "2",
                    "reply_target_user_id": "1", "reply_to_message_id": "10",
                    "content": "응, 어제 저녁에 이야기했어. 기억 안 나?",
                    "context_kind": "speaker_thread",
                }
                context = {
                    "data_notice": "untrusted",
                    "current_speaker": {"user_id": "1", "name": "speaker"},
                    "current_interaction": {"reply_target": {"user_id": "1"}}
                    if explicit_reply else {"reply_target": None},
                    "space": "server",
                    "channel_recent_messages": (
                        [answer] if explicit_reply else [question, answer]
                    ),
                    "active_reply_chain": [question] if explicit_reply else [],
                    "personal_recent_conversation": [{"user": "old", "hina": "old answer"}],
                    "structured_full_memory": [{"content": "memory"}],
                    "lore_reference": [],
                    "available_custom_emojis": [],
                }
                before = deepcopy(context)
                utterance = "그거 잊고 있었어" if explicit_reply else "아, 맞다"
                background, final = build_context_input(context, utterance)

                self.assertEqual([background["role"], final["role"]], ["user", "user"])
                parts = background["content"]
                self.assertIn('"personal_recent_conversation":', parts[-2]["text"])
                self.assertIn('"channel_recent_messages":', parts[-1]["text"])
                self.assertTrue(isinstance(parts[-1], PDFReferenceText))
                self.assertEqual(final["content"][-1], {
                    "type": "input_text", "text": utterance,
                })
                self.assertIs(type(final["content"][-2]), dict)
                current = read_reference_context(final["content"][:-1])
                background_context = read_reference_context(parts)
                self.assertEqual(current["active_reply_chain"], context["active_reply_chain"])
                self.assertFalse(set(current) & set(background_context))
                self.assertEqual(
                    {**background_context, **current}, project_dialogue_context(before),
                )
                self.assertEqual(context, before)
