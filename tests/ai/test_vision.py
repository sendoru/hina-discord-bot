import base64
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from hina_bot.ai.prompts import load_prompt
from hina_bot.ai.providers import _gemini_input
from hina_bot.ai.reference_context_blocks import reference_context_blocks
from hina_bot.ai.vision import (
    CURRENT_VISUAL_INPUTS,
    HINA_VISUAL_REFERENCE_LABEL,
    VISION_INPUT_POLICY,
    VISION_REQUEST_ACTIVE,
    VisionClient,
    VisualInput,
    _load_hina_reference_images,
)


@pytest.mark.asyncio
async def test_vision_client_adds_images_only_for_active_answer():
    create = AsyncMock(return_value=NS(status="completed"))
    raw = NS(responses=NS(create=create), close=AsyncMock(), provider_name="openai")
    client = VisionClient(raw)
    visual = VisualInput(b"\x89PNG\r\n\x1a\nabc", "image/png", "attachment", "test.png")

    visual_token = CURRENT_VISUAL_INPUTS.set((visual,))
    active_token = VISION_REQUEST_ACTIVE.set(True)
    try:
        await client.responses.create(
            model="test",
            instructions="base policy",
            input=[{"role": "user", "content": "이거 뭐야?"}],
        )
    finally:
        VISION_REQUEST_ACTIVE.reset(active_token)
        CURRENT_VISUAL_INPUTS.reset(visual_token)

    kwargs = create.await_args.kwargs
    assert VISION_INPUT_POLICY.strip() in kwargs["instructions"]
    content = kwargs["input"][-1]["content"]
    assert content[0] == {"type": "input_text", "text": "이거 뭐야?"}
    assert content[1]["type"] == "input_text"
    assert "첨부 이미지" in content[1]["text"]
    assert content[2]["type"] == "input_image"
    assert content[2]["image_url"].startswith("data:image/png;base64,")


@pytest.mark.asyncio
async def test_vision_client_keeps_visual_only_turn_textless():
    create = AsyncMock(return_value=NS(status="completed"))
    raw = NS(responses=NS(create=create), close=AsyncMock(), provider_name="openai")
    client = VisionClient(raw)
    visual = VisualInput(b"image", "image/png", "sticker", "hina")

    visual_token = CURRENT_VISUAL_INPUTS.set((visual,))
    active_token = VISION_REQUEST_ACTIVE.set(True)
    try:
        await client.responses.create(
            model="test",
            instructions="base policy",
            input=[{"role": "user", "content": ""}],
        )
    finally:
        VISION_REQUEST_ACTIVE.reset(active_token)
        CURRENT_VISUAL_INPUTS.reset(visual_token)

    content = create.await_args.kwargs["input"][-1]["content"]
    assert content[0]["type"] == "input_text"
    assert "스티커" in content[0]["text"]
    assert content[1]["type"] == "input_image"
    assert all(
        block.get("text") != "이 이미지를 봐줘."
        for block in content
        if block.get("type") == "input_text"
    )


@pytest.mark.asyncio
async def test_vision_client_prefers_validated_remote_uri_over_inline_base64():
    create = AsyncMock(return_value=NS(status="completed"))
    raw = NS(
        responses=NS(create=create),
        close=AsyncMock(),
        provider_name="gemini",
    )
    client = VisionClient(raw)
    visual = VisualInput(
        b"\x89PNG\r\n\x1a\nabc",
        "image/png",
        "attachment",
        "test.png",
        uri="https://cdn.discordapp.com/attachments/1/2/test.png?ex=signed",
    )

    visual_token = CURRENT_VISUAL_INPUTS.set((visual,))
    active_token = VISION_REQUEST_ACTIVE.set(True)
    try:
        await client.responses.create(
            model="test",
            instructions="base policy",
            input=[{"role": "user", "content": "이거 뭐야?"}],
        )
    finally:
        VISION_REQUEST_ACTIVE.reset(active_token)
        CURRENT_VISUAL_INPUTS.reset(visual_token)

    content = create.await_args.kwargs["input"][-1]["content"]
    assert content[2]["image_url"].startswith("https://cdn.discordapp.com/")
    assert "base64" not in content[2]["image_url"]


