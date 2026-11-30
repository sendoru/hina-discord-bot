from hina_bot.ai.information_pipeline import LLM
from hina_bot.core.routing import Scope
from hina_bot.core.store import Store


def test_uses_exact_recent_turns_not_already_in_channel_context():
    store = Store.create(":memory:")
    scope = Scope(1, 10, 100, True)
    try:
        store.add(scope, 1, "one", "reply one")
        store.add(scope, 2, "two", "reply two")
        store.add(scope, 3, "three", "reply three")
        rows = LLM._server_recent_conversation(
            store,
            scope,
            [{"message_id": 3, "content": "three"}],
            12000,
        )
        assert [row["user"] for row in rows] == ["one", "two"]
    finally:
        store.close()


def test_dedup_does_not_backfill_older_turns():
    store = Store.create(":memory:")
    scope = Scope(1, 10, 100, True)
    try:
        for i in range(1, 7):
            store.add(scope, 100 + i, f"q{i}", f"a{i}")
        rows = LLM._server_recent_conversation(
            store,
            scope,
            [
                {"message_id": 105, "content": "q5"},
                {"message_id": 106, "content": "q6"},
            ],
            16,
        )
        assert [row["user"] for row in rows] == ["q3", "q4"]
    finally:
        store.close()


def test_advanced_cursor_does_not_remove_exact_recent_tail():
    store = Store.create(":memory:")
    scope = Scope(1, 10, 100, True)
    try:
        store.add(scope, 11, "before", "before reply")
        through = store.history(scope)[-1]["id"]
        store.save_memory_extraction_cursor(scope, through)
        store.add(scope, 12, "after", "after reply")
        rows = LLM._server_recent_conversation(store, scope, [], 12000)
        assert [row["user"] for row in rows] == ["before", "after"]
        assert [row["hina"] for row in rows] == ["before reply", "after reply"]
    finally:
        store.close()


def test_server_recent_context_admits_more_than_four_turns():
    store = Store.create(":memory:")
    scope = Scope(1, 10, 100, True)
    try:
        for i in range(1, 7):
            store.add(scope, 100 + i, f"q{i}", f"a{i}")
        rows = LLM._server_recent_conversation(store, scope, [], 12000)
        assert [row["user"] for row in rows] == ["q1", "q2", "q3", "q4", "q5", "q6"]
    finally:
        store.close()


def test_dm_does_not_use_server_recent_context():
    store = Store.create(":memory:")
    scope = Scope(None, 20, 100)
    try:
        store.add(scope, 21, "dm", "dm reply")
        assert LLM._server_recent_conversation(store, scope, [], 12000) == []
    finally:
        store.close()

def test_server_and_dm_share_complete_turn_character_budget():
    store = Store.create(":memory:")
    server = Scope(1, 10, 100, True)
    dm = Scope(None, 20, 100)
    try:
        for scope in (server, dm):
            store.add(scope, 1 if scope == server else 11, "old", "reply")
            store.add(scope, 2 if scope == server else 12, "longer", "reply")
            store.add(scope, 3 if scope == server else 13, "new", "ok")
        for budget, expected in ((0, []), (4, []), (5, ["new"]),
                                 (15, ["new"]), (16, ["longer", "new"]),
                                 (24, ["old", "longer", "new"])):
            rows = LLM._server_recent_conversation(store, server, [], budget)
            history, _ = LLM._dm_conversation_history(store, dm, budget)
            assert [row["user"] for row in rows] == expected
            assert [row["content"] for row in history if row["role"] == "user"] == expected
    finally:
        store.close()


def test_server_recent_respects_existing_store_history_turns():
    store = Store.create(":memory:", history_turns=5)
    scope = Scope(1, 10, 100, True)
    try:
        for i in range(1, 8):
            store.add(scope, 100 + i, f"q{i}", f"a{i}")
        rows = LLM._server_recent_conversation(store, scope, [], 12000)
        assert [row["user"] for row in rows] == ["q3", "q4", "q5", "q6", "q7"]
    finally:
        store.close()
