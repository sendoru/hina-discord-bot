from datetime import UTC, datetime, timedelta

from hina_bot.ai.contextual_routing import (
    RoutingAnchor,
    build_query,
    find_anchor,
    find_prior_user_request,
    is_followup,
    needs_context_grounding,
)
from hina_bot.ai.retrieval_decisions import decision_query
from hina_bot.ai.routing_plan import RoutingPlan, build_routing_plan
from hina_bot.ai.structured_memory_context import recent_own_texts
from hina_bot.core.routing import Scope
from hina_bot.core.store import Store


def test_short_followup_reuses_same_speaker_topic():
    store = Store.create(":memory:")
    scope = Scope(1, 10, 100)
    rows = [{
        "role": "user",
        "user_id": "100",
        "author_user_id": "100",
        "content": "카요코가 예전에 뭐 했어?",
    }]
    try:
        assert is_followup("그럼 걔는 히나랑 만난 적 있어?")
        anchor = find_anchor(store, scope, rows, use_memory=True)
        query = build_query("그럼 걔는 히나랑 만난 적 있어?", anchor.text)
        assert anchor.source == "own_prior_turn"
        assert "카요코" in query
        assert "히나랑 만난 적 있어?" in query
    finally:
        store.close()


def test_classifier_grounding_is_broader_than_route_followup():
    contextual = (
        "히나야 위에 얘기 연장선인데 목적의 의미를 가지는 to부정사는 "
        "어떻게 구분해야 돼"
    )
    assert not is_followup(contextual)
    assert needs_context_grounding(contextual)

    # A weak discourse marker can start a perfectly self-contained new topic.  The deterministic
    # follow-up heuristic may still inherit it, but that is not enough evidence to sample another
    # speaker's conversation into the semantic classifier.
    assert is_followup("근데 C++에서 virtual 함수가 뭐야?")
    assert not needs_context_grounding("근데 C++에서 virtual 함수가 뭐야?")

    assert needs_context_grounding("그럼 모레는?")
    assert needs_context_grounding("히나야 왜?")
    assert not needs_context_grounding("왜 하늘은 파란색이야?")
    assert needs_context_grounding("새 질문", has_explicit_reply=True)


def test_routing_plan_keeps_visible_turn_separate_from_expanded_query():
    store = Store.create(":memory:")
    scope = Scope(1, 10, 100)
    rows = [{
        "role": "user",
        "user_id": "100",
        "author_user_id": "100",
        "content": "서울 내일 날씨 어때?",
    }]
    try:
        plan = build_routing_plan(store, scope, "그럼 모레는?", rows)
        assert isinstance(plan, RoutingPlan)
        assert plan.visible_content == "그럼 모레는?"
        assert plan.expanded
        assert "서울" in plan.routing_query
        assert "모레" in plan.routing_query
        assert plan.anchor_source == "own_prior_turn"
        assert plan.prior_user_request == "서울 내일 날씨 어때?"
    finally:
        store.close()


def test_other_speaker_is_not_implicit_anchor():
    store = Store.create(":memory:")
    scope = Scope(1, 10, 100)
    rows = [{
        "role": "user",
        "user_id": "200",
        "author_user_id": "200",
        "content": "서울 내일 날씨 어때?",
    }]
    try:
        assert find_anchor(store, scope, rows, use_memory=False) == RoutingAnchor()
        assert find_prior_user_request(store, scope, rows, use_memory=False) == ""
    finally:
        store.close()


def test_explicit_reply_outweighs_rolling_same_speaker_context():
    store = Store.create(":memory:")
    scope = Scope(1, 10, 100)
    rows = [
        {"role": "user", "user_id": "100", "content": "다른 주제"},
        {
            "role": "user",
            "user_id": "200",
            "content": "서울 내일 날씨 어때?",
            "context_kind": "replied_message",
        },
    ]
    try:
        anchor = find_anchor(store, scope, rows, use_memory=False)
        assert anchor.text == "서울 내일 날씨 어때?"
        assert anchor.source == "explicit_reply"
        assert "서울" in build_query("그럼 모레는?", anchor.text)
    finally:
        store.close()


