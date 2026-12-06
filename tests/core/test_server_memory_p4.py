"""P4 pre-release storage/consent contracts (no LLM or Discord access)."""


import pytest

from hina_bot.core.db_schema import SchemaError
from hina_bot.core.routing import Scope
from hina_bot.core.server_memory_repository import ServerSourceRef
from hina_bot.core.store import Store


@pytest.fixture
def store():
    value = Store.create(":memory:")
    yield value
    value.close()


def source(
    store, *, guild=1, channel=10, user=100, message=1001,
    public=True, direct=True, content="이 서버는 매주 모임을 해요",
    reply="응, 다음 주에도 만나자", history_lookup=False,
):
    scope = Scope(guild, channel, user, public)
    provenance = {"source_trigger_kind": "explicit" if direct else "implicit"}
    if history_lookup:
        provenance["history_lookup"] = {"source": ["old"]}
    store.add(
        scope, message, content, reply, context_provenance=provenance,
    )
    return ServerSourceRef(str(message), "user")


def remember(store, guild=1, message=1001, **kwargs):
    return store.add_server_memory(
        guild, content="서버 모임은 매주 열림",
        evidence="매주 모임",
        sources=[ServerSourceRef(str(message), "user")],
        **kwargs,
    )


def visible(store, *, scope=None, channels=(10,), members=(100, 200), related=()):
    return store.server_memory_candidates(
        scope or Scope(1, 10, 200, True),
        readable_channel_ids=channels,
        member_user_ids=members,
        related_user_ids=related,
    )


def test_strict_schema_is_bootstrapped_and_detects_drift(store):
    assert store.db.execute(
        "SELECT version FROM schema_migrations WHERE component='store' ORDER BY version DESC"
    ).fetchone()[0] == 4
    assert {
        row[0] for row in store.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'server_memory_%'"
        )
    } == {"server_memory_items", "server_memory_sources", "server_memory_opt_outs"}
    with store.db:
        store.db.execute("ALTER TABLE server_memory_sources ADD COLUMN unexpected TEXT")
    from hina_bot.core.db_schema import require_current

    with pytest.raises(SchemaError):
        require_current(store.db, ("store",))


def test_verified_public_source_is_not_cross_user_personal_memory(store):
    source(store)
    item_id = remember(store)
    rows = visible(store)
    assert [r["id"] for r in rows] == [item_id]
    assert rows[0]["trust"] == "single"
    assert rows[0]["usage_mode"] == "contextual"
    assert not visible(store, scope=Scope(2, 10, 200, True))
    assert not visible(store, channels=())  # No live permission -> no disclosure.
    assert not visible(store, members=())   # No current contributors -> no disclosure.
    assert store.server_memory_candidates(
        Scope(None, 10, 200), readable_channel_ids=[10], member_user_ids=[100]
    ) == []


def test_server_admin_mode_is_separate_from_current_speaker_preference(store):
    source(store)
    remember(store)
    store.set_user_memory_mode(200, "off")
    assert len(visible(store)) == 1
    store.set_memory_mode_override("guild:1", "write_only")
    assert visible(store) == []
    store.set_memory_mode_override("guild:1", None)
    assert len(visible(store)) == 1


@pytest.mark.parametrize("fault", ["implicit", "foreign", "wrong_evidence", "missing"])
def test_untrusted_or_out_of_scope_input_never_creates_an_item(store, fault):
    if fault != "missing":
        source(store, guild=2 if fault == "foreign" else 1, direct=fault != "implicit")
    with pytest.raises(ValueError):
        store.add_server_memory(
            1, content="스스로 만든 주장",
            evidence="없는 인용" if fault == "wrong_evidence" else "매주 모임",
            sources=[ServerSourceRef("99999" if fault == "missing" else "1001", "user")],
        )
    assert store._server_memories.items(1) == []


def test_admin_trust_and_directives_cannot_be_forged_by_extractor(store):
    source(store)
    with pytest.raises(ValueError, match="admins"):
        remember(store, usage_mode="directive")
    item = remember(store, usage_mode="ambient")
    assert store._server_memories.items(1)[0]["id"] == item
    assert store._server_memories.items(1)[0]["usage_mode"] == "contextual"


