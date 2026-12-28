import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from hina_bot.core.admin_commands import (
    AdminCommand,
    claim_next_admin_command,
    finish_admin_command,
)
from hina_bot.core.channel_context_config import CHANNEL_CONTEXT_SETTINGS, recent_context_kwargs
from hina_bot.core.config import Settings
from hina_bot.core.db_schema import initialize_connection
from hina_bot.core.runtime_config import PROVIDER_ROUTE_KEYS, RUNTIME_SETTING_SPECS, RuntimeSettings
from hina_bot.core.store import Store
from hina_bot.dashboard.app import create_app
from hina_bot.dashboard.config import DashboardSettings
from hina_bot.dashboard.routes.admin_runtime import RUNTIME_CONFIG_SECTIONS, _runtime_sections
from hina_bot.discord.admin_commands import execute_admin_command
from hina_bot.discord.target_recent import TargetAwareRecentMessages


@pytest.mark.asyncio
async def test_runtime_admin_command_uses_runtime_settings_and_side_effects():
    store = Store.create(":memory:")
    settings = RuntimeSettings(
        Settings(discord_token="test", channel_context_chars=6000),
        store,
    )
    recent = NS(budget=6000, clear_all=Mock())
    client = NS(settings=settings, recent=recent)

    result = await execute_admin_command(
        client,
        AdminCommand(
            id=1,
            request_id="a" * 32,
            actor="local-dashboard",
            action="runtime.set",
            target="channel_context_chars",
            payload={"key": "channel_context_chars", "value": "4200"},
        ),
    )
    assert settings.channel_context_chars == 4200
    assert recent.budget == 4200
    assert result["source"] == "db"

    result = await execute_admin_command(
        client,
        AdminCommand(
            id=2,
            request_id="b" * 32,
            actor="local-dashboard",
            action="runtime.reset",
            target="channel_context_chars",
            payload={"key": "channel_context_chars"},
        ),
    )
    assert settings.channel_context_chars == 6000
    assert recent.budget == 6000
    assert result["source"] == "startup"
    store.close()


@pytest.mark.asyncio
async def test_recent_window_runtime_change_invalidates_hydration_state():
    store = Store.create(":memory:")
    settings = RuntimeSettings(Settings(discord_token="test"), store)
    recent = NS(ttl=3600, clear_all=Mock())
    client = NS(settings=settings, recent=recent)
    try:
        result = await execute_admin_command(
            client,
            AdminCommand(
                id=3, request_id="e" * 32, actor="local-dashboard",
                action="runtime.set", target="recent_context_window_minutes",
                payload={"key": "recent_context_window_minutes", "value": "720"},
            ),
        )
        assert result["source"] == "db"
        assert recent.ttl == 43200
        recent.clear_all.assert_called_once()

        result = await execute_admin_command(
            client,
            AdminCommand(
                id=4, request_id="f" * 32, actor="local-dashboard",
                action="runtime.reset", target="recent_context_window_minutes",
                payload={"key": "recent_context_window_minutes"},
            ),
        )
        assert result["source"] == "startup"
        assert recent.ttl == 3600
        assert recent.clear_all.call_count == 2
    finally:
        store.close()


def test_runtime_config_sections_cover_all_current_settings_and_fallback():
    classified = [
        key
        for _, _, _, keys in RUNTIME_CONFIG_SECTIONS
        for key in keys
    ]
    assert len(classified) == len(set(classified))
    assert set(classified).issubset(RUNTIME_SETTING_SPECS)

    rows = [{"key": key} for key in RUNTIME_SETTING_SPECS]
    rows.append({"key": "new_unclassified_setting"})
    sections = _runtime_sections(rows)
    assert [section["id"] for section in sections] == [
        *(section_id for section_id, _, _, _ in RUNTIME_CONFIG_SECTIONS),
        "other",
    ]
    assert sections[-1]["rows"] == [{"key": "new_unclassified_setting"}]
    assert sum(len(section["rows"]) for section in sections) == len(rows)


def test_runtime_dashboard_post_only_enqueues_command(tmp_path):
    database = tmp_path / "hina.sqlite3"
    store = Store.create(str(database))
    initialize_connection(store.db, ("admin",))
    RuntimeSettings(Settings(discord_token="test"), store)
    store.close()
    settings = DashboardSettings(
        database_path=str(database),
        usage_log_path=str(tmp_path / "usage.jsonl"),
        event_log_path=str(tmp_path / "events.jsonl"),
        write_enabled=True,
    )
    app = create_app(settings)

    with TestClient(app) as client:
        response = client.post(
            "/admin/runtime/set",
            data={
                "_csrf": app.state.admin_writer.csrf_token,
                "_request_id": "c" * 32,
                "key": "channel_context_chars",
                "value": "4300",
            },
            follow_redirects=False,
        )
    assert response.status_code == 303

    db = sqlite3.connect(database)
    row = db.execute(
        "SELECT action,target,payload_json,status FROM admin_commands"
    ).fetchone()
    assert row == (
        "runtime.set",
        "channel_context_chars",
        '{"key":"channel_context_chars","value":"4300"}',
        "pending",
    )
    assert db.execute("SELECT COUNT(*) FROM runtime_config").fetchone()[0] == 0
    db.close()



