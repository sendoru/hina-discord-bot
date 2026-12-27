"""Migration regression: preserve effective restrictions, remove obsolete rows."""

import json
from pathlib import Path

import pytest

from hina_bot.core.config import Settings, migrate_legacy_env_values
from hina_bot.core.retired_config import RETIRED_RUNTIME_KEYS, migrate_simplified_rows
from hina_bot.core.runtime_config import RUNTIME_SETTING_SPECS, RuntimeSettings
from hina_bot.core.store import Store
from hina_bot.tooling.env_export import export_env
from hina_bot.tooling.env_normalize import normalize_env
from hina_bot.tooling.env_template import parse_values

ROOT = Path(__file__).resolve().parents[2]


def encoded(values):
    return {key: json.dumps(value) for key, value in values.items()}


def decoded(values):
    return {key: json.loads(value) for key, value in values.items()}


def test_legacy_env_migrates_without_reenabling_disabled_features(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text(
        "DISCORD_TOKEN=token\nOPENAI_API_KEY=key\n"
        "PUBLIC_SERVER_MEMORY_IN_DM=false\nGEMINI_SERVICE_TIER=flex\n"
        "GEMINI_SEARCH_API_MODE=auto\nCODE_EXECUTION_BACKEND=native\n"
        "CHAT_WEB_SEARCH=false\nWEB_SEARCH_BACKEND=local\n"
        "AUDIO_INPUT_ENABLED=off\nAUDIO_MAX_ATTACHMENTS=3\n"
        "GEMINI_STORE_INTERACTIONS=true\nGEMINI_STORE_MEMORY_INTERACTIONS=false\n"
        "GEMINI_PDF_TRANSPORT=auto\nGEMINI_PDF_SCOPE=memory\n"
    )
    monkeypatch.chdir(tmp_path)
    for key, value in parse_values(env.read_text()).items():
        monkeypatch.setenv(key, value)
    config = Settings.load()
    assert config.web_search_backend == "off"
    assert config.audio_max_attachments == 0
    assert config.gemini_store_scopes == "answer,classifier,output_repair,knowledge"
    assert config.gemini_pdf_scope == "off"
    normalized, removed = normalize_env(env, ROOT / ".env.example")
    assert len(removed) == 9
    values = parse_values(normalized)
    assert values["WEB_SEARCH_BACKEND"] == "off"
    assert values["AUDIO_MAX_ATTACHMENTS"] == "0"
    assert values["GEMINI_STORE_SCOPES"] == config.gemini_store_scopes
    assert values["GEMINI_PDF_SCOPE"] == "off"
    assert migrate_legacy_env_values(values) == values


@pytest.mark.parametrize(("old_transport", "scope", "expected"), [
    ("text", "memory", "off"), ("auto", "all", "off"), ("pdf", "memory,answer", "answer,memory"),
])
def test_pdf_environment_migration(old_transport, scope, expected):
    assert migrate_legacy_env_values({
        "GEMINI_PDF_TRANSPORT": old_transport, "GEMINI_PDF_SCOPE": scope,
    }) == {"GEMINI_PDF_SCOPE": expected}


def test_database_migration_preserves_effective_values_and_other_rows(tmp_path):
    db = tmp_path / "db.sqlite3"
    store = Store.create(str(db))
    startup = encoded({
        "gemini_store_interactions": False, "gemini_store_memory_interactions": False,
        "gemini_store_classifier_interactions": True,
        "gemini_pdf_transport": "text", "gemini_pdf_scope": "memory",
        "chat_web_search": True, "web_search_backend": "local",
        "public_memory_in_dm": False, "model": "unchanged",
    })
    overrides = encoded({
        "gemini_store_interactions": True, "gemini_store_answer_interactions": False,
        "gemini_pdf_transport": "pdf", "chat_web_search": False,
        "gemini_service_tier": "flex", "gemini_search_api_mode": "auto",
        "code_execution_backend": "native", "public_memory_in_dm": False,
        "channel_context_chars": 1234,
    })
    try:
        store.settings.replace_startup_snapshot(list(startup.items()))
        store.settings.set_runtime_values(overrides)
        runtime = RuntimeSettings(Settings(discord_token="token"), store)
        assert runtime.gemini_store_scopes == "classifier,output_repair,knowledge"
        assert runtime.gemini_pdf_scope == "memory"
        assert runtime.web_search_backend == "off"
        assert runtime.channel_context_chars == 1234
        for key in RETIRED_RUNTIME_KEYS:
            assert key not in RUNTIME_SETTING_SPECS
            assert key not in store.settings.runtime_values()
            with pytest.raises(ValueError):
                runtime.set_text(key, "off")
        rows = dict(store.db.execute("SELECT key,value FROM runtime_config_startup"))
        assert decoded(rows) == {
            "gemini_store_scopes": "classifier", "gemini_pdf_scope": "off",
            "web_search_backend": "local", "model": "unchanged",
        }
        prior = store.settings.runtime_values()
        RuntimeSettings(Settings(discord_token="token"), store)
        assert store.settings.runtime_values() == prior
    finally:
        store.close()


def test_new_store_override_wins_and_fixed_garbage_rows_are_discarded():
    startup = encoded({"gemini_store_interactions": True})
    overrides = encoded({"gemini_store_scopes": "off", "gemini_store_interactions": True})
    overrides["gemini_service_tier"] = "not-json"
    migrate_simplified_rows(startup, overrides)
    assert decoded(startup) == {"gemini_store_scopes": "all"}
    assert decoded(overrides) == {"gemini_store_scopes": "off"}


def test_legacy_scope_only_overrides_do_not_enable_disabled_features():
    startup = encoded({"gemini_pdf_transport": "text", "gemini_pdf_scope": "all",
                       "chat_web_search": False, "web_search_backend": "local"})
    overrides = encoded({"gemini_pdf_scope": "memory", "web_search_backend": "native"})
    migrate_simplified_rows(startup, overrides)
    assert decoded(overrides) == {"gemini_pdf_scope": "off", "web_search_backend": "off"}


def test_export_uses_recorded_startup_and_db_before_migration(tmp_path):
    db = tmp_path / "db.sqlite3"
    env = tmp_path / ".env"
    env.write_text("GEMINI_STORE_INTERACTIONS=true\nGEMINI_PDF_TRANSPORT=pdf\n")
    store = Store.create(str(db))
    try:
        startup = encoded({"gemini_store_interactions": False, "gemini_pdf_transport": "text",
                           "gemini_pdf_scope": "memory"})
        overrides = encoded({"gemini_store_answer_interactions": True, "gemini_pdf_scope": "answer"})
        store.settings.replace_startup_snapshot(list(startup.items()))
        store.settings.set_runtime_values(overrides)
        rendered, _, _, _ = export_env(env, ROOT / ".env.example", db)
        values = parse_values(rendered)
        assert values["GEMINI_STORE_SCOPES"] == "answer"
        assert values["GEMINI_PDF_SCOPE"] == "off"
        # Export is read-only.
        assert store.settings.runtime_values() == overrides
    finally:
        store.close()


def test_migration_invalid_legacy_store_value_rolls_back():
    store = Store.create(":memory:")
    try:
        old = {"gemini_store_interactions": '"invalid"', "public_memory_in_dm": "false"}
        store.settings.set_runtime_values(old)
        with pytest.raises(ValueError):
            RuntimeSettings(Settings(discord_token="token"), store)
        assert store.settings.runtime_values() == old
    finally:
        store.close()


def test_legacy_env_gate_without_snapshot_is_migrated_once(monkeypatch):
    monkeypatch.setenv("GEMINI_PDF_TRANSPORT", "text")
    monkeypatch.setenv("CHAT_WEB_SEARCH", "false")
    store = Store.create(":memory:")
    try:
        store.settings.set_runtime_values(encoded({
            "gemini_pdf_scope": "answer", "web_search_backend": "local",
        }))
        base = Settings(discord_token="token", web_search_backend="off")
        RuntimeSettings(base, store)
        assert decoded(store.settings.runtime_values()) == {
            "gemini_pdf_scope": "off", "web_search_backend": "off",
        }
        # Once a new startup snapshot exists, stale .env declarations must not
        # reinterpret canonical DB overrides.
        store.settings.replace_startup_snapshot(list(encoded({
            "gemini_pdf_scope": "off", "web_search_backend": "off",
        }).items()))
        store.settings.set_runtime_values(encoded({
            "gemini_pdf_scope": "answer", "web_search_backend": "native",
        }))
        RuntimeSettings(base, store)
        assert decoded(store.settings.runtime_values()) == {
            "gemini_pdf_scope": "answer", "web_search_backend": "native",
        }
    finally:
        store.close()
