from types import SimpleNamespace as NS

from hina_bot.discord.interaction_context import build_interaction_context


def user(user_id, name, *, bot=False):
    return NS(id=user_id, display_name=name, name=name, bot=bot)


def test_mentions_and_reply_target_remain_distinct_structural_signals():
    hina = user(99, "히나", bot=True)
    rio = user(200, "리오", bot=True)
    speaker = user(100, "사용자")
    message = NS(
        author=speaker,
        mentions=[rio, hina],
    )
    replied = [{
        "author_user_id": "300",
        "name": "아리스",
        "role": "bot",
    }]

    context = build_interaction_context(message, 99, replied)

    assert context == {
        "speaker": {
            "user_id": "100",
            "name": "사용자",
            "is_bot": False,
            "is_self": False,
        },
        "self": {
            "user_id": "99",
            "name": "히나",
            "is_bot": True,
            "is_self": True,
        },
        "mentions": [{
            "user_id": "200",
            "name": "리오",
            "is_bot": True,
            "is_self": False,
        }, {
            "user_id": "99",
            "name": "히나",
            "is_bot": True,
            "is_self": True,
        }],
        "reply_target": {
            "user_id": "300",
            "name": "아리스",
            "role": "bot",
            "is_self": False,
        },
    }
    assert "addressee" not in context
    assert "action_target" not in context


def test_duplicate_mentions_are_bounded_and_deduplicated():
    hina = user(99, "히나", bot=True)
    message = NS(author=user(100, "사용자"), mentions=[hina, hina])

    context = build_interaction_context(message, 99)

    assert len(context["mentions"]) == 1
    assert context["reply_target"] is None

def test_strict_metadata_can_omit_third_party_mention_names():
    hina = user(99, "히나", bot=True)
    rio = user(200, "리오", bot=True)
    message = NS(author=user(100, "사용자"), mentions=[rio, hina])

    context = build_interaction_context(
        message,
        99,
        include_mention_names=False,
    )

    assert context["mentions"][0]["user_id"] == "200"
    assert context["mentions"][0]["name"] == ""
    assert context["mentions"][1]["user_id"] == "99"
    assert context["mentions"][1]["name"] == "히나"
    assert context["self"] == {
        "user_id": "99",
        "name": "히나",
        "is_bot": True,
        "is_self": True,
    }


def test_third_party_only_mention_keeps_authoritative_self_identity_in_strict_mode():
    rio = user(200, "리오")
    message = NS(author=user(100, "사용자"), mentions=[rio])

    context = build_interaction_context(
        message,
        99,
        include_mention_names=False,
    )

    assert context["self"] == {
        "user_id": "99",
        "name": "",
        "is_bot": True,
        "is_self": True,
    }
    assert context["mentions"] == [{
        "user_id": "200",
        "name": "",
        "is_bot": False,
        "is_self": False,
    }]


def test_trigger_kind_is_only_added_for_a_selected_reply():
    message = NS(author=user(100, "사용자"), mentions=[])

    assert "trigger_kind" not in build_interaction_context(message, 99)
    for kind in ("implicit", "explicit"):
        context = build_interaction_context(message, 99, trigger_kind=kind)
        assert context["trigger_kind"] == kind
        assert context["speaker"]["user_id"] == "100"


def test_current_channel_name_is_live_for_guild_channels_and_threads():
    channel = NS(name="잡담")
    message = NS(author=user(100, "사용자"), guild=NS(id=1), channel=channel)

    assert build_interaction_context(message, 99)["channel_name"] == "잡담"

    # A rename must not depend on stored metadata, and a thread keeps its own name.
    channel.name = "알고리즘"
    assert build_interaction_context(message, 99)["channel_name"] == "알고리즘"
    message.channel = NS(name="스레드 제목", parent=channel)
    assert build_interaction_context(
        message, 99, include_mention_names=False,
    )["channel_name"] == "스레드 제목"


def test_current_channel_name_is_omitted_in_dms_or_when_unavailable():
    message = NS(author=user(100, "사용자"), guild=None, channel=NS(name="DM recipient"))
    assert "channel_name" not in build_interaction_context(message, 99)

    message.guild = NS(id=1)
    for channel in (None, NS(), NS(name=None), NS(name=""), NS(name=" "), NS(name=123)):
        message.channel = channel
        assert "channel_name" not in build_interaction_context(message, 99)


def test_current_channel_name_is_bounded():
    message = NS(
        author=user(100, "사용자"), guild=NS(id=1), channel=NS(name="가" * 101),
    )
    assert build_interaction_context(message, 99)["channel_name"] == "가" * 100