def test_runtime_dashboard_edits_overrides_inline(tmp_path):
    database = tmp_path / "hina.sqlite3"
    store = Store.create(str(database))
    initialize_connection(store.db, ("admin",))
    settings = RuntimeSettings(
        Settings(
            discord_token="test",
            call_prefixes=("히나야", "히나"),
            always_reply_channel_ids=frozenset({1554321651473195059, 1555043087308598066}),
            channel_context_chars=6200,
            history_max_chars=9876,
        ),
        store,
    )
    settings.capture_startup_snapshot()
    store.settings.set_runtime_value("personal_memory_read_mode", '"shadow"')
    settings.set_text("channel_context_chars", "4300")
    settings.set_text("CALL_PREFIXES", "히나야, 히나 , 선도부장")
    store.close()
    app = create_app(
        DashboardSettings(
            database_path=str(database),
            usage_log_path=str(tmp_path / "usage.jsonl"),
            event_log_path=str(tmp_path / "events.jsonl"),
        )
    )

    with TestClient(app) as client:
        response = client.get("/admin/runtime")

    assert response.status_code == 200
    assert 'class="runtime-config-table"' in response.text
    assert 'data-runtime-config-search-input' in response.text
    assert 'data-runtime-config-no-results' in response.text
    assert 'id="runtime-config-section-memory"' in response.text
    assert 'id="runtime-config-section-logging"' in response.text
    assert response.text.count('class="runtime-config-section"') == len(RUNTIME_CONFIG_SECTIONS)
    assert response.text.count('data-runtime-config-setting-row') == len(RUNTIME_SETTING_SPECS)

    assert 'data-runtime-config-help-toggle="channel_context_chars"' in response.text
    assert 'id="runtime-config-help-channel_context_chars"' in response.text
    assert 'data-runtime-config-help-row="channel_context_chars"' in response.text
    assert "현재 서버 채널 문맥에 선택되는 모든 유형의 본문 문자 수 합계 상한" in response.text
    assert "전체 · 최대 문자 수" in response.text
    assert 'id="runtime-config-section-channel_context"' in response.text
    assert 'id="runtime-config-section-channel_collection"' in response.text
    for key, spec in CHANNEL_CONTEXT_SETTINGS.items():
        assert f'id="runtime-{key}"' in response.text
        assert spec.label in response.text
    assert "<strong>Type</strong> <code>integer</code>" in response.text
    assert "range: 0–12000" in response.text
    assert "none / null / off / - clears the value" in response.text
    assert "<th>Set</th>" not in response.text
    assert 'class="runtime-config-action-header"' in response.text
    assert "data-runtime-config-action-view" in response.text
    assert "data-runtime-config-action-edit" in response.text
    assert 'form="runtime-config-form-channel_context_chars"' in response.text
    assert 'colspan="5"' in response.text
    assert "data-runtime-config-editor" in response.text
    assert "data-runtime-config-form" in response.text
    assert "Set override" in response.text
    assert "Edit" in response.text
    assert 'value="4300"' in response.text
    assert 'aria-label="Override value for CHANNEL_CONTEXT_CHARS"' in response.text
    assert 'id="runtime-dm_always_reply"' in response.text
    assert '<option value="off"' in response.text
    assert '<option value="on"' in response.text
    assert 'id="runtime-external_context_policy"' in response.text
    assert '<option value="full" selected' in response.text
    assert '<option value="decision_shadow"' not in response.text
    assert '<option value="shadow"' not in response.text
    assert '<option value="bot_interactions_only"' in response.text
    assert '<option value="full"' in response.text
    assert 'id="runtime-decision_timeout_seconds"' in response.text
    assert 'aria-label="Override value for DECISION_TIMEOUT_SECONDS"' in response.text
    assert 'id="runtime-gemini_thinking_level"' in response.text
    assert '<option value="minimal"' in response.text
    assert '<option value="high"' in response.text
    assert 'id="runtime-channel_context_chars"' in response.text
    assert 'id="runtime-channel_related_context_max_chars"' in response.text
    assert 'id="runtime-channel_related_context_max_messages"' in response.text
    assert 'id="runtime-context_input_mode"' not in response.text
    assert 'id="runtime-recent_context_window_minutes"' in response.text
    assert 'id="runtime-conversation_session_gap_minutes"' in response.text
    assert 'aria-label="Override value for CONVERSATION_SESSION_GAP_MINUTES"' in response.text
    assert 'aria-label="Override value for RECENT_CONTEXT_WINDOW_MINUTES"' in response.text
    assert 'type="number"' in response.text
    assert 'min="0"' in response.text
    assert 'max="12000"' in response.text
    assert 'step="1"' in response.text
    assert 'id="runtime-model_routing_smart_threshold"' in response.text
    assert 'min="0.1"' in response.text
    assert 'max="10.0"' in response.text
    assert 'step="any"' in response.text
    assert 'id="runtime-model"' in response.text
    assert 'id="runtime-answer_timeout_seconds"' in response.text
    assert 'aria-label="Override value for ANSWER_TIMEOUT_SECONDS"' in response.text
    assert 'maxlength="200"' in response.text
    assert "startup 6200" in response.text
    assert ">9876</code>" in response.text
    assert 'value="9876"' in response.text
    assert 'data-runtime-collection-manage="call_prefixes"' in response.text
    assert 'data-runtime-collection-row="call_prefixes"' in response.text
    assert 'data-kind="prefixes"' in response.text
    assert 'data-max-items="20"' in response.text
    assert 'data-empty-allowed="false"' in response.text
    assert 'data-runtime-collection-manage="always_reply_channel_ids"' in response.text
    assert 'data-kind="discord_ids"' in response.text
    assert 'data-max-items="100"' in response.text
    assert 'data-empty-allowed="true"' in response.text
    assert "선도부장" in response.text
    assert 'data-value="히나 "' in response.text
    assert '히나␠' in response.text
    assert '공백은 ␠로 표시' in response.text
    assert "1554321651473195059" in response.text
    assert "Startup baseline" in response.text
    assert "runtime-config.js" in response.text
    assert "runtime-config-help-toggle" in response.text