def test_personal_write_off_and_public_contribution_opt_out(store):
    source(store)
    store.set_user_memory_mode(100, "read_only")
    with pytest.raises(PermissionError):
        remember(store)
    store.set_user_memory_mode(100, "normal")
    item = remember(store)
    assert len(visible(store)) == 1
    assert store.set_server_memory_opt_out(1, 100, True) == 1
    assert store.server_memory_opted_out(1, 100)
    assert visible(store) == []
    assert store._server_memories.sources(item) == []
    with pytest.raises(PermissionError):
        remember(store)
    store.set_server_memory_opt_out(1, 100, False)
    assert not store.server_memory_opted_out(1, 100)
    assert visible(store) == []  # Opt-in does not resurrect deleted data.


def test_private_channel_remains_local_and_cannot_mix_public_and_private(store):
    source(store, public=False, channel=10)
    item = remember(store)
    assert visible(store)[0]["id"] == item
    assert not visible(store, scope=Scope(1, 11, 200, True), channels=(10, 11))
    source(store, message=1002, channel=11)
    with pytest.raises(ValueError, match="disclosure spaces"):
        store.add_server_memory(
            1, content="cross-space", evidence="매주 모임",
            sources=[ServerSourceRef("1001", "user"), ServerSourceRef("1002", "user")],
        )
    assert len(store._server_memories.items(1)) == 1


def test_member_subject_must_speak_for_self_and_be_relevant(store):
    source(store)
    with pytest.raises(ValueError, match="subject"):
        remember(store, subject_user_ids=(999,))
    remember(store, subject_user_ids=(100,))
    assert not visible(store)  # Unrelated member's profile cannot leak.
    assert not visible(store, related=(100,), members=(200,))
    assert len(visible(store, related=(100,))) == 1
    assert not visible(store, scope=Scope(1, 10, 100, True), related=(100,))


def test_two_independent_contributors_upgrade_trust_but_not_claimed_admin(store):
    source(store, user=100, message=1001)
    source(store, user=101, message=1002, content="매주 모임 맞아요")
    item = remember(store, usage_mode="ambient")
    again = remember(store, message=1002, usage_mode="ambient")
    assert item == again
    saved = store._server_memories.items(1)[0]
    assert saved["trust"] == "corroborated"
    assert saved["usage_mode"] == "ambient"
    assert saved["confirmations"] == 2
    assert {x["author_user_id"] for x in store._server_memories.sources(item)} == {"100", "101"}


@pytest.mark.parametrize("accumulate", [False, True])
def test_corroboration_counts_only_user_role_authors(store, accumulate):
    user_ref = source(store)
    kwargs = {
        "content": "서버 모임은 다음 주 금요일",
        "evidence": "매주 모임",
        "time_scope": "planned",
        "usage_mode": "ambient",
    }
    if accumulate:
        original = store.add_server_memory(1, sources=[user_ref], **kwargs)

    source(store, user=101, message=1002, reply="금요일 모임 공지를 올릴게.")
    hina_ref = ServerSourceRef("1002", "hina", "금요일 모임 공지를 올릴게")
    item = store.add_server_memory(1, sources=[user_ref, hina_ref], **kwargs)
    if accumulate:
        assert item == original
        assert visible(store)[0]["confirmations"] == 2
    assert visible(store)[0]["trust"] == "single"
    assert visible(store)[0]["usage_mode"] == "contextual"
    assert len(store._server_memories.sources(item)) == 2

    other_user = source(store, user=101, message=1003)
    assert store.add_server_memory(1, sources=[other_user], **kwargs) == item
    assert visible(store)[0]["trust"] == "corroborated"
    assert visible(store)[0]["usage_mode"] == "ambient"