@pytest.mark.asyncio
async def test_vision_client_delivers_sampled_animation_bytes_not_original_uri():
    create = AsyncMock(return_value=NS(status="completed"))
    raw = NS(
        responses=NS(create=create, media_support=AsyncMock(return_value={"image": True})),
        close=AsyncMock(), provider_name="openrouter",
    )
    client = VisionClient(raw)
    visual = VisualInput(
        b"\x89PNG\r\n\x1a\nabc", "image/png", "attachment", "reaction.gif",
        uri="https://cdn.discordapp.com/attachments/1/2/reaction.gif",
        animation_frame_count=4,
    )
    visual_token = CURRENT_VISUAL_INPUTS.set((visual,))
    active_token = VISION_REQUEST_ACTIVE.set(True)
    try:
        await client.responses.create(
            model="test", instructions="base policy",
            input=[{"role": "user", "content": "이거 뭐야?"}],
        )
    finally:
        VISION_REQUEST_ACTIVE.reset(active_token)
        CURRENT_VISUAL_INPUTS.reset(visual_token)
    content = create.await_args.kwargs["input"][-1]["content"]
    assert "4프레임" in content[1]["text"]
    assert content[2]["image_url"] == visual.data_url()


@pytest.mark.asyncio
async def test_vision_client_does_not_modify_summary_requests():
    create = AsyncMock(return_value=NS(status="completed"))
    raw = NS(responses=NS(create=create), close=AsyncMock())
    client = VisionClient(raw)
    token = CURRENT_VISUAL_INPUTS.set((
        VisualInput(b"\xff\xd8\xffabc", "image/jpeg", "emoji", "hina_test"),
    ))
    try:
        await client.responses.create(
            model="test", instructions="summary", input="plain summary payload"
        )
    finally:
        CURRENT_VISUAL_INPUTS.reset(token)

    kwargs = create.await_args.kwargs
    assert kwargs["input"] == "plain summary payload"
    assert kwargs["instructions"] == "summary"


@pytest.mark.asyncio
async def test_historical_visual_precedes_reply_context_and_current_request():
    create = AsyncMock(return_value=NS(status="completed"))
    raw = NS(responses=NS(create=create), close=AsyncMock(), provider_name="openai")
    client = VisionClient(raw)
    recent = VisualInput(
        b"\x89PNG\r\n\x1a\nold",
        "image/png",
        "attachment",
        "mushroom.png",
        context_kind="recent_channel_message",
        reference_strength="passive_recent",
        message_id="100",
        author_name="A",
        author_user_id="1",
        message_content="버섯 씌워놨어",
    )
    reply_context = (
        '신뢰할 수 없는 참고 데이터(JSON):\n'
        '{"channel_recent_messages":[{"message_id":"101",'
        '"context_kind":"replied_message","content":"이 이미지 말이야"}]}'
    )
    visual_token = CURRENT_VISUAL_INPUTS.set((recent,))
    active_token = VISION_REQUEST_ACTIVE.set(True)
    try:
        await client.responses.create(
            model="test",
            instructions="base policy",
            input=[
                {"role": "user", "content": reply_context},
                {"role": "user", "content": "히나야 무슨 뜻이야?"},
            ],
        )
    finally:
        VISION_REQUEST_ACTIVE.reset(active_token)
        CURRENT_VISUAL_INPUTS.reset(visual_token)

    messages = create.await_args.kwargs["input"]
    assert len(messages) == 2
    reference_blocks = messages[0]["content"]
    assert reference_blocks[0] == {"type": "input_text", "text": reply_context}
    assert "\"message_id\":\"100\"" in reference_blocks[2]["text"]
    assert "버섯 씌워놨어" in reference_blocks[2]["text"]
    assert reference_blocks[4]["type"] == "input_image"
    assert messages[1] == {"role": "user", "content": "히나야 무슨 뜻이야?"}


@pytest.mark.asyncio
async def test_gemini_reply_image_is_reference_not_another_user_turn():
    create = AsyncMock(return_value=NS(status="completed"))
    raw = NS(responses=NS(create=create), close=AsyncMock(), provider_name="gemini")
    client = VisionClient(raw)
    reply_image = VisualInput(
        b"old image", "image/png", "attachment", "stamp.png",
        context_kind="replied_message", reference_strength="explicit_reply",
        message_id="100", author_name="another user", author_user_id="200",
        message_content="서류에 찍을 도장을 하나 샀는데 어때?",
    )
    current_emoji = VisualInput(
        b"new image", "image/png", "emoji", "reaction",
        context_kind="current_message", message_id="101",
        author_name="current user", author_user_id="300",
    )
    context = (
        '신뢰할 수 없는 참고 데이터(JSON):\\n'
        '{"active_reply_chain":[{"message_id":"100","author_user_id":"200",'
        '"content":"서류에 찍을 도장을 하나 샀는데 어때?",'
        '"context_kind":"replied_message"}]}'
    )
    token = CURRENT_VISUAL_INPUTS.set((reply_image, current_emoji))
    active = VISION_REQUEST_ACTIVE.set(True)
    try:
        await client.responses.create(
            model="gemini-3.5-flash-lite",
            instructions="base policy",
            input=[
                {"role": "user", "content": context},
                {"role": "user", "content": "이거 어때?"},
            ],
        )
    finally:
        VISION_REQUEST_ACTIVE.reset(active)
        CURRENT_VISUAL_INPUTS.reset(token)

    messages = create.await_args.kwargs["input"]
    assert len(messages) == 2
    assert messages[0]["role"] == messages[1]["role"] == "user"
    reference = messages[0]["content"]
    assert reference[0]["text"] == context
    assert '"author_user_id":"200"' in reference[2]["text"]
    assert "도장을 하나 샀는데" in reference[2]["text"]
    assert reference[4]["type"] == "input_image"
    assert reference[4]["resolution"] == "high"
    current = messages[1]["content"]
    assert current[0] == {"type": "input_text", "text": "이거 어때?"}
    assert current[2]["type"] == "input_image"
    assert current[2]["resolution"] == "low"

    gemini_steps = _gemini_input(messages)
    assert len(gemini_steps) == 2
    assert all(step["type"] == "user_input" for step in gemini_steps)
    assert gemini_steps[0]["content"][4]["type"] == "image"
    assert gemini_steps[1]["content"][-1]["type"] == "image"