def test_runtime_collection_dashboard_posts_full_desired_value(tmp_path):
    database = tmp_path / "hina.sqlite3"
    store = Store.create(str(database))
    initialize_connection(store.db, ("admin",))
    RuntimeSettings(
        Settings(
            discord_token="test",
            call_prefixes=("히나야",),
        ),
        store,
    )
    store.close()
    app = create_app(
        DashboardSettings(
            database_path=str(database),
            usage_log_path=str(tmp_path / "usage.jsonl"),
            event_log_path=str(tmp_path / "events.jsonl"),
            write_enabled=True,
        )
    )

    with TestClient(app) as client:
        response = client.post(
            "/admin/runtime/set",
            data={
                "_csrf": app.state.admin_writer.csrf_token,
                "_request_id": "d" * 32,
                "key": "call_prefixes",
                "value": "히나야, 히나 , 선도부장 ",
            },
            follow_redirects=False,
        )

    assert response.status_code == 303
    db = sqlite3.connect(database)
    row = db.execute(
        "SELECT action,target,payload_json,status FROM admin_commands"
    ).fetchone()
    assert row == (
        "runtime.set",
        "call_prefixes",
        '{"key":"call_prefixes","value":"히나야, 히나 , 선도부장 "}',
        "pending",
    )
    db.close()


@pytest.mark.asyncio
async def test_runtime_reset_all_applies_side_effects():
    store = Store.create(":memory:")
    try:
        settings = RuntimeSettings(Settings(discord_token="test"), store)
        settings.set_text("channel_context_chars", "4300")
        settings.set_text("recent_context_window_minutes", "90")
        recent = NS(budget=4300, ttl=5400, clear_all=Mock())
        result = await execute_admin_command(
            NS(settings=settings, recent=recent),
            AdminCommand(1, "a" * 32, "local-dashboard", "runtime.reset_all", "all", {}),
        )
        assert result == {"cleared": 2, "source": "startup"}
        assert recent.budget == settings.base.channel_context_chars
        assert recent.ttl == settings.base.recent_context_window_minutes * 60
        recent.clear_all.assert_called_once()
    finally:
        store.close()


def test_runtime_reset_all_dashboard_requires_confirmation_and_enqueues(tmp_path):
    database = tmp_path / "hina.sqlite3"
    store = Store.create(str(database))
    initialize_connection(store.db, ("admin",))
    settings = RuntimeSettings(Settings(discord_token="test"), store)
    settings.capture_startup_snapshot()
    settings.set_text("channel_context_chars", "4300")
    store.settings.set_runtime_value("obsolete", "invalid")
    store.close()
    app = create_app(DashboardSettings(
        database_path=str(database),
        usage_log_path=str(tmp_path / "usage.jsonl"),
        event_log_path=str(tmp_path / "events.jsonl"),
        write_enabled=True,
    ))
    with TestClient(app) as client:
        assert "Clear All Overrides (2)" in client.get("/admin/runtime").text
        form = {"_csrf": app.state.admin_writer.csrf_token, "_request_id": "a" * 32}
        url = "/admin/runtime/reset-all"
        assert client.post(url, data=form).status_code == 422
        assert client.post(url, data={**form, "confirm": "yes", "_csrf": "bad"}).status_code == 403
        response = client.post(url, data={**form, "confirm": "yes"}, follow_redirects=False)
        assert response.status_code == 303
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT action,target,status FROM admin_commands").fetchone() == (
            "runtime.reset_all", "all", "pending",
        )
        assert db.execute("SELECT COUNT(*) FROM runtime_config").fetchone()[0] == 2


def test_runtime_dashboard_json_summary_file_baseline_and_override(tmp_path):
    database = tmp_path / "hina.sqlite3"
    store = Store.create(str(database))
    initialize_connection(store.db, ("admin",))
    try:
        runtime = RuntimeSettings(
            Settings(
                discord_token="test",
                openrouter_request_options={"provider": {"sort": "latency"}},
                openrouter_request_options_file="config/preferences.json",
            ),
            store,
        )
        runtime.capture_startup_snapshot()
        runtime.set_text("OPENROUTER_REQUEST_OPTIONS", json.dumps({
            "provider": {"sort": "price", "zdr": True},
            "metadata": {"tag": "a" * 240},
        }))
    finally:
        store.close()
    app = create_app(
        DashboardSettings(
            database_path=str(database),
            usage_log_path=str(tmp_path / "usage.jsonl"),
            event_log_path=str(tmp_path / "events.jsonl"),
        )
    )
    with TestClient(app) as client:
        response = client.get("/admin/runtime")
    assert response.status_code == 200
    assert "JSON · 2 properties" in response.text
    assert "Startup (file) · 1 properties" in response.text
    assert '<textarea id="runtime-openrouter_request_options"' in response.text
    assert "data-runtime-json-format" in response.text


@pytest.mark.parametrize(
    ("path", "fields", "action", "target"),
    [
        ("set", {"key": "channel_context_chars", "value": "4300"}, "runtime.set", "channel_context_chars"),
        ("reset", {"key": "channel_context_chars"}, "runtime.reset", "channel_context_chars"),
        ("reset-all", {"confirm": "yes"}, "runtime.reset_all", "all"),
    ],
)
def test_runtime_dashboard_async_submission(tmp_path, path, fields, action, target):
    database = tmp_path / "hina.sqlite3"
    store = Store.create(str(database))
    initialize_connection(store.db, ("admin",))
    store.close()
    app = create_app(DashboardSettings(
        database_path=str(database),
        usage_log_path=str(tmp_path / "usage.jsonl"),
        event_log_path=str(tmp_path / "events.jsonl"),
        write_enabled=True,
    ))
    payload = {
        "_csrf": app.state.admin_writer.csrf_token,
        "_request_id": "a" * 32,
        **fields,
    }
    with TestClient(app) as client:
        response = client.post(
            f"/admin/runtime/{path}", data=payload,
            headers={"accept": "application/json"}, follow_redirects=False,
        )
        assert response.status_code == 202
        command_id = response.json()["command_id"]
        status = client.get(f"/admin/commands/{command_id}").json()
        assert status["status"] == "pending"
        assert status["action"] == action
        assert status["target"] == target
        repeated = client.post(
            f"/admin/runtime/{path}", data=payload,
            headers={"accept": "application/json"},
        )
        assert repeated.status_code == 202
        assert repeated.json()["command_id"] == command_id
        invalid = client.post(
            f"/admin/runtime/{path}", data={**payload, "_csrf": "invalid"},
            headers={"accept": "application/json"},
        )
        assert invalid.status_code == 403
        page = client.get("/admin/runtime")
        assert 'id="runtime-setting-channel_context_chars"' in page.text
        assert "data-runtime-recent-actions" in page.text
        assert "runtime-config-async.js" in page.text
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT COUNT(*) FROM admin_commands").fetchone()[0] == 1