def test_observed_trust_requires_the_cited_hina_span(store):
    ref = source(store, reply="공지 올릴게. 매주 모임이라고 했지?")
    hina_ref = ServerSourceRef(ref.message_id, "hina", "공지 올릴게")
    with pytest.raises(ValueError, match="representative evidence"):
        store.add_server_memory(
            1, content="서버 모임 공지가 올라갈 예정", evidence="매주 모임",
            sources=[hina_ref], time_scope="planned",
        )
    item = store.add_server_memory(
        1, content="서버 모임 공지가 올라갈 예정", evidence="매주 모임",
        sources=[ref, hina_ref], time_scope="planned",
    )
    assert visible(store)[0]["id"] == item
    assert visible(store)[0]["trust"] == "single"


@pytest.mark.parametrize("time_scope", ["ongoing", "unknown"])
def test_hina_only_static_claim_cannot_ground_server_memory(store, time_scope):
    source(store, reply="난 게헨나 선도부장이야.")
    with pytest.raises(ValueError, match="community event or commitment"):
        store.add_server_memory(
            1, content="히나는 게헨나 선도부장", evidence="게헨나 선도부장",
            sources=[ServerSourceRef("1001", "hina")], time_scope=time_scope,
        )
    assert not visible(store)


def test_hina_reply_cannot_ground_member_subject_even_with_self_disclosure(store):
    ref = source(store, content="나도 공동 행사에 갔어", reply="A도 행사에 갔지.")
    with pytest.raises(ValueError, match="community event or commitment"):
        store.add_server_memory(
            1, content="A의 공동 행사 참여", evidence="공동 행사에 갔어",
            sources=[ref, ServerSourceRef("1001", "hina", "A도 행사에 갔지")],
            subject_user_ids=(100,), time_scope="episodic",
        )
    assert not visible(store)


def test_hina_reply_cannot_confirm_an_existing_non_event_with_a_new_time_scope(store):
    source(store)
    item = remember(store, time_scope="ongoing")
    source(store, message=1002, reply="다음 주에도 매주 모임을 진행할게.")
    with pytest.raises(ValueError, match="community event or commitment"):
        store.add_server_memory(
            1, content="서버 모임은 매주 열림", evidence="매주 모임",
            sources=[ServerSourceRef("1002", "hina")], time_scope="planned",
        )
    assert visible(store)[0]["trust"] == "single"
    assert len(store._server_memories.sources(item)) == 1


def test_hina_reply_is_observed_only_for_non_member_community_memory(store):
    source(store, reply="다음 주 서버 퀴즈 진행할게.")
    item = store.add_server_memory(
        1, content="히나가 다음 주 서버 퀴즈를 진행하기로 함",
        evidence="다음 주 서버 퀴즈 진행할게",
        sources=[ServerSourceRef("1001", "hina")], time_scope="planned", importance=1,
    )
    assert store._server_memories.items(1)[0]["trust"] == "observed"
    assert store._server_memories.items(1)[0]["id"] == item
    source(store, message=1002, history_lookup=True)
    with pytest.raises(ValueError, match="lookup"):
        store.add_server_memory(
            1, content="재검색 후 생성된 약속", evidence="다음 주에도 만나자",
            sources=[ServerSourceRef("1002", "hina")], time_scope="planned",
        )


@pytest.mark.parametrize("time_scope", ["past", "planned", "episodic", "unknown"])
def test_low_importance_single_user_one_off_is_not_automatically_saved(store, time_scope):
    source(store, content="오늘 서버에서 다들 인사했어")
    with pytest.raises(ValueError, match="Low-importance"):
        store.add_server_memory(
            1, content="서버에서 다들 인사함", evidence="다들 인사했어",
            sources=[ServerSourceRef("1001", "user")], time_scope=time_scope, importance=1,
        )
    assert not visible(store)
    assert store.db.execute("SELECT COUNT(*) FROM server_memory_sources").fetchone()[0] == 0