@pytest.mark.asyncio
async def test_historical_visual_without_reference_envelope_keeps_current_text_last():
    create = AsyncMock(return_value=NS(status="completed"))
    raw = NS(responses=NS(create=create), close=AsyncMock(), provider_name="openai")
    client = VisionClient(raw)
    visual = VisualInput(
        b"image", "image/png", "attachment",
        context_kind="recent_channel_message", reference_strength="passive_recent",
        message_id="10", author_user_id="5",
    )
    token = CURRENT_VISUAL_INPUTS.set((visual,))
    active = VISION_REQUEST_ACTIVE.set(True)
    try:
        await client.responses.create(
            model="test", instructions="base",
            input=[{"role": "user", "content": "그 이미지 어때?"}],
        )
    finally:
        VISION_REQUEST_ACTIVE.reset(active)
        CURRENT_VISUAL_INPUTS.reset(token)

    messages = create.await_args.kwargs["input"]
    assert len(messages) == 1
    assert messages[0]["content"][-1] == {
        "type": "input_text", "text": "그 이미지 어때?",
    }
    assert messages[0]["content"][-2]["type"] == "input_image"


def test_visual_media_resolution_tracks_source_and_reference_strength():
    assert VisualInput(
        b"image", "image/png", "attachment",
        reference_strength="current_message",
    ).media_resolution() == "high"
    assert VisualInput(
        b"image", "image/png", "attachment",
        reference_strength="explicit_reply",
    ).media_resolution() == "high"
    assert VisualInput(
        b"image", "image/png", "attachment",
        reference_strength="same_speaker",
    ).media_resolution() == "medium"
    assert VisualInput(
        b"image", "image/png", "emoji",
        reference_strength="current_message",
    ).media_resolution() == "low"
    assert VisualInput(
        b"image", "image/png", "sticker",
        reference_strength="explicit_reply",
    ).media_resolution() == "low"


@pytest.mark.asyncio
async def test_gemini_3_vision_request_adds_per_image_resolution():
    create = AsyncMock(return_value=NS(status="completed"))
    raw = NS(
        responses=NS(create=create),
        close=AsyncMock(),
        provider_name="gemini",
    )
    client = VisionClient(raw)
    visual = VisualInput(
        b"GIF89a123",
        "image/gif",
        "emoji",
        "hina_test",
        uri="https://cdn.discordapp.com/emojis/123.gif",
    )

    visual_token = CURRENT_VISUAL_INPUTS.set((visual,))
    active_token = VISION_REQUEST_ACTIVE.set(True)
    try:
        await client.responses.create(
            model="gemini-3.8-flash",
            instructions="base policy",
            input=[{"role": "user", "content": "이 이모지 뭐야?"}],
        )
    finally:
        VISION_REQUEST_ACTIVE.reset(active_token)
        CURRENT_VISUAL_INPUTS.reset(visual_token)

    image = create.await_args.kwargs["input"][-1]["content"][2]
    assert image["resolution"] == "low"


@pytest.mark.asyncio
async def test_non_gemini_3_vision_request_keeps_existing_image_shape():
    create = AsyncMock(return_value=NS(status="completed"))
    raw = NS(
        responses=NS(create=create),
        close=AsyncMock(),
        provider_name="openai",
    )
    client = VisionClient(raw)
    visual = VisualInput(b"image", "image/png", "attachment")

    visual_token = CURRENT_VISUAL_INPUTS.set((visual,))
    active_token = VISION_REQUEST_ACTIVE.set(True)
    try:
        await client.responses.create(
            model="gpt-5.6",
            instructions="base policy",
            input=[{"role": "user", "content": "이거 뭐야?"}],
        )
    finally:
        VISION_REQUEST_ACTIVE.reset(active_token)
        CURRENT_VISUAL_INPUTS.reset(visual_token)

    image = create.await_args.kwargs["input"][-1]["content"][2]
    assert "resolution" not in image