AUDIT_ROUTE_RESULT = json.dumps({
    "provider": "openrouter",
    **{
        key: "synthetic-lab/" + "long-provider-model-identifier-" * 5 + key
        for key in ("model", "fast_model", "smart_model", "output_repair_model")
    },
    "source": "db",
})
AUDIT_LONG_ACTION = "runtime.fixture." + "long-action-identifier-" * 12 + "<action&>"
AUDIT_LONG_TARGET = "guild:123456789012345678:channel:" + "long-target-identifier-" * 12 + "<target&>"
AUDIT_ERROR = ("Provider rejected the route.\n" + "synthetic_error_payload_" * 25)[:500]
RUNTIME_VIEWPORTS = (320, 360, 390, 420, 768, 1440)


def seed_runtime_browser_database(tmp_path):
    database = tmp_path / "hina.sqlite3"
    store = Store.create(str(database))
    initialize_connection(store.db, ("admin",))
    runtime = RuntimeSettings(Settings(
        discord_token="test", channel_context_chars=6000,
        openrouter_request_options={"future_option": "a" * 4096},
    ), store)
    runtime.capture_startup_snapshot()
    runtime.set_text("cooldown", "7")
    store.settings.set_runtime_value("empty_response_reply", "invalid JSON")
    scope = "guild:123456789012345678:channel:987654321098765432"
    store.set_chat_log_mode_override(scope, "off")
    store.set_note("guild:123456789012345678:user:987654321098765432", "Synthetic note")
    with store.db:
        store.db.executemany(
            """INSERT INTO admin_commands
               (id, request_id, actor, action, target, status, result_json, error_type,
                error_message, created_at)
               VALUES (?, ?, 'fixture', ?, ?, ?, ?, ?, ?, '2026-11-30 11:23:00')""",
            (
                (223, "prompt-result", "instruction.add", "fixture.rule", "succeeded",
                 json.dumps({"id": "long-rule-" * 50}), "", ""),
                (224, "prompt-error", "knowledge.add", "world_fact:fixture", "failed",
                 "{}", "ValidationError", AUDIT_ERROR),
                (225, "state-result", "note.set", "guild:1:user:123456789012345678", "succeeded",
                 json.dumps({"target": "long-target-" * 50}), "", ""),
                (226, "runtime-error", "runtime.provider", "provider", "failed",
                 "{}", "ValidationError", AUDIT_ERROR),
                (227, "runtime-result", "runtime.provider", "provider", "succeeded",
                 AUDIT_ROUTE_RESULT, "", ""),
                (228, "runtime-no-payload", AUDIT_LONG_ACTION, AUDIT_LONG_TARGET, "succeeded",
                 "{}", "", ""),
                (229, "runtime-long-identifiers", AUDIT_LONG_ACTION, AUDIT_LONG_TARGET, "succeeded",
                 '{"synthetic": true}', "", ""),
                (123456789, "state-error", "memory.purge", "guild:1:channel:987654321098765432",
                 "failed", "{}", "ValidationError", AUDIT_ERROR),
            ),
        )
    store.close()
    return database


def runtime_browser_app(tmp_path, database, *, write_enabled):
    return create_app(DashboardSettings(
        database_path=str(database),
        usage_log_path=str(tmp_path / "usage.jsonl"),
        event_log_path=str(tmp_path / "events.jsonl"),
        write_enabled=write_enabled,
    ))


@pytest.fixture
def runtime_browser(tmp_path, request):
    playwright = pytest.importorskip("playwright.sync_api")
    import socket
    import threading

    import uvicorn

    database = seed_runtime_browser_database(tmp_path)
    app = runtime_browser_app(tmp_path, database, write_enabled=getattr(request, "param", True))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            with playwright.sync_playwright() as driver:
                browser = driver.chromium.launch()
                page = browser.new_page(base_url=f"http://127.0.0.1:{port}")
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto("/admin/runtime")
                yield page, database
                assert errors == []
                browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=5)


def test_browser_runtime_save_reset_and_failure_without_navigation(runtime_browser):
    page, database = runtime_browser
    from urllib.parse import parse_qs

    from playwright.sync_api import expect

    def submit(route):
        response = route.fetch()
        command_id = response.json()["command_id"]
        form = parse_qs(route.request.post_data or "")
        store = Store.open_existing(str(database))
        try:
            runtime = RuntimeSettings(Settings(discord_token="test", channel_context_chars=6000), store)
            if form.get("value") == ["4400"]:
                store.db.execute(
                    "UPDATE admin_commands SET status='failed',error_message='fixture rejection' WHERE id=?",
                    (command_id,),
                )
            else:
                if route.request.url.endswith("/reset"):
                    runtime.reset(form["key"][0])
                else:
                    runtime.set_text(form["key"][0], form["value"][0])
                store.db.execute("UPDATE admin_commands SET status='succeeded' WHERE id=?", (command_id,))
            store.db.commit()
        finally:
            store.close()
        route.fulfill(response=response)

    page.route("**/admin/runtime/set", submit)
    page.route("**/admin/runtime/reset", submit)
    page.evaluate("window.runtimeTestSentinel = 123")
    search = page.locator("[data-runtime-config-search-input]")
    search.fill("chars")
    first = page.locator("#runtime-setting-channel_context_chars")
    other = page.locator("#runtime-setting-history_max_chars")
    other.locator("[data-runtime-config-edit]").click()
    other.locator("[data-runtime-config-input]").fill("7777")
    first.locator("[data-runtime-config-edit]").click()
    first.locator("[data-runtime-config-input]").fill("4400")
    first.locator('[data-runtime-config-action-edit] button[type="submit"]').click()
    expect(first.locator("[data-runtime-command-status]")).to_contain_text("fixture rejection")
    assert first.locator("[data-runtime-config-input]").input_value() == "4400"
    first.locator("[data-runtime-config-input]").fill("4300")
    first.locator('[data-runtime-config-action-edit] button[type="submit"]').click()
    expect(first.locator("[data-runtime-command-status]")).to_contain_text("Applied")
    assert first.locator(".runtime-config-current-value > code").inner_text() == "4300"
    assert other.locator("[data-runtime-config-input]").input_value() == "7777"
    assert search.input_value() == "chars"
    assert page.evaluate("window.runtimeTestSentinel") == 123
    first.locator(".runtime-config-reset button").click()
    expect(first.locator("[data-runtime-command-status]")).to_contain_text("Applied")
    assert first.locator(".runtime-config-current-value > code").inner_text() == "6000"
    assert other.locator("[data-runtime-config-input]").input_value() == "7777"
    assert page.evaluate("window.runtimeTestSentinel") == 123