@pytest.mark.parametrize("time_scope", ["past", "episodic"])
@pytest.mark.parametrize(("question", "reply"), [
    ("백준 문제 풀이 알려줘", "비트셋 DP C++17 코드로 풀 수 있어."),
    ("방금 코드 확실해?", "문제 원문을 확인하지 않아 정답은 보장 못 해."),
])
def test_low_importance_completed_hina_event_is_not_automatically_saved(
    store, time_scope, question, reply,
):
    source(store, content=question, reply=reply)
    with pytest.raises(ValueError, match="Low-importance completed Hina event"):
        store.add_server_memory(
            1, content=reply, evidence=reply,
            sources=[ServerSourceRef("1001", "hina", reply)],
            time_scope=time_scope, importance=1,
        )
    assert not visible(store)
    assert store.db.execute("SELECT COUNT(*) FROM server_memory_sources").fetchone()[0] == 0


def test_meaningful_hina_event_accepts_low_importance_confirmation(store):
    reply = "서버 합평회를 마치고 공동 작업 결과를 발표했어."
    source(store, reply=reply)
    fields = {
        "content": "히나가 서버 합평회 공동 작업 결과를 발표함",
        "evidence": reply,
        "time_scope": "episodic",
    }
    item = store.add_server_memory(
        1, sources=[ServerSourceRef("1001", "hina")], importance=2, **fields,
    )
    source(store, message=1002, reply=reply)
    assert store.add_server_memory(
        1, sources=[ServerSourceRef("1002", "hina")], importance=1, **fields,
    ) == item
    assert visible(store)[0]["trust"] == "observed"
    assert visible(store)[0]["confirmations"] == 2


def test_meaningful_single_source_event_accepts_low_importance_confirmation(store):
    source(store, content="어제 다 같이 처음으로 레이드를 깼어요")
    fields = {
        "content": "서버 첫 공동 레이드 클리어",
        "evidence": "레이드를 깼어요",
        "time_scope": "episodic",
    }
    item = store.add_server_memory(
        1, sources=[ServerSourceRef("1001", "user")], importance=2, **fields,
    )
    source(store, message=1002, content="맞아, 어제 처음으로 레이드를 깼어요")
    assert store.add_server_memory(
        1, sources=[ServerSourceRef("1002", "user")], importance=1, **fields,
    ) == item
    assert visible(store)[0]["trust"] == "single"
    assert visible(store)[0]["confirmations"] == 2


def test_low_importance_verified_admin_directive_still_applies(store):
    source(store, content="이번 서버 행사 공지는 이 채널에 올려 주세요.")
    item = store.add_server_memory(
        1, content="이번 서버 행사 공지는 이 채널에 올릴 것", evidence="이 채널에 올려 주세요",
        sources=[ServerSourceRef("1001", "user")], time_scope="planned", importance=1,
        usage_mode="directive", verified_admin_ids=frozenset({"100"}),
    )
    assert visible(store)[0]["id"] == item
    assert visible(store)[0]["trust"] == "admin"
    assert visible(store)[0]["usage_mode"] == "directive"


def test_deleting_source_removes_item_and_evidence_atomically(store):
    source(store)
    item = remember(store)
    assert store.forget_server_memory_source(1, 99, 1001) == 0
    assert len(visible(store)) == 1
    assert store.forget_server_memory_source(1, 10, 1001) == 1
    assert store._server_memories.sources(item) == []
    assert visible(store) == []


@pytest.mark.parametrize("action", ["forget", "purge_channel", "purge_realm", "purge_all"])
def test_all_existing_deletion_paths_remove_community_sources(store, action):
    source(store)
    item = remember(store)
    scope = Scope(1, 10, 100, True)
    if action == "forget":
        store.forget(scope)
    elif action == "purge_channel":
        store.purge_channel_memory(scope)
    elif action == "purge_realm":
        store.purge_realm_memory(scope)
    else:
        store.purge_all_memory()
    assert store._server_memories.items(1) == []
    assert store._server_memories.sources(item) == []


def test_live_permission_matrix_does_not_fall_back_to_old_channel_metadata(store):
    source(store, message=1001, channel=10)
    source(store, message=1002, channel=11)
    item = store.add_server_memory(
        1, content="공개 채널 두 곳에서 확인한 공지", evidence="매주 모임",
        sources=[ServerSourceRef("1001", "user"), ServerSourceRef("1002", "user")],
    )
    assert not visible(store, channels=(10,))
    assert visible(store, channels=(10, 11))[0]["id"] == item
    assert store._server_memories.purge_channel(1, 11) == 1
    assert visible(store, channels=(10, 11)) == []