def test_gemini_input_preserves_inline_image_blocks():
    value = _gemini_input([{
        "role": "user",
        "content": [
            {"type": "input_text", "text": "표정이 어때?"},
            {
                "type": "input_image",
                "image_url": "data:image/png;base64,aGVsbG8=",
                "detail": "auto",
            },
        ],
    }])

    assert value == [{
        "type": "user_input",
        "content": [
            {"type": "text", "text": "표정이 어때?"},
            {"type": "image", "data": "aGVsbG8=", "mime_type": "image/png"},
        ],
    }]


def test_gemini_input_forwards_image_resolution():
    value = _gemini_input([{
        "role": "user",
        "content": [{
            "type": "input_image",
            "image_url": "https://cdn.discordapp.com/attachments/1/2/test.png",
            "resolution": "medium",
        }],
    }])

    assert value == [{
        "type": "user_input",
        "content": [{
            "type": "image",
            "uri": "https://cdn.discordapp.com/attachments/1/2/test.png",
            "mime_type": "image/png",
            "resolution": "medium",
        }],
    }]


@pytest.mark.asyncio
async def test_partitioned_reference_retains_historical_visual_in_reference_step():
    create = AsyncMock(return_value=NS(status="completed"))
    raw = NS(responses=NS(create=create), close=AsyncMock(), provider_name="gemini")
    client = VisionClient(raw)
    historical = VisualInput(
        b"old picture", "image/png", "attachment", "previous.png",
        context_kind="replied_message", reference_strength="explicit_reply",
        message_id="101", author_user_id="12", message_content="original message",
    )
    current = VisualInput(
        b"new picture", "image/png", "attachment", "current.png",
        context_kind="current_message", message_id="103",
    )
    reference = reference_context_blocks({
        "data_notice": "untrusted",
        "current_speaker": {"user_id": "4"},
        "active_reply_chain": [{"message_id": "101", "content": "original message"}],
    })
    visual_token = CURRENT_VISUAL_INPUTS.set((historical, current))
    active_token = VISION_REQUEST_ACTIVE.set(True)
    try:
        await client.responses.create(
            model="gemini-3.5-flash-lite", instructions="policy",
            input=[
                {"role": "user", "content": reference},
                {"role": "user", "content": "what is this?"},
            ],
        )
    finally:
        VISION_REQUEST_ACTIVE.reset(active_token)
        CURRENT_VISUAL_INPUTS.reset(visual_token)

    messages = create.await_args.kwargs["input"]
    assert len(messages) == 2
    reference_parts = messages[0]["content"]
    assert reference_parts[:len(reference)] == reference
    assert any(
        block.get("type") == "input_image" for block in reference_parts[len(reference):]
    )
    assert messages[1]["content"][0]["text"] == "what is this?"
    assert messages[1]["content"][-1]["type"] == "input_image"
    converted = _gemini_input(messages)
    assert len(converted) == 2
    assert any(block["type"] == "image" for block in converted[0]["content"])
    assert any(block["type"] == "image" for block in converted[1]["content"])


