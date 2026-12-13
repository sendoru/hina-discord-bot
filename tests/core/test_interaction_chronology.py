from datetime import UTC, datetime

import pytest

from hina_bot.core.routing import Scope
from hina_bot.core.store import Store

EARLY = (3650 * 86400000 << 22) + 1000
LATE = EARLY + (86400000 << 22)
SCOPE = Scope(1, 10, 100)


def record(store, scope, mid, kind="explicit", deliveries=()):
    store.record_completed_turn(
        scope, mid, "user text", "reply",
        context_provenance={"source_trigger_kind": kind, "assistant_message_ids": list(deliveries)},
    )


def test_chronology_is_order_independent_and_scope_local():
    store = Store.create(":memory:")
    try:
        record(store, SCOPE, LATE)
        record(store, SCOPE, EARLY)
        record(store, Scope(1, 20, 100), EARLY - 100)
        record(store, Scope(1, 10, 200), EARLY - 200)
        expected = store.interaction_history(SCOPE)
        assert expected["history_completeness"] == "partial"
        assert expected["scope"] == "current_channel_or_dm"
        start = datetime.fromisoformat(expected["first_known_interaction_at"])
        end = datetime.fromisoformat(expected["last_known_interaction_at"])
        assert start.tzinfo == UTC and (end - start).days == 1
        with store.db:
            store.db.execute("DELETE FROM turns")
        assert store.interaction_history(SCOPE) == expected
        store.set_memory_mode_override(SCOPE.channel, "off")
        assert store.interaction_history(SCOPE) is None
        store.set_memory_mode_override(SCOPE.channel, None)
        store.set_chat_log_mode_override(SCOPE.channel, "off")
        assert store.interaction_history(SCOPE) is None
    finally:
        store.close()


@pytest.mark.parametrize("kind", ["bot", "withdrawn", "unknown"])
def test_non_admitted_sources_do_not_create_history(kind):
    store = Store.create(":memory:")
    try:
        record(store, SCOPE, EARLY, kind)
        assert store.interaction_history(SCOPE) is None
    finally:
        store.close()


@pytest.mark.parametrize("operation", ["forget", "purge_channel_memory", "purge_realm_memory", "purge_all_memory"])
def test_explicit_memory_deletion_clears_chronology(operation):
    store = Store.create(":memory:")
    try:
        record(store, SCOPE, EARLY)
        if operation == "purge_all_memory":
            store.purge_all_memory()
        else:
            getattr(store, operation)(SCOPE)
        assert store.interaction_history(SCOPE) is None
    finally:
        store.close()


def test_deleted_delivery_invalidates_endpoint():
    store = Store.create(":memory:")
    try:
        record(store, SCOPE, EARLY, deliveries=[str(EARLY + 1)])
        store.forget_server_memory_source(1, 10, EARLY + 1)
        assert store.interaction_history(SCOPE) is None
    finally:
        store.close()