@pytest.mark.parametrize("width", [1280, 390])
def test_browser_runtime_long_openrouter_json_keeps_table_width(runtime_browser, width):
    page, _ = runtime_browser
    page.set_viewport_size({"width": width, "height": 900})
    page.locator("[data-runtime-config-search-input]").fill("OPENROUTER_REQUEST_OPTIONS")
    row = page.locator("#runtime-setting-openrouter_request_options")
    table = row.locator("xpath=ancestor::table")
    initial_width = table.evaluate("(table) => table.scrollWidth")
    row.locator(".runtime-json-preview summary").click()
    assert "a" * 4096 in row.locator(".runtime-json-preview pre").inner_text()
    assert table.evaluate("(table) => table.scrollWidth") == initial_width
    row.locator("[data-runtime-config-edit]").click()
    editor = row.locator("[data-runtime-json-input]")
    assert json.loads(editor.input_value()) == {"future_option": "a" * 4096}
    if width == 390:
        assert editor.bounding_box()["width"] >= row.bounding_box()["width"] - 26
    assert table.evaluate("(table) => table.scrollWidth") <= initial_width
    assert page.evaluate("document.documentElement.scrollWidth") == width
    editor.fill("{")
    row.locator("[data-runtime-json-format]").click()
    assert not editor.evaluate("editor => editor.validity.valid")
    editor.fill('{"future_option":"new"}')
    row.locator("[data-runtime-json-format]").click()
    assert editor.input_value() == json.dumps({"future_option": "new"}, indent=2)
    row.locator("[data-runtime-config-cancel]").click()
    row.locator("[data-runtime-config-edit]").click()
    assert json.loads(editor.input_value()) == {"future_option": "a" * 4096}


@pytest.mark.parametrize("width", RUNTIME_VIEWPORTS)
def test_browser_admin_audit_compact_and_copyable(runtime_browser, width):
    from playwright.sync_api import expect

    page, _ = runtime_browser
    page.set_viewport_size({"width": width, "height": 900})
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    for path, label, ids in (
        ("/admin/runtime", "runtime admin audit", (227, 226)),
        ("/admin/prompts", "prompt state admin audit", (223, 224)),
        ("/state", "state admin audit", (225, 123456789)),
    ):
        page.goto(path)
        if path == "/state":
            page.locator(".state-audit > summary").click()
            scopes = page.locator(".state-inventory .scope-id")
            assert scopes.count() == 4
            assert scopes.evaluate_all("""ids => ids.every(id => {
                const range = document.createRange();
                range.selectNodeContents(id);
                return range.getClientRects().length === 1;
            })""")
        table = page.get_by_role("table", name=label)
        expect(table.get_by_role("columnheader")).to_have_count(6)
        assert table.evaluate("(table) => getComputedStyle(table).display") == (
            "table" if width == 1440 else "block"
        )
        for action_id in ids:
            detail = table.locator(f"#admin-audit-{action_id}")
            row = detail.locator("xpath=ancestor::tr")
            expect(detail.locator("pre")).to_be_hidden()
            assert row.bounding_box()["height"] <= (110 if width == 1440 else 175)
            for selector in (".admin-audit-id", ".admin-audit-action", ".admin-audit-status"):
                assert row.locator(selector).evaluate("""cell => {
                    const range = document.createRange();
                    range.selectNodeContents(cell.firstElementChild);
                    return new Set([...range.getClientRects()].map(rect => rect.y)).size;
                }""") == 1, (width, action_id, selector)
        result = table.locator(f"#admin-audit-{ids[0]}")
        error = table.locator(f"#admin-audit-{ids[1]}")
        result.locator("summary").press("Enter")
        expect(result.locator("pre")).to_be_visible()
        error.locator("summary").click()
        assert error.locator("pre").text_content() == f"ValidationError\n{AUDIT_ERROR}"
        if width < 1440:
            assert abs(result.bounding_box()["width"] - result.locator("xpath=ancestor::tr")
                       .bounding_box()["width"]) < 2
        copy = result.get_by_role("button", name=f"Copy result JSON for #{ids[0]}")
        copy.click()
        expected = AUDIT_ROUTE_RESULT if path == "/admin/runtime" else result.locator("pre").text_content()
        assert page.evaluate("navigator.clipboard.readText()") == expected
        error.get_by_role("button", name=f"Copy error for #{ids[1]}").click()
        assert page.evaluate("navigator.clipboard.readText()") == f"ValidationError\n{AUDIT_ERROR}"
        table.get_by_role("button", name=f"Copy ID {ids[1]}", exact=True).press("Enter")
        assert page.evaluate("navigator.clipboard.readText()") == str(ids[1])
        assert page.evaluate("document.documentElement.scrollWidth") == width