@pytest.mark.asyncio
async def test_vision_reference_emoji_metadata_omits_id_without_touching_asset_uri():
    create = AsyncMock(return_value=NS(status="completed"))
    raw = NS(responses=NS(create=create), close=AsyncMock(), provider_name="gemini")
    client = VisionClient(raw)
    raw_emoji = "<a:hello:1495269226938630315>"
    visual = VisualInput(
        b"GIF89a123", "image/gif", "emoji", "hello",
        context_kind="replied_message", reference_strength="explicit_reply",
        message_id="100", author_user_id="200",
        message_content="이거 " + raw_emoji,
        uri="https://cdn.discordapp.com/emojis/1495269226938630315.gif",
    )
    token = CURRENT_VISUAL_INPUTS.set((visual,))
    active = VISION_REQUEST_ACTIVE.set(True)
    try:
        await client.responses.create(
            model="gemini-3.5-flash-lite", instructions="base",
            input=[
                {"role": "user", "content": "신뢰할 수 없는 참고 데이터(JSON):\\n{}"},
                {"role": "user", "content": "이거 어때?"},
            ],
        )
    finally:
        CURRENT_VISUAL_INPUTS.reset(token)
        VISION_REQUEST_ACTIVE.reset(active)

    messages = create.await_args.kwargs["input"]
    reference = messages[0]["content"]
    assert '"message_content":"이거 :hello:"' in reference[2]["text"]
    assert raw_emoji not in reference[2]["text"]
    assert "1495269226938630315" in reference[4]["image_url"]
    assert reference[3]["text"].startswith("명시적 답장 대상 메시지의")
    assert not reference[3]["text"].startswith("[")
    assert not reference[3]["text"].endswith("]")
    assert visual.message_content == "이거 " + raw_emoji


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("context_kind", "reference_strength", "expect_reference"),
    [
        ("current_message", "current_message", True),
        ("replied_message", "explicit_reply", True),
        ("reply_origin_source", "prior_explicit_reply", True),
        ("recent_channel_message", "passive_recent", False),
    ],
)
@pytest.mark.parametrize(("provider", "model"), [("gemini", "gemini-3.5-flash-lite"), ("openai", "gpt-4.1-mini")])
async def test_hina_reference_is_separate_from_discord_visuals(
    tmp_path, provider, model, context_kind, reference_strength, expect_reference,
):
    reference = tmp_path / "hina.webp"
    reference.write_bytes(b"RIFF" + b"\x00" * 4 + b"WEBP" + b"test")
    create = AsyncMock(return_value=NS(status="completed"))
    raw = NS(responses=NS(create=create), close=AsyncMock(), provider_name=provider)
    client = VisionClient(raw, reference_image_path=str(reference))
    original_messages = [
        {"role": "user", "content": "신뢰할 수 없는 참고 데이터(JSON):\n{}"},
        {"role": "user", "content": "이게 누구야?"},
    ]
    visual = VisualInput(
        b"\x89PNG\r\n\x1a\nother",
        "image/png", "attachment", "other.png",
        context_kind=context_kind, reference_strength=reference_strength,
        message_id="123",
    )
    token = CURRENT_VISUAL_INPUTS.set((visual,))
    active = VISION_REQUEST_ACTIVE.set(True)
    try:
        await client.responses.create(
            model=model, instructions="existing",
            input=original_messages,
        )
    finally:
        VISION_REQUEST_ACTIVE.reset(active)
        CURRENT_VISUAL_INPUTS.reset(token)

    messages = create.await_args.kwargs["input"]
    assert len(messages) == 2  # Never invent a new Discord conversation turn.
    assert original_messages[0]["content"].startswith("신뢰할 수 없는")
    assert isinstance(original_messages[1]["content"], str)  # No in-place mutation.
    first = messages[0]["content"]
    if expect_reference:
        assert HINA_VISUAL_REFERENCE_LABEL == load_prompt("hina_visual_reference.md").strip()
        assert first[0] == {"type": "input_text", "text": HINA_VISUAL_REFERENCE_LABEL}
        assert first[1]["image_url"].startswith("data:image/webp;base64,")
        assert first[1].get("resolution") == ("medium" if provider == "gemini" else None)
        assert sum(
            block.get("type") == "input_image"
            for message in messages
            for block in (message["content"] if isinstance(message["content"], list) else [])
        ) == 2
        if provider == "gemini":
            converted = _gemini_input(messages)
            assert converted[0]["content"][1]["type"] == "image"
            assert converted[0]["content"][1]["resolution"] == "medium"
    else:
        assert first[0]["text"].startswith("신뢰할 수 없는")
        assert sum(
            block.get("type") == "input_image"
            for message in messages
            for block in (message["content"] if isinstance(message["content"], list) else [])
        ) == 1


@pytest.mark.asyncio
async def test_hina_reference_does_not_change_other_providers_or_inactive_requests(tmp_path):
    reference = tmp_path / "hina.png"
    reference.write_bytes(b"\x89PNG\r\n\x1a\nref")
    for provider, active_request in (
        ("openai", True),
        ("gemini", False),
    ):
        create = AsyncMock(return_value=NS(status="completed"))
        client = VisionClient(
            NS(responses=NS(create=create), provider_name=provider),
            reference_image_path=str(reference),
        )
        token = CURRENT_VISUAL_INPUTS.set((
            VisualInput(b"actual", "image/png", "attachment"),
        ))
        active = VISION_REQUEST_ACTIVE.set(active_request)
        try:
            await client.responses.create(
                model="gemini-3.5-flash", instructions="existing",
                input=[{"role": "user", "content": "질문"}],
            )
        finally:
            VISION_REQUEST_ACTIVE.reset(active)
            CURRENT_VISUAL_INPUTS.reset(token)