def test_statement_does_not_inherit_previous_route():
    assert not is_followup("그럼 좋아")


def test_explicit_bot_reply_and_prior_user_request_are_kept_separately():
    store = Store.create(":memory:")
    scope = Scope(1, 10, 100)
    rows = [
        {
            "role": "user",
            "author_user_id": "100",
            "content": "이 알고리즘의 시간 복잡도를 증명해 줘",
            "context_kind": "speaker_thread",
        },
        {
            "role": "assistant",
            "author_user_id": "999",
            "content": "귀납법으로 증명할 수 있어.",
            "context_kind": "replied_message",
        },
    ]
    try:
        plan = build_routing_plan(store, scope, "왜?", rows)
        assert plan.anchor == "귀납법으로 증명할 수 있어."
        assert plan.anchor_source == "explicit_reply"
        assert plan.prior_user_request == "이 알고리즘의 시간 복잡도를 증명해 줘"
    finally:
        store.close()


def test_conversation_history_is_an_owned_prior_request_source():
    store = Store.create(":memory:")
    scope = Scope(None, 10, 100)
    store.add(scope, 1, "이 오류의 원인을 찾아서 고쳐줘", "확인해볼게.")
    try:
        plan = build_routing_plan(store, scope, "왜?", [])
        assert plan.anchor_source == "conversation_history"
        assert plan.prior_user_request == "이 오류의 원인을 찾아서 고쳐줘"
    finally:
        store.close()


def test_external_explicit_reply_does_not_reuse_an_unrelated_complex_request():
    store = Store.create(":memory:")
    scope = Scope(1, 10, 100)
    rows = [
        {
            "role": "user",
            "author_user_id": "100",
            "content": "이 알고리즘의 시간 복잡도를 증명해 줘",
            "context_kind": "speaker_thread",
        },
        {
            "role": "user",
            "author_user_id": "200",
            "content": "이 코드를 분석해서 병목을 찾아야 한다",
            "context_kind": "replied_message",
        },
    ]
    try:
        plan = build_routing_plan(store, scope, "왜?", rows)
        assert plan.anchor_source == "explicit_reply"
        assert plan.prior_user_request == ""
    finally:
        store.close()


def _age_turn(store, message_id, *, hours=0, minutes=0):
    old_at = datetime.now(UTC) - timedelta(hours=hours, minutes=minutes)
    store.db.execute(
        "UPDATE turns SET created_at=? WHERE message_id=?",
        (old_at.isoformat(), str(message_id)),
    )
    store.db.commit()


def test_stale_sqlite_history_is_not_a_routing_anchor_or_previous_request():
    store = Store.create(":memory:")
    scope = Scope(None, 10, 100)
    try:
        store.add(scope, 1, "몇 시간 전 화제", "옛날 대답")
        _age_turn(store, 1, hours=9)
        plan = build_routing_plan(store, scope, "왜?", [])
        assert plan.anchor == ""
        assert plan.anchor_source == ""
        assert plan.prior_user_request == ""
    finally:
        store.close()


def test_session_gap_setting_is_respected_in_routing_fallback():
    store = Store.create(":memory:")
    scope = Scope(None, 10, 100)
    try:
        store.add(scope, 1, "특정 주제에 대해 얘기했어", "알겠어")
        _age_turn(store, 1, minutes=90)
        active = build_routing_plan(store, scope, "왜?", [], session_gap_minutes=240)
        expired = build_routing_plan(store, scope, "왜?", [], session_gap_minutes=60)
        assert active.anchor_source == "conversation_history"
        assert active.prior_user_request == "특정 주제에 대해 얘기했어"
        assert expired.anchor_source == ""
        assert expired.prior_user_request == ""
    finally:
        store.close()