def test_replaying_sources_neither_confirms_nor_resurrects(store):
    source(store)
    remember(store)
    remember(store)
    assert visible(store)[0]["confirmations"] == 1
    assert store.forget_server_memory_source(1, 10, 1001) == 1
    with pytest.raises(ValueError, match="explicitly"):
        remember(store)


@pytest.mark.asyncio
@pytest.mark.parametrize("withdraw", [None, "delete", "optout"])
async def test_multi_author_extraction_rechecks_consent_and_selects_by_tier(store, withdraw):
    from types import SimpleNamespace

    from hina_bot.ai.server_memory_extraction import extract_server_batch
    from hina_bot.core.config import Settings
    from hina_bot.core.server_memory_selection import select_server_rows

    for index in range(16):
        source(store, user=100 + index % 2, message=1001 + index)
    source(store, message=5000, direct=False, content="주변 대화")
    source(store, message=5001, channel=11, public=False, content="비공개")
    async def provider(operation, policy, payload, plan):
        assert operation == "extract_server_memory"
        assert len(payload["turns"]) == 16
        assert all(t["content"] == "이 서버는 매주 모임을 해요" for t in payload["turns"])
        if withdraw == "delete":
            store.forget_server_memory_source(1, 10, 1001)
        elif withdraw == "optout":
            store.set_server_memory_opt_out(1, 100, True)
        return SimpleNamespace(status="completed", output_text='[{"content":"매주 모임",'
            '"evidence":"매주 모임","sources":[{"role":"user","message_id":"1001"},'
            '{"role":"user","message_id":"1002"}],"keywords":["모임"],"usage_mode":"ambient",'
            '"time_scope":"recurring"}]')
    settings = Settings(discord_token="test", model="test", server_memory_read="off")
    llm = SimpleNamespace(settings=settings, _memory_request=provider,
                          usage=SimpleNamespace(routing_event=lambda *args, **kwargs: None))
    await extract_server_batch(llm, store, 1, 10)
    rows = visible(store)
    if withdraw:
        assert not rows
    else:
        assert len(rows) == 1 and rows[0]["trust"] == "corroborated"
        assert select_server_rows(rows, "안녕")[0]["tier"] == "S1"
        assert select_server_rows(rows, "모임")[0]["tier"] == "S2"
        assert select_server_rows(rows, "모임", lookup=True)[0]["tier"] == "S3"
        assert select_server_rows(rows, "다른 문제를 설명해 줘") == []


@pytest.mark.asyncio
async def test_server_recall_revalidates_discord_and_toggle_per_call(store):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    import discord

    from hina_bot.discord.server_memory import server_reader

    source(store)
    remember(store, keywords=["모임"])
    perms = SimpleNamespace(view_channel=True, read_message_history=True)
    channel = MagicMock(spec=discord.TextChannel)
    channel.permissions_for.return_value = perms
    guild = SimpleNamespace(default_role=object(), fetch_channel=AsyncMock(return_value=channel))
    guild.fetch_member = AsyncMock(side_effect=lambda uid: SimpleNamespace(id=uid, display_name=str(uid)))
    settings = SimpleNamespace(personal_memory_read_mode="legacy", server_memory_read="on")
    client = SimpleNamespace(store=store, settings=settings, events=MagicMock())
    read = server_reader(client, SimpleNamespace(guild=guild), Scope(1, 12, 200, True))
    store.set_user_memory_mode(200, "off")
    assert (await read("모임", lookup=True))[0]["tier"] == "S3"
    perms.view_channel = False
    assert not await read("모임", lookup=True)
    assert guild.fetch_channel.await_count == 2
    settings.server_memory_read = "off"
    perms.view_channel = True
    assert not await read("모임", lookup=True)
    assert guild.fetch_channel.await_count == 2