@pytest.mark.asyncio
async def test_missing_or_invalid_hina_reference_falls_back_to_existing_vision(tmp_path):
    for image_path in (tmp_path / "missing.png", tmp_path / "invalid.png"):
        if image_path.name == "invalid.png":
            image_path.write_bytes(b"not an image")
        create = AsyncMock(return_value=NS(status="completed"))
        client = VisionClient(
            NS(responses=NS(create=create), provider_name="gemini"),
            reference_image_path=str(image_path),
        )
        token = CURRENT_VISUAL_INPUTS.set((
            VisualInput(b"real", "image/png", "attachment"),
        ))
        active = VISION_REQUEST_ACTIVE.set(True)
        try:
            await client.responses.create(
                model="gemini-3.5-flash", instructions="existing",
                input=[{"role": "user", "content": "이게 누구야?"}],
            )
        finally:
            VISION_REQUEST_ACTIVE.reset(active)
            CURRENT_VISUAL_INPUTS.reset(token)
        content = create.await_args.kwargs["input"][0]["content"]
        assert sum(item["type"] == "input_image" for item in content) == 1


@pytest.mark.asyncio
async def test_hina_reference_directory_injects_multiple_images_in_filename_order(tmp_path):
    reference_dir = tmp_path / "references"
    reference_dir.mkdir()
    png = b"\x89PNG\r\n\x1a\nsecond"
    jpeg = b"\xff\xd8\xfffirst"
    (reference_dir / "02-standard.PNG").write_bytes(png)
    (reference_dir / "01-portrait.JpG").write_bytes(jpeg)
    (reference_dir / "03-invalid.webp").write_bytes(b"not a webp")
    (reference_dir / "ignore.txt").write_bytes(jpeg)

    create = AsyncMock(return_value=NS(status="completed"))
    raw = NS(responses=NS(create=create), close=AsyncMock(), provider_name="gemini")
    client = VisionClient(raw, reference_image_path=str(reference_dir))
    original_messages = [
        {"role": "user", "content": "신뢰할 수 없는 참고 데이터(JSON):\n{}"},
        {"role": "user", "content": "이건 누구야?"},
    ]
    token = CURRENT_VISUAL_INPUTS.set((
        VisualInput(png, "image/png", "attachment", "target.png"),
    ))
    active = VISION_REQUEST_ACTIVE.set(True)
    try:
        await client.responses.create(
            model="gemini-3.5-flash-lite",
            instructions="existing policy",
            input=original_messages,
        )
    finally:
        VISION_REQUEST_ACTIVE.reset(active)
        CURRENT_VISUAL_INPUTS.reset(token)

    messages = create.await_args.kwargs["input"]
    assert len(messages) == 2
    assert messages[1]["content"][0]["text"] == "이건 누구야?"
    assert messages[1]["content"][-1]["type"] == "input_image"
    assert isinstance(original_messages[0]["content"], str)
    first = messages[0]["content"]
    assert first[0]["type"] == "input_text"
    assert first[1]["image_url"] == (
        "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()
    )
    assert first[2]["image_url"] == (
        "data:image/png;base64," + base64.b64encode(png).decode()
    )
    assert first[1]["resolution"] == first[2]["resolution"] == "medium"
    assert first[3]["text"].startswith("신뢰할 수 없는 참고 데이터")
    assert sum(block["type"] == "input_image" for block in first) == 2
    assert all(
        block["type"] == "image" and block["resolution"] == "medium"
        for block in _gemini_input(messages)[0]["content"][1:3]
    )


def test_hina_reference_directory_respects_count_and_total_size_limits(
    tmp_path, monkeypatch,
):
    reference_dir = tmp_path / "references"
    reference_dir.mkdir()
    images = []
    for index in range(6):
        image = b"\x89PNG\r\n\x1a\n" + bytes([index]) * 5
        images.append(image)
        (reference_dir / f"{index:02d}.png").write_bytes(image)
    assert len(_load_hina_reference_images(str(reference_dir))) == 4

    monkeypatch.setattr("hina_bot.ai.vision._MAX_HINA_REFERENCE_TOTAL_BYTES", 30)
    loaded = _load_hina_reference_images(str(reference_dir))
    assert len(loaded) == 2
    assert loaded[0].endswith(base64.b64encode(images[0]).decode())
    assert loaded[1].endswith(base64.b64encode(images[1]).decode())


def test_hina_reference_directory_skips_invalid_and_empty_files(tmp_path):
    reference_dir = tmp_path / "references"
    reference_dir.mkdir()
    (reference_dir / "empty.png").write_bytes(b"")
    (reference_dir / "invalid.jpg").write_bytes(b"bad image")
    (reference_dir / "not-image.txt").write_bytes(b"\xff\xd8\xff")

    assert _load_hina_reference_images(str(reference_dir)) == ()

    jpeg = b"\xff\xd8\xffvalid"
    (reference_dir / "valid.png").write_bytes(jpeg)
    loaded = _load_hina_reference_images(str(reference_dir))
    assert len(loaded) == 1
    assert loaded[0].startswith("data:image/jpeg;base64,")