def test_explicit_reply_stays_available_after_automatic_session_expiry():
    store = Store.create(":memory:")
    scope = Scope(1, 10, 100)
    try:
        store.add(scope, 1, "예전 대화", "오래된 답변")
        _age_turn(store, 1, hours=9)
        rows = [{
            "role": "assistant", "context_kind": "replied_message",
            "user_id": "999", "author_user_id": "999",
            "content": "오래전 답변에 직접 답장",
        }]
        plan = build_routing_plan(store, scope, "왜?", rows)
        assert plan.anchor_source == "explicit_reply"
        assert plan.anchor == "오래전 답변에 직접 답장"
        assert plan.prior_user_request == ""
    finally:
        store.close()


def test_zero_gap_allows_old_history_as_routing_fallback():
    store = Store.create(":memory:")
    scope = Scope(None, 10, 100)
    try:
        store.add(scope, 1, "며칠 전 얘기", "옛날 답변")
        _age_turn(store, 1, hours=72)
        plan = build_routing_plan(store, scope, "왜?", [], session_gap_minutes=0)
        assert plan.anchor_source == "conversation_history"
        assert plan.prior_user_request == "며칠 전 얘기"
    finally:
        store.close()



def test_followup_uses_direct_exchange_instead_of_same_authors_channel_reply():
    scope = Scope(1, 10, 100)
    store = Store.create(":memory:")
    try:
        store.add(scope, 10, "공연 추천해 줘", "이 공연 어때?")
        store.add(scope, 12, "브레이크 확인해 봐", "맞아",
                  context_provenance={"source_implicit_channel_reply": True})
        direct = {"message_id": "10", "author_user_id": "100", "role": "user",
                  "context_kind": "speaker_thread", "content": "공연 추천해 줘"}
        related = {"message_id": "12", "author_user_id": "100", "role": "user",
                   "context_kind": "speaker_related", "content": "브레이크 확인해 봐"}
        rows = [direct, related]
        plan = build_routing_plan(store, scope, "그건 왜?", rows, classifier_context_policy="full")
        assert plan.anchor == "공연 추천해 줘"
        assert plan.prior_user_request == "공연 추천해 줘"
        assert [item.text for item in plan.classifier_context] == ["공연 추천해 줘"]
        plan = build_routing_plan(store, scope, "그건 왜?", [related], classifier_context_policy="full")
        assert plan.anchor == "공연 추천해 줘"
        own = recent_own_texts(store, scope, datetime.now(UTC))
        assert own == ("공연 추천해 줘",)
        query = decision_query("그건 왜?", rows, user_id=100, policy="full", recent_own=own)
        assert query["recent_own"] == ["공연 추천해 줘"]
    finally:
        store.close()

def test_authorized_personal_snapshot_is_shared_by_followup_and_classifier():
    store = Store.create(":memory:")
    try:
        current = Scope(1, 10, 100)
        source = Scope(1, 20, 100, True)
        store.add(current, 100, "이전 주제", "이전 답변")
        store.record_completed_turn(source, 300, "다른 채널에서 했던 질문", "그 질문에 대한 답변")
        store.add(Scope(1, 20, 100), 400, "비공개였던 질문", "비공개 답변")
        turns = store.personal_history(current, [source])
        rows = [{
            "role": "user", "user_id": "100", "message_id": "200",
            "context_kind": "speaker_thread", "content": "오래된 현재 채널 질문",
        }]
        plan = build_routing_plan(store, current, "그럼 왜?", rows, personal_turns=turns)
        assert plan.anchor == "다른 채널에서 했던 질문"
        assert plan.prior_user_request == plan.anchor
        assert any(item.text == "그 질문에 대한 답변" for item in plan.classifier_context)
        assert not any("비공개" in item.text for item in plan.classifier_context)
        rows.append({"role": "user", "user_id": "100", "message_id": "500",
                     "context_kind": "replied_message", "content": "명시적 답장 대상"})
        plan = build_routing_plan(store, current, "그럼 왜?", rows, personal_turns=turns)
        assert plan.anchor == "명시적 답장 대상"
        no_history = build_routing_plan(store, current, "그럼 왜?", [], personal_turns=[])
        assert not no_history.anchor
    finally:
        store.close()