@pytest.mark.parametrize("width", RUNTIME_VIEWPORTS)
def test_browser_long_audit_identifiers(runtime_browser, width):
    from playwright.sync_api import expect

    page, _ = runtime_browser
    page.set_viewport_size({"width": width, "height": 900})
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    page.goto("/admin/runtime")
    table = page.get_by_role("table", name="runtime admin audit")
    region = page.get_by_role("region", name="runtime admin audit")
    assert region.evaluate("el => el.scrollWidth === el.clientWidth")
    for action_id, label in ((228, "Action details"), (229, "Result JSON")):
        details = table.locator(f"#admin-audit-{action_id}")
        row = details.locator("xpath=ancestor::tr")
        closed_height = row.bounding_box()["height"]
        assert closed_height <= (110 if width == 1440 else 175)
        values = details.locator(".admin-audit-identifiers dd")
        expect(values.first).to_be_hidden()
        summary = details.locator("summary")
        expect(summary).to_have_text(label)
        summary.press("Enter")
        expect(values).to_have_text([AUDIT_LONG_ACTION, AUDIT_LONG_TARGET])
        expect(values.nth(1)).to_be_visible()
        expect(details.locator("pre")).to_have_count(int(action_id == 229))
        for name, value, key in (
            ("action", AUDIT_LONG_ACTION, "Enter"),
            ("target", AUDIT_LONG_TARGET, "Space"),
        ):
            row.get_by_role("button", name=f"Copy {name} {value}", exact=True).press(key)
            assert page.evaluate("navigator.clipboard.readText()") == value
        summary.press("Enter")
        assert row.bounding_box()["height"] == closed_height
    assert page.evaluate("document.documentElement.scrollWidth") == width


@pytest.mark.parametrize("runtime_browser", [True, False], ids=["admin", "read-only"], indirect=True)
def test_browser_runtime_mobile_settings_disclosures(runtime_browser):
    from playwright.sync_api import expect

    page, _ = runtime_browser
    page.set_viewport_size({"width": 320, "height": 900})
    write_enabled = page.locator(".mode-badge").inner_text() == "admin-write"
    startup = page.locator("#runtime-setting-dm_always_reply")
    override = page.locator("#runtime-setting-cooldown")
    invalid = page.locator("#runtime-setting-empty_response_reply")
    expect(startup.locator(".runtime-config-setting-meta")).to_be_hidden()
    expect(invalid.locator(".runtime-config-value-note")).to_contain_text("invalid DB override")
    expect(override.locator(".runtime-config-value-note")).to_contain_text("startup")
    expect(startup.locator(".runtime-config-reset button")).to_have_count(0)
    assert startup.bounding_box()["height"] < 120
    assert startup.locator(".runtime-config-help-toggle").bounding_box()["height"] >= 44
    startup.locator(".runtime-config-help-toggle").press("Enter")
    help_row = page.locator("#runtime-config-help-dm_always_reply")
    expect(help_row).to_contain_text("dm_always_reply")
    expect(help_row).to_contain_text("Startup captured")
    override.locator(".runtime-config-help-toggle").click()
    expect(page.locator("#runtime-config-help-cooldown")).to_contain_text("Override updated")
    search = page.locator("[data-runtime-config-search-input]")
    search.fill("llm_provider")
    provider = page.locator("#runtime-setting-provider")
    expect(provider).to_be_visible()
    expect(provider.locator("form#runtime-provider-route-form")).to_be_hidden()
    search.fill("")
    expect(help_row).to_be_visible()
    expect(provider).to_be_hidden()
    assert page.evaluate("document.documentElement.scrollWidth") == 320

    if not write_enabled:
        expect(startup.locator("[data-runtime-config-edit]")).to_be_hidden()
        expect(override.locator(".runtime-config-reset button")).to_have_count(0)
        expect(provider.locator(".runtime-provider-editor")).to_have_count(0)
        return

    expect(override.locator(".runtime-config-reset button")).to_be_visible()
    override.locator("[data-runtime-config-edit]").click()
    editor = override.locator("[data-runtime-config-input]")
    expect(editor).to_be_focused()
    expect(override.locator(".runtime-config-value-note")).to_be_visible()
    assert editor.bounding_box()["width"] >= override.bounding_box()["width"] - 26
    expect(page.locator("[data-runtime-config-input]:visible")).to_have_count(1)
    editor.fill("12")
    editor.press("Escape")
    expect(override.locator("[data-runtime-config-edit]")).to_be_focused()
    override.locator("[data-runtime-config-edit]").click()
    expect(editor).to_have_value("7.0")
    override.locator("[data-runtime-config-cancel]").click()
    collection = page.locator("#runtime-setting-call_prefixes")
    collection.locator("[data-runtime-collection-manage]").click()
    collection_editor = page.locator("#runtime-collection-call_prefixes form")
    assert collection_editor.bounding_box()["width"] >= collection.bounding_box()["width"] - 26
    collection_editor.locator("[data-runtime-collection-add-input]").fill("synthetic")
    collection_editor.locator("[data-runtime-collection-add]").click()
    expect(collection_editor.locator("[data-runtime-collection-list]")).to_contain_text("synthetic")
    collection_editor.locator("[data-runtime-collection-cancel]").click()
    collection.locator("[data-runtime-collection-manage]").click()
    expect(collection_editor.locator("[data-runtime-collection-list]")).not_to_contain_text("synthetic")
    assert page.evaluate("document.documentElement.scrollWidth") == 320