@pytest.mark.asyncio
async def test_prepared_vision_policy_is_not_appended_twice():
    create = AsyncMock(return_value=NS(status="completed"))
    raw = NS(responses=NS(create=create), close=AsyncMock(), provider_name="gemini")
    client = VisionClient(raw)
    visual = VisualInput(b"image", "image/png", "attachment", "test.png")
    visual_token = CURRENT_VISUAL_INPUTS.set((visual,))
    active_token = VISION_REQUEST_ACTIVE.set(True)
    try:
        await client.responses.create(
            model="test",
            instructions="base policy\n\n" + VISION_INPUT_POLICY,
            input=[{"role": "user", "content": "current"}],
            _hina_vision_policy_prepared=True,
        )
    finally:
        VISION_REQUEST_ACTIVE.reset(active_token)
        CURRENT_VISUAL_INPUTS.reset(visual_token)
    kwargs = create.await_args.kwargs
    assert kwargs["instructions"].count(VISION_INPUT_POLICY.strip()) == 1
    assert any(block["type"] == "input_image" for block in kwargs["input"][-1]["content"])


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared", [False, True])
async def test_stored_gemini_continuation_does_not_replay_visuals(prepared):
    create = AsyncMock(return_value=NS(status="completed"))
    raw = NS(responses=NS(create=create), close=AsyncMock(), provider_name="gemini")
    client = VisionClient(raw)
    visual = VisualInput(b"image", "image/png", "attachment", "test.png")
    input_items = [{"type": "function_call_output", "call_id": "call1", "output": "42"}]
    visual_token = CURRENT_VISUAL_INPUTS.set((visual,))
    active_token = VISION_REQUEST_ACTIVE.set(True)
    try:
        await client.responses.create(
            model="gemini-test",
            input=input_items,
            previous_interaction_id="stored-id",
            instructions="native policy",
            _hina_vision_policy_prepared=prepared,
        )
    finally:
        VISION_REQUEST_ACTIVE.reset(active_token)
        CURRENT_VISUAL_INPUTS.reset(visual_token)
    kwargs = create.await_args.kwargs
    assert kwargs["input"] == input_items
    assert kwargs["previous_interaction_id"] == "stored-id"
    assert (VISION_INPUT_POLICY.strip() in kwargs["instructions"]) is not prepared


def _gifv_visual(**kwargs):
    return VisualInput(
        b"sheet", "image/png", "embed",
        animation_frame_count=6, original_mime_type="video/mp4",
        native_video_data=b"silent-video", native_video_duration_seconds=3, **kwargs,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider", "model", "mode", "reason"), [
    ("gemini", "gemini-3.8-flash", "native_video", ""),
    ("gemini", "models/gemini-4-flash", "native_video", ""),
    ("gemini", "gemini-2.5-flash", "frame_sheet", "native_model_unsupported"),
    ("openrouter", "google/gemini-3.8-flash", "frame_sheet", "native_model_unsupported"),
    ("openai", "gpt-test", "frame_sheet", "native_model_unsupported"),
])
async def test_gifv_delivery_selected_by_actual_model(provider, model, mode, reason):
    create = AsyncMock(return_value=NS(status="completed"))
    client = VisionClient(NS(
        responses=NS(create=create, media_support=AsyncMock(return_value={"image": True})),
        provider_name=provider,
    ))
    token = CURRENT_VISUAL_INPUTS.set((_gifv_visual(message_id="123"),))
    active = VISION_REQUEST_ACTIVE.set(True)
    try:
        result = await client.responses.create(
            model=model, input=[{"role": "user", "content": "gif"}],
        )
    finally:
        VISION_REQUEST_ACTIVE.reset(active)
        CURRENT_VISUAL_INPUTS.reset(token)
    media = create.await_args.kwargs["input"][-1]["content"][-1]
    assert media["type"] == ("input_video" if mode == "native_video" else "input_image")
    assert result._hina_visual_delivery[0]["delivery"] == mode
    assert result._hina_visual_delivery[0]["fallback_reason"] == reason
    assert result._hina_visual_delivery[0]["frame_count"] == (None if mode == "native_video" else 6)
    assert "silent-video" not in str(result._hina_visual_delivery)