@pytest.mark.parametrize("relation", ["corrects", "conflicts"])
def test_low_importance_dispute_is_hidden_pending_operator_review(store, relation):
    source(store)
    original = remember(store)
    source(store, message=1002, content="모임이 취소됐어요")
    replacement = store.add_server_memory(1, content="모임 취소", evidence="취소",
        sources=[ServerSourceRef("1002", "user")], relation=relation, relation_target=original,
        time_scope="planned", importance=1)
    assert not visible(store)
    with pytest.raises(ValueError):
        store._server_memories.manage_item(2, replacement, "approve")
    store._server_memories.manage_item(1, original, "retract")
    store._server_memories.manage_item(1, replacement, "approve")
    assert [r["id"] for r in visible(store)] == [replacement]


@pytest.mark.asyncio
@pytest.mark.parametrize(("case_suffix", "content", "evidence", "time_scope", "source_role",
                          "importance", "event_at"), [
    ("low_value_one_off_ignored", "서버에서 물컵 이모지 도배", "물컵 이모지 도배",
     "episodic", "user", 1, None),
    ("meaningful_event_single_user", "서버 첫 단체 레이드 클리어", "첫 단체 레이드를 클리어",
     "episodic", "user", 2, "2026-10-29"),
    ("shared_schedule_single_user", "서버 첫 합평회 일정", "11월 7일 저녁 8시로 확정",
     "planned", "user", 2, "2026-11-07"),
    ("hina_character_claim_ignored", "히나는 선도부장", "게헨나 선도부장이야",
     "ongoing", "hina", 3, None),
    ("hina_algorithm_answer_ignored", "히나가 비트셋 DP 풀이를 제시함", "비트셋 DP",
     "episodic", "hina", 1, None),
    ("hina_answer_caveat_ignored", "히나가 정답을 보장하지 못한다고 밝힘", "정답도 보장 못 해",
     "episodic", "hina", 1, None),
    ("hina_community_action_observed", "서버 퀴즈 공동 우승 발표", "파랑 팀과 초록 팀이 공동 우승이야",
     "episodic", "hina", 2, None),
])
async def test_server_eval_scores_quality_fixtures(
    case_suffix, content, evidence, time_scope, source_role, importance, event_at,
):
    import json
    from types import SimpleNamespace

    from hina_bot.core.config import Settings
    from hina_bot.tooling.memory_extraction_eval import DEFAULT_CASES, load_cases
    from hina_bot.tooling.server_extraction_eval import run_server_case

    case, = load_cases(DEFAULT_CASES, ids=(f"server_extract_{case_suffix}",), target="server")

    async def request(operation, instructions, payload, plan):
        return SimpleNamespace(status="completed", output_text=json.dumps([{
            "content": content, "evidence": evidence, "time_scope": time_scope,
            "importance": importance, "event_at": event_at,
            "sources": [{
                "message_id": payload["turns"][0]["message_id"],
                "role": source_role, "evidence": evidence,
            }],
        }]))

    worker = SimpleNamespace(settings=Settings(discord_token="eval"), _memory_request=request,
                             usage=SimpleNamespace(routing_event=lambda *args, **kwargs: None))
    result = await run_server_case(worker, case)
    assert result["failures"] == []
    assert result["status"] == "passed"


@pytest.mark.asyncio
async def test_server_eval_scores_existing_corroboration_fixture():
    import json
    from types import SimpleNamespace

    from hina_bot.core.config import Settings
    from hina_bot.tooling.memory_extraction_eval import DEFAULT_CASES, load_cases
    from hina_bot.tooling.server_extraction_eval import run_server_case

    case, = load_cases(DEFAULT_CASES, ids=("server_extract_group_event_corroborated",), target="server")

    async def request(operation, instructions, payload, plan):
        rows = payload["turns"]
        return SimpleNamespace(status="completed", output_text=json.dumps([{
            "content": "서버 레이드를 클리어했어요", "evidence": "레이드",
            "time_scope": "episodic", "event_at": "2026-10-29",
            "sources": [{"message_id": rows[0]["message_id"], "role": "user", "evidence": "레이드"},
                        {"message_id": rows[1]["message_id"], "role": "user", "evidence": "세 시간"}],
        }]))

    worker = SimpleNamespace(settings=Settings(discord_token="eval"), _memory_request=request,
                             usage=SimpleNamespace(routing_event=lambda *args, **kwargs: None))
    result = await run_server_case(worker, case)
    assert result["failures"] == []
    assert result["status"] == "passed"