def test_browser_provider_disclosure_preserves_atomic_queue_and_audit_refresh(runtime_browser):
    from playwright.sync_api import expect

    page, database = runtime_browser
    page.set_viewport_size({"width": 390, "height": 900})
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    commands = []

    def submit(route):
        response = route.fetch()
        command_id = response.json()["command_id"]
        with closing(Store.open_existing(str(database))) as store:
            runtime = RuntimeSettings(Settings(discord_token="test", gemini_api_key="test"), store)
            command = claim_next_admin_command(store.db)
            assert command.id == command_id
            commands.append(command)
            try:
                if command.action == "runtime.provider":
                    values = runtime.set_provider_route(command.payload)
                    result = {**values, "source": "db"}
                else:
                    result = {"provider": runtime.reset(command.payload["key"])}
            except ValueError as error:
                finish_admin_command(store.db, command_id, error_type="ValueError",
                                     error_message=str(error))
            else:
                finish_admin_command(store.db, command_id, result=result)
        route.fulfill(response=response)

    page.route("**/admin/runtime/provider", submit)
    page.route("**/admin/runtime/reset", submit)
    page.evaluate("window.runtimeTestSentinel = 123")
    result = page.locator("#admin-audit-227")
    result.locator("summary").click()
    identifiers_only = page.locator("#admin-audit-228")
    identifiers_only.locator("summary").click()
    page.locator("[data-runtime-config-search-input]").fill("llm_provider")
    provider = page.locator("#runtime-setting-provider")
    disclosure = provider.locator(".runtime-provider-editor")
    form = disclosure.locator("form")
    expect(form).to_be_hidden()
    disclosure.locator("summary").press("Enter")
    model = form.locator('[name="model"]')
    assert model.bounding_box()["width"] >= provider.bounding_box()["width"] - 26
    model.fill("cancelled-draft")
    form.get_by_role("button", name="Cancel").click()
    expect(disclosure.locator("summary")).to_be_focused()
    expect(form).to_be_hidden()
    assert not commands
    disclosure.locator("summary").click()
    expect(model).to_have_value("")
    switch = form.get_by_role("button", name="Switch route")
    switch.click()
    assert not commands
    choice = form.locator('[name="provider"]')
    choice.select_option("openrouter")
    models = json.loads(AUDIT_ROUTE_RESULT)
    for key in ("model", "fast_model", "smart_model"):
        form.locator(f'[name="{key}"]').fill(models[key])
    maintenance = page.locator(".runtime-reset-all")
    maintenance.locator("summary").click()
    confirmations = []

    def cancel_clear(dialog):
        confirmations.append(dialog.message)
        dialog.dismiss()

    page.once("dialog", cancel_clear)
    maintenance.get_by_role("button", name="Clear All Overrides", exact=False).click()
    assert "Open setting drafts will be discarded" in confirmations[0]
    assert not commands
    status = provider.locator("[data-runtime-command-status]")
    switch.click()
    expect(status).to_contain_text("API key is not configured at startup")
    expect(model).to_have_value(models["model"])
    assert set(commands[0].payload) == set(PROVIDER_ROUTE_KEYS)
    with closing(Store.open_existing(str(database))) as store:
        assert not (set(store.settings.runtime_values()) & set(PROVIDER_ROUTE_KEYS))
    choice.select_option("gemini")
    switch.click()
    expect(status).to_contain_text("Applied")
    expect(form).to_be_hidden()
    expect(provider.locator(".runtime-config-current")).to_contain_text("startup openai")
    assert commands[0].request_id != commands[1].request_id
    assert commands[1].payload["model"] == models["model"]
    with closing(Store.open_existing(str(database))) as store:
        assert set(store.settings.runtime_values()) & set(PROVIDER_ROUTE_KEYS) == set(PROVIDER_ROUTE_KEYS)
        assert store.db.execute(
            "SELECT payload_json FROM admin_commands WHERE id=?", (commands[1].id,)
        ).fetchone()[0] == "{}"

    expect(identifiers_only.locator(".admin-audit-identifiers dd").last).to_be_visible()
    identifiers_only.locator("xpath=ancestor::tr").get_by_role(
        "button", name=f"Copy target {AUDIT_LONG_TARGET}", exact=True
    ).press("Enter")
    assert page.evaluate("navigator.clipboard.readText()") == AUDIT_LONG_TARGET
    expect(result.locator("pre")).to_be_visible()
    result.get_by_role("button", name="Copy result JSON for #227").click()
    assert page.evaluate("navigator.clipboard.readText()") == AUDIT_ROUTE_RESULT
    provider.locator(".runtime-config-reset button").click()
    expect(status).to_contain_text("Applied")
    expect(provider.locator(".runtime-config-current > div > code")).to_have_text("openai")
    expect(provider.locator(".runtime-config-reset button")).to_have_count(0)
    assert page.evaluate("window.runtimeTestSentinel") == 123