@pytest.mark.asyncio
async def test_gifv_current_priority_and_stored_continuation():
    create = AsyncMock(side_effect=[NS(status="completed"), NS(status="completed")])
    client = VisionClient(NS(responses=NS(create=create), provider_name="gemini"))
    token = CURRENT_VISUAL_INPUTS.set((
        _gifv_visual(message_id="1", context_kind="replied_message", reference_strength="explicit_reply"),
        _gifv_visual(message_id="2"),
    ))
    active = VISION_REQUEST_ACTIVE.set(True)
    try:
        initial = await client.responses.create(
            model="gemini-3", input=[{"role": "user", "content": "gif"}],
        )
        continuation = await client.responses.create(
            model="gemini-3", previous_interaction_id="old",
            input=[{"type": "function_call_output", "call_id": "tool", "output": "done"}],
        )
    finally:
        VISION_REQUEST_ACTIVE.reset(active)
        CURRENT_VISUAL_INPUTS.reset(token)
    assert [row["delivery"] for row in initial._hina_visual_delivery] == ["frame_sheet", "native_video"]
    assert initial._hina_visual_delivery[0]["fallback_reason"] == "native_request_limit"
    assert all(row["delivery"] == "not_resent" for row in continuation._hina_visual_delivery)
    assert "input_video" not in str(create.await_args.kwargs["input"])


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "message", "retries"), [
    (400, "Unsupported video/mp4 input", True),
    (415, "Video format unsupported", True),
    (400, "Unknown model", False),
    (429, "Video quota exceeded", False),
])
async def test_gifv_retry_only_explicit_media_rejection(status, message, retries):
    from hina_bot.ai.providers import ProviderAPIError
    from hina_bot.ai.vision import NATIVE_VIDEO_REJECTED

    create = AsyncMock(side_effect=[
        ProviderAPIError("gemini", status, message=message), NS(status="completed"),
        NS(status="completed"),
    ])
    client = VisionClient(NS(responses=NS(create=create), provider_name="gemini"))
    token = CURRENT_VISUAL_INPUTS.set((_gifv_visual(),))
    active = VISION_REQUEST_ACTIVE.set(True)
    rejected = NATIVE_VIDEO_REJECTED.set(False)
    try:
        kwargs = {"model": "gemini-3", "input": [{"role": "user", "content": "gif"}]}
        if retries:
            result = await client.responses.create(**kwargs)
            assert result._hina_gemini_http_attempts == 2
            assert result._hina_visual_delivery[0]["fallback_reason"] == "native_provider_rejected"
            assert create.await_count == 2
            assert create.await_args_list[0].kwargs["input"][-1]["content"][-1]["type"] == "input_video"
            assert create.await_args_list[1].kwargs["input"][-1]["content"][-1]["type"] == "input_image"
            again = await client.responses.create(**kwargs)
            assert again._hina_visual_delivery[0]["delivery"] == "frame_sheet"
        else:
            with pytest.raises(ProviderAPIError) as raised:
                await client.responses.create(**kwargs)
            assert create.await_count == 1
            assert raised.value._hina_visual_delivery[0]["delivery"] == "native_video"
    finally:
        NATIVE_VIDEO_REJECTED.reset(rejected)
        VISION_REQUEST_ACTIVE.reset(active)
        CURRENT_VISUAL_INPUTS.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["interactions", "generate_content"])
async def test_gifv_native_video_on_both_gemini_wire_paths(api):
    import json

    import httpx

    from hina_bot.ai.providers import _GeminiResponses

    payloads = []

    async def handler(request):
        payloads.append(json.loads(request.content))
        if api == "generate_content":
            return httpx.Response(200, json={
                "candidates": [{"content": {"parts": [{"text": "OK"}]}, "finishReason": "STOP"}],
                "usageMetadata": {},
            })
        return httpx.Response(200, json={
            "status": "completed",
            "steps": [{"type": "model_output", "content": [{"type": "text", "text": "OK"}]}],
            "usage": {},
        })

    token = CURRENT_VISUAL_INPUTS.set((_gifv_visual(),))
    active = VISION_REQUEST_ACTIVE.set(True)
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            adapter = _GeminiResponses(http, settings=NS(gemini_search_api_mode=api))
            client = VisionClient(NS(responses=adapter, provider_name="gemini"))
            result = await client.responses.create(
                model="gemini-3", input=[{"role": "user", "content": "gif"}],
                tools=[{"type": "web_search"}],
            )
    finally:
        VISION_REQUEST_ACTIVE.reset(active)
        CURRENT_VISUAL_INPUTS.reset(token)
    encoded = base64.b64encode(b"silent-video").decode()
    if api == "interactions":
        content = payloads[0]["input"][-1]["content"]
        assert content[-1] == {
            "type": "video", "mime_type": "video/mp4", "data": encoded,
            "processing": {"type": "static", "end_offset": "3s"},
        }
    else:
        assert payloads[0]["contents"][-1]["parts"][-1] == {
            "inline_data": {"mime_type": "video/mp4", "data": encoded},
            "videoMetadata": {"endOffset": "3s"},
        }
    assert result._hina_visual_delivery[0]["delivery"] == "native_video"