def test_snapshot_completion_order_is_independent_of_request_and_live_duplicate_order():
    store = Store.create(":memory:")
    current = Scope(1, 10, 100)
    source = Scope(1, 20, 100, True)
    try:
        # The earlier request completed last, as can happen across channels.
        store.record_completed_turn(source, 100, "A completed last", "A response")
        store.add(current, 200, "B completed first", "B response")
        _age_turn(store, 100, minutes=1)
        _age_turn(store, 200, minutes=2)
        turns = store.personal_history(current, [source])
        assert [row["message_id"] for row in turns] == ["200", "100"]
        live = [{"role": "user", "user_id": "100", "message_id": "200",
                 "context_kind": "speaker_thread", "content": "B live duplicate"}]
        for rows in ([], live):
            plan = build_routing_plan(store, current, "그럼 왜?", rows, personal_turns=turns)
            assert plan.anchor == plan.prior_user_request == "A completed last"
            assert [item.text for item in plan.classifier_context] == [
                "B completed first", "B response", "A completed last", "A response",
            ]
        # A genuinely newer unmatched live request can still become the anchor.
        live.append({"role": "user", "user_id": "100", "message_id": "300",
                     "context_kind": "speaker_thread", "content": "C live", "direct_trigger": True,
                     "at": datetime.now(UTC).isoformat()})
        plan = build_routing_plan(store, current, "그럼 왜?", live, personal_turns=turns)
        assert plan.anchor == plan.prior_user_request == "C live"
        assert plan.classifier_context[-1].text == "C live"
    finally:
        store.close()


def test_classifier_keeps_stored_question_when_live_copy_is_not_sampled():
    store = Store.create(":memory:")
    current = Scope(1, 10, 100)
    try:
        store.add(current, 100, "stored question", "stored answer",
                  context_provenance={"assistant_message_ids": ["101", "102"]})
        turns = store.personal_history(current)
        # Neither speaker_related nor a causal row excluded by its four-slot
        # limit can replace the stored request in the classifier.
        related = {"role": "user", "user_id": "100", "message_id": "100",
                   "context_kind": "speaker_related", "content": "unsampled copy"}
        fragment = {"role": "assistant", "reply_target_user_id": "100", "message_id": "101",
                    "context_kind": "speaker_thread", "content": "stored"}
        causal = [{**related, "context_kind": "reply_origin_request"}]
        causal.extend({"role": "assistant", "reply_target_user_id": "100", "message_id": str(i),
                       "context_kind": "reply_origin_source", "content": f"causal-{i}"}
                      for i in range(500, 504))
        for rows in ([related, fragment], [*causal, fragment]):
            plan = build_routing_plan(store, current, "그럼 왜?", rows, personal_turns=turns,
                                      classifier_context_policy="full")
            texts = [item.text for item in plan.classifier_context]
            assert texts.count("stored question") == 1
            assert texts.count("stored answer") == 1
            assert "unsampled copy" not in texts
            assert "stored" not in texts
        # A complete *selected* causal copy may replace the stored question.
        plan = build_routing_plan(store, current, "그럼 왜?", [
            {**related, "context_kind": "replied_message", "content": "stored question"},
        ], personal_turns=turns, classifier_context_policy="full")
        assert [item.text for item in plan.classifier_context].count("stored question") == 1
    finally:
        store.close()


def test_side_reply_is_context_but_not_a_direct_prior_request():
    store = Store.create(":memory:")
    current = Scope(1, 10, 100)
    source = Scope(1, 20, 100, True)
    try:
        store.add(current, 100, "direct request", "direct answer")
        store.record_completed_turn(source, 200, "reply to another person", "Hina's side reply",
                                    context_provenance={"source_implicit_channel_reply": True})
        turns = store.personal_history(current, [source])
        plan = build_routing_plan(store, current, "그럼 왜?", [], personal_turns=turns)
        assert plan.anchor == plan.prior_user_request == "direct request"
        assert [(item.kind, item.text) for item in plan.classifier_context][-2:] == [
            ("personal_side_reply", "reply to another person"),
            ("personal_side_reply", "Hina's side reply"),
        ]
    finally:
        store.close()