@pytest.mark.parametrize(
    ("runtime_browser", "mode"), [(True, "admin-write"), (False, "read-only")],
    ids=["admin", "read-only"], indirect=["runtime_browser"],
)
def test_browser_sticky_navigation(runtime_browser, mode):
    from playwright.sync_api import expect

    page, _ = runtime_browser
    for width in RUNTIME_VIEWPORTS:
        page.set_viewport_size({"width": width, "height": 900})
        page.goto("/admin/runtime")
        header = page.locator(".sidebar")
        expect(header.locator(".mode-badge")).to_have_text(mode)
        menu = header.locator(".mobile-nav")
        if width == 1440:
            expect(menu).to_be_hidden()
            expect(header.locator(".sidebar-footer .timezone-badge")).to_have_text("Asia/Seoul")
            expect(header.locator('.sidebar-nav [aria-current="page"]')).to_have_text("Runtime Config")
        else:
            toggle = menu.locator("summary")
            current = menu.locator(".mobile-nav-current")
            expect(current).to_have_text("Runtime Config")
            page.evaluate("document.fonts.ready")
            text_width, available_width = current.evaluate("el => [el.scrollWidth, el.clientWidth]")
            assert text_width <= available_width, (width, mode, text_width, available_width)
            timezone = menu.locator(".mobile-timezone")
            expect(timezone).to_be_hidden()
            page.evaluate("window.scrollTo(0, 600)")
            closed_header = header.bounding_box()
            assert closed_header["y"] == 0
            assert closed_header["height"] <= 64
            toggle.press("Enter")
            panel = menu.locator("nav")
            panel_box = panel.bounding_box()
            assert abs(panel_box["width"] - (width - 24)) <= 1
            assert panel_box["y"] >= closed_header["height"]
            assert header.bounding_box() == closed_header
            expect(timezone).to_have_text("Display timezone · Asia/Seoul")
            expect(panel.locator('[aria-current="page"]')).to_have_text("Runtime Config")
            page.keyboard.press("Tab")
            expect(panel.locator("a").first).to_be_focused()
            page.keyboard.press("Escape")
            expect(toggle).to_be_focused()
            assert menu.get_attribute("open") is None
            toggle.press("Enter")
            panel.locator("a").last.focus()
            page.keyboard.press("Tab")
            assert menu.get_attribute("open") is None
            expect(page.locator("main :focus")).to_be_focused()
        assert page.evaluate("document.documentElement.scrollWidth") == width

        page.goto("/analytics")
        section_nav = page.locator(".section-nav")
        section_nav.get_by_role("link", name="Performance", exact=True).click()
        page.wait_for_function("""() => {
            const nav = document.querySelector(".section-nav");
            const navBox = nav.getBoundingClientRect();
            const anchor = document.querySelector("#runtime-performance").getBoundingClientRect();
            return location.hash === "#runtime-performance"
                && Math.abs(navBox.top - parseFloat(getComputedStyle(nav).top)) < 1
                && anchor.top >= navBox.bottom && anchor.top < navBox.bottom + 24;
        }""")
        if width != 1440:
            assert section_nav.bounding_box()["y"] >= header.bounding_box()["height"]
        assert page.evaluate("document.documentElement.scrollWidth") == width


@pytest.mark.parametrize("width", [390, 1280])
def test_browser_prompt_state_preserves_drafts_and_filters(runtime_browser, width):
    from urllib.parse import parse_qs

    from playwright.sync_api import expect

    from hina_bot.core.admin_db import AdminDatabase
    from hina_bot.core.instructions import InstructionRegistry

    page, database = runtime_browser
    admin = AdminDatabase.create(str(database))
    try:
        registry = InstructionRegistry(admin)
        registry.add("prompt.first", "fixture first")
        registry.add("prompt.other", "fixture other")
    finally:
        admin.close()

    def submit(route):
        response = route.fetch()
        command_id = response.json()["command_id"]
        form = parse_qs(route.request.post_data or "")
        with closing(sqlite3.connect(database)) as db:
            if form["text"][0] == "reject":
                db.execute("UPDATE admin_commands SET status='failed',error_message='fixture rejection' WHERE id=?",
                           (command_id,))
            else:
                db.execute("UPDATE instructions SET text=? WHERE id=?", (form["text"][0], form["id"][0]))
                db.execute("UPDATE admin_commands SET status='succeeded' WHERE id=?", (command_id,))
            db.commit()
        route.fulfill(response=response)

    page.route("**/admin/prompts/instruction", submit)
    page.set_viewport_size({"width": width, "height": 900})
    page.goto("/admin/prompts")
    page.evaluate("window.promptTestSentinel = 123")
    search = page.locator("[data-prompt-search]")
    search.fill("prompt")
    first = page.locator('[data-prompt-row="instruction:prompt.first"]')
    other = page.locator('[data-prompt-row="instruction:prompt.other"]')
    expect(first.locator("textarea")).to_be_hidden()
    assert page.evaluate("document.documentElement.scrollWidth") == width
    for row in (first, other):
        row.locator(".prompt-row-head").click()
        row.locator(".prompt-edit > summary").click()
    other.locator("textarea").fill("unsaved draft")
    first.locator("textarea").fill("reject")
    first.locator('button[value="edit"]').click()
    expect(first.locator("[data-prompt-status]")).to_contain_text("fixture rejection")
    expect(first.locator("textarea")).to_have_value("reject")
    first.locator("textarea").fill("updated")
    first.locator('button[value="edit"]').click()
    expect(first.locator("[data-prompt-status]")).to_contain_text("Applied")
    expect(first.locator("[data-prompt-content]")).to_have_text("updated")
    expect(other.locator("textarea")).to_have_value("unsaved draft")
    assert search.input_value() == "prompt"
    assert page.evaluate("window.promptTestSentinel") == 123
    page.locator("[data-prompt-kind]").select_option("world_fact")
    expect(first).to_be_hidden()
    page.locator("[data-prompt-kind]").select_option("")
    expect(other.locator("textarea")).to_have_value("unsaved draft")
    assert page.evaluate("document.documentElement.scrollWidth") == width


@pytest.mark.asyncio
async def test_channel_budget_overrides_apply_to_live_recent_and_reset():
    with closing(Store.create(":memory:")) as store:
        settings = RuntimeSettings(Settings(discord_token="test"), store)
        recent = TargetAwareRecentMessages(**recent_context_kwargs(settings))
        client = NS(settings=settings, recent=recent)
        for key, spec in CHANNEL_CONTEXT_SETTINGS.items():
            if spec.recent_attr is None:
                continue
            await execute_admin_command(client, AdminCommand(
                1, "a" * 32, "local-dashboard", "runtime.set", key,
                {"key": key, "value": str(spec.minimum)},
            ))
            assert getattr(recent, spec.recent_attr) == spec.minimum
        await execute_admin_command(client, AdminCommand(
            2, "b" * 32, "local-dashboard", "runtime.reset_all", "all", {},
        ))
        for spec in CHANNEL_CONTEXT_SETTINGS.values():
            if spec.recent_attr is not None:
                assert getattr(recent, spec.recent_attr) == spec.default