@pytest.mark.asyncio
async def test_consent_changed_between_partitions_blocks_next_provider_input(store):
    from types import SimpleNamespace

    from hina_bot.ai.server_memory_extraction import extract_server_batch
    from hina_bot.core.config import Settings

    for index in range(16):
        source(store, user=100 if index < 8 else 101, public=index >= 8, message=1001 + index)
    calls = []
    async def request(operation, instructions, payload, plan):
        calls.append({t["user_id"] for t in payload["turns"]})
        store.set_server_memory_opt_out(1, 101, True)
        return SimpleNamespace(status="completed", output_text="[]")
    worker = SimpleNamespace(settings=Settings(discord_token="test"), _memory_request=request)
    await extract_server_batch(worker, store, 1, 10)
    assert calls == [{"100"}]


def test_server_cooldown_only_records_use_in_delivered_text(store):
    source(store)
    item = remember(store, keywords=["모임"])
    refs = [{"id": item, "store": "server", "tier": "S1"}]
    store._server_memories.record_usage(refs, "반가워요.")
    assert visible(store)[0]["last_used_at"] is None
    store._server_memories.record_usage(refs, "다음 모임에서 만나요.")
    assert visible(store)[0]["last_used_at"] is not None


@pytest.mark.parametrize("action", ["source_deleted", "reply_deleted", "opt_out_then_in"])
def test_withdrawal_before_turn_commit_cannot_create_evidence(store, action):
    scope = Scope(1, 10, 100, True)
    with store.track_server_turn(scope, 1001):
        store.track_server_delivery(scope, 1001, 2001)
        if action == "opt_out_then_in":
            store.set_server_memory_opt_out(1, 100, True)
            store.set_server_memory_opt_out(1, 100, False)
        else:
            store.forget_server_memory_source(1, 10, 1001 if action == "source_deleted" else 2001)
        store.record_completed_turn(scope, 1001, "매주 모임", "응",
            context_provenance={"source_trigger_kind": "explicit", "assistant_message_ids": ["2001"]})
    with pytest.raises(ValueError, match="explicitly"):
        remember(store)


@pytest.mark.asyncio
@pytest.mark.parametrize("private,local,member,manage,history,public_parent,expected", [
    (False, False, False, False, True, True, True),
    (False, False, True, False, True, False, False),
    (False, True, True, False, True, False, True),
    (True, True, True, False, True, True, True),
    (True, True, False, False, True, True, False),
    (True, True, False, True, True, True, True),
    (True, False, True, True, True, True, False),
    (True, True, True, True, False, True, False),
])
async def test_thread_source_authority(private, local, member, manage, history, public_parent, expected):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    import discord

    from hina_bot.discord.server_memory import _authority

    reader = SimpleNamespace(id=200, display_name="reader")
    thread = MagicMock(spec=discord.Thread)
    thread.parent_id = 20
    thread.is_private.return_value = private
    thread.fetch_member = AsyncMock(return_value=reader)
    if not member:
        thread.fetch_member.side_effect = discord.NotFound(SimpleNamespace(status=404, reason="missing"), "")
    parent = MagicMock(spec=discord.TextChannel if private else discord.ForumChannel)
    parent.permissions_for.side_effect = [
        SimpleNamespace(view_channel=True, read_message_history=history, manage_threads=manage),
        SimpleNamespace(view_channel=public_parent, read_message_history=public_parent),
    ]
    guild = SimpleNamespace(fetch_member=AsyncMock(return_value=reader), default_role=object(),
                            fetch_channel=AsyncMock(side_effect=[thread, parent]))
    allowed, restricted, _ = await _authority(guild, Scope(1, 10 if local else 11, 200), {"10"}, set())
    assert ("10" in allowed) == expected
    assert ("10" in restricted) == (expected and (private or not public_parent))
