"""Regression tests for dotenv normalization and effective runtime export."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hina_bot.core.config import Settings
from hina_bot.core.runtime_config import RuntimeSettings
from hina_bot.core.store import Store
from hina_bot.tooling.env_export import export_env
from hina_bot.tooling.env_export import main as export_main
from hina_bot.tooling.env_normalize import main as normalize_main
from hina_bot.tooling.env_normalize import normalize_env
from hina_bot.tooling.env_template import parse_template, parse_values, render_template

ROOT = Path(__file__).resolve().parents[2]


def test_normalize_preserves_template_comments_order_and_explicit_empty(tmp_path):
    template = tmp_path / ".env.example"
    source = tmp_path / ".env"
    template.write_text(
        "# Heading\nA=default\n# OPTIONAL=false\nB=default # note\n\n",
        encoding="utf-8",
    )
    source.write_text(
        "B=special\nOPTIONAL=false\nA=\nEXTRA=unused\n", encoding="utf-8"
    )
    rendered, dropped = normalize_env(source, template)
    assert rendered == "# Heading\nA=\nOPTIONAL=false\nB=special # note\n\n"
    assert dropped == {"EXTRA"}


def test_renderer_keeps_optional_comment_and_template_defaults():
    template = "A=default\n# OPTIONAL=false\nB=two\n"
    rendered, _ = render_template(template, {"A": "set"})
    assert rendered == "A=set\n# OPTIONAL=false\nB=two\n"
    rendered, _ = render_template(template, {"A": "set", "OPTIONAL": ""})
    assert rendered == "A=set\nOPTIONAL=\nB=two\n"
    rendered, _ = render_template(template, {"A": "other"}, disabled=frozenset({"A"}))
    assert rendered == "# A=default\n# OPTIONAL=false\nB=two\n"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "  leading and trailing  ",
        "text # literal hash",
        "mixed ' \" quotes",
        "C:\\temp\\file",
        "two\nlines",
        "some $VARIABLE literal",
        "한글과 공백",
    ],
)
def test_value_roundtrip_without_interpolation(value):
    rendered, _ = render_template("KEY=default\n", {"KEY": value})
    assert parse_values(rendered) == {"KEY": value}


def test_template_preserves_inline_comment_outside_quoted_hash():
    template = 'A="hello #inside" # trailing note\n'
    rendered, _ = render_template(template, {"A": "changed"})
    assert rendered == "A=changed # trailing note\n"
    assert parse_values(rendered)["A"] == "changed"


def test_template_and_dotenv_duplicate_or_invalid_rejected():
    with pytest.raises(ValueError, match="Duplicate template"):
        parse_template("KEY=1\n# KEY=2\n")
    with pytest.raises(ValueError, match="Duplicate dotenv"):
        parse_values("KEY=1\nKEY=2\n")
    with pytest.raises(ValueError, match="Missing '='"):
        parse_values("KEY\n")
    with pytest.raises(ValueError, match="Unsupported"):
        parse_template("export KEY=1\n")


def test_normalize_check_write_backup_and_idempotence(tmp_path, capsys):
    source = tmp_path / ".env"
    template = tmp_path / ".env.example"
    template.write_text("A=default\nB=two\n", encoding="utf-8")
    source.write_text("B=custom\nA=secret\n", encoding="utf-8")
    argv = ["--env", str(source), "--template", str(template)]
    assert normalize_main([*argv, "--check"]) == 1
    assert source.read_text() == "B=custom\nA=secret\n"
    assert normalize_main([*argv, "--write"]) == 0
    assert source.read_text() == "A=secret\nB=custom\n"
    backups = list(tmp_path.glob(".env.bak.*"))
    assert len(backups) == 1
    assert backups[0].read_text() == "B=custom\nA=secret\n"
    assert source.stat().st_mode & 0o777 == 0o600
    assert backups[0].stat().st_mode & 0o777 == 0o600
    assert normalize_main([*argv, "--check"]) == 0
    assert normalize_main([*argv, "--write"]) == 0
    assert len(list(tmp_path.glob(".env.bak.*"))) == 1
    assert "secret" not in capsys.readouterr().out


def test_normalize_missing_input_does_not_create_env(tmp_path):
    source = tmp_path / ".env"
    template = tmp_path / ".env.example"
    template.write_text("A=default\n", encoding="utf-8")
    assert normalize_main(["--env", str(source), "--template", str(template), "--write"]) == 2
    assert not source.exists()


def test_export_db_precedence_and_startup_only_env(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "DISCORD_TOKEN=secret-token\n"
        "OPENAI_API_KEY=secret-api-key\n"
        "LLM_MODEL=env-model\n"
        "OUTPUT_REPAIR_MODE=off\n"
        "OUTPUT_REPAIR_TIMEOUT_SECONDS=5\n"
        "GEMINI_STORE_ANSWER_INTERACTIONS=false\n"
        "DATABASE_PATH=other-db.sqlite3\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "actual.sqlite3"
    store = Store.create(str(db_path))
    try:
        settings = RuntimeSettings(
            Settings(
                discord_token="token",
                openai_api_key="key",
                model="startup-model",
                output_repair_timeout_seconds=2.5,
                gemini_store_answer_interactions=None,
            ),
            store,
        )
        settings.capture_startup_snapshot()
        settings.set_text("LLM_MODEL", "db-model")
        settings.set_text("OUTPUT_REPAIR_MODE", "conservative")
        settings.set_text("OPENROUTER_REQUEST_OPTIONS", '{"provider":{"only":["fixture"],"zdr":true}}')
    finally:
        store.close()

    rendered, dropped, count, override_count = export_env(env, ROOT / ".env.example", db_path)
    exported = parse_values(rendered)
    assert exported["DISCORD_TOKEN"] == "secret-token"
    assert exported["OPENAI_API_KEY"] == "secret-api-key"
    assert exported["DATABASE_PATH"] == "other-db.sqlite3"
    assert exported["LLM_MODEL"] == "db-model"
    assert exported["OUTPUT_REPAIR_MODE"] == "conservative"
    assert exported["OUTPUT_REPAIR_TIMEOUT_SECONDS"] == "2.5"
    assert "GEMINI_STORE_ANSWER_INTERACTIONS" not in exported
    assert "# GEMINI_STORE_ANSWER_INTERACTIONS=false" in rendered
    assert not dropped
    assert count > 0
    assert override_count == 3
    assert json.loads(exported["OPENROUTER_REQUEST_OPTIONS"]) == {
        "provider": {"only": ["fixture"], "zdr": True},
    }

    output = tmp_path / ".env.exported"
    argv = [
        "--env", str(env), "--template", str(ROOT / ".env.example"),
        "--db", str(db_path), "--output", str(output),
    ]
    assert export_main(argv) == 0
    assert output.stat().st_mode & 0o777 == 0o600
    assert export_main(argv) == 2  # No overwriting without --force.
    assert export_main([*argv, "--force"]) == 0
    assert export_main([*argv, "--output", str(env), "--force"]) == 2


def test_export_db_optional_bool_true_false_and_inherit(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "GEMINI_STORE_MEMORY_INTERACTIONS=true\nDATABASE_PATH=d.sqlite3\n",
        encoding="utf-8",
    )
    # Use the repository template because runtime parity is required for full export.
    template = ROOT / ".env.example"
    store = Store.create(str(tmp_path / "d.sqlite3"))
    try:
        settings = RuntimeSettings(Settings(discord_token="token"), store)
        settings.capture_startup_snapshot()
        settings.set_text("GEMINI_STORE_MEMORY_INTERACTIONS", "off")
        rendered, _, _, _ = export_env(env, template, tmp_path / "d.sqlite3")
        assert parse_values(rendered)["GEMINI_STORE_MEMORY_INTERACTIONS"] == "false"
        settings.set_text("GEMINI_STORE_MEMORY_INTERACTIONS", "inherit")
        rendered, _, _, _ = export_env(env, template, tmp_path / "d.sqlite3")
        assert "GEMINI_STORE_MEMORY_INTERACTIONS" not in parse_values(rendered)
    finally:
        store.close()


def test_export_invalid_db_value_fails_without_writing(tmp_path):
    env = tmp_path / ".env"
    env.write_text("DISCORD_TOKEN=secret\nDATABASE_PATH=db.sqlite3\n", encoding="utf-8")
    db = tmp_path / "db.sqlite3"
    store = Store.create(str(db))
    try:
        store.settings.set_runtime_value("model", "{invalid")
    finally:
        store.close()
    out = tmp_path / "export"
    rc = export_main(
        ["--env", str(env), "--template", str(ROOT / ".env.example"),
         "--db", str(db), "--output", str(out)]
    )
    assert rc == 2
    assert not out.exists()


def test_export_protects_input_paths_and_missing_db(tmp_path):
    env = tmp_path / ".env"
    env.write_text("DATABASE_PATH=missing.sqlite3\n", encoding="utf-8")
    template = ROOT / ".env.example"
    assert export_main([
        "--env", str(env), "--template", str(template),
        "--output", str(env), "--force",
    ]) == 2
    assert env.read_text() == "DATABASE_PATH=missing.sqlite3\n"
    assert export_main([
        "--env", str(env), "--template", str(template),
        "--output", str(tmp_path / "not-created"),
    ]) == 2
    assert not (tmp_path / "not-created").exists()


@pytest.mark.parametrize("model", ["", "new-model"])
def test_retired_env_keys_migrate_without_losing_model(tmp_path, model):
    source = tmp_path / ".env"
    source.write_text(
        f"OPENAI_MODEL=old-model\nLLM_MODEL={model}\n"
        "MEMORY_SESSION_FOLLOWUP=dm\nPERSONAL_MEMORY_READ_MODE=tiered\nRAG_MODE=v1\n"
    )
    rendered, dropped = normalize_env(source, ROOT / ".env.example")
    result = parse_values(rendered)
    assert result["LLM_MODEL"] == (model or "old-model")
    assert result["PERSONAL_MEMORY_READ_MODE"] == result["RAG_MODE"] == "full"
    assert dropped == {"OPENAI_MODEL", "MEMORY_SESSION_FOLLOWUP"}


def test_export_ignores_retired_followup_and_converts_stored_modes(tmp_path):
    env = tmp_path / ".env"
    env.write_text("OPENAI_MODEL=old-model\nMEMORY_SESSION_FOLLOWUP=all\n")
    db_path = tmp_path / "db.sqlite3"
    store = Store.create(str(db_path))
    try:
        store.settings.set_runtime_value("memory_session_followup", '"dm"')
        store.settings.set_runtime_value("personal_memory_read_mode", '"legacy"')
        store.settings.replace_startup_snapshot([("rag_mode", '"decision_shadow"')])
    finally:
        store.close()
    rendered, _, _, _ = export_env(env, ROOT / ".env.example", db_path)
    result = parse_values(rendered)
    assert result["LLM_MODEL"] == "old-model"
    assert result["PERSONAL_MEMORY_READ_MODE"] == result["RAG_MODE"] == "full"
    assert "MEMORY_SESSION_FOLLOWUP" not in result


def test_options_file_normalize_and_effective_export(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "OPENROUTER_REQUEST_OPTIONS_FILE=config/preferences.json\n",
        encoding="utf-8",
    )
    template = ROOT / ".env.example"
    normalized, dropped = normalize_env(env, template)
    assert not dropped
    assert parse_values(normalized)["OPENROUTER_REQUEST_OPTIONS_FILE"] == "config/preferences.json"
    db_path = tmp_path / "db.sqlite3"
    store = Store.create(str(db_path))
    try:
        runtime = RuntimeSettings(
            Settings(
                discord_token="token",
                openrouter_request_options={"provider": {"sort": "latency"}},
                openrouter_request_options_file="config/preferences.json",
            ),
            store,
        )
        runtime.capture_startup_snapshot()
        for override, expected in ((None, "latency"), ('{"provider":{"sort":"price"}}', "price")):
            if override is not None:
                runtime.set_text("OPENROUTER_REQUEST_OPTIONS", override)
            rendered, _, _, _ = export_env(env, template, db_path)
            values = parse_values(rendered)
            assert values["OPENROUTER_REQUEST_OPTIONS_FILE"] == ""
            assert json.loads(values["OPENROUTER_REQUEST_OPTIONS"]) == {"provider": {"sort": expected}}
    finally:
        store.close()


def test_normalize_migrates_legacy_openrouter_inline_and_file(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    env = tmp_path / ".env"
    file = tmp_path / "preferences.json"
    inline = 'OPENROUTER_PROVIDER_PREFERENCES={"sort":"price"}\n'
    file_assignment = "OPENROUTER_PROVIDER_PREFERENCES_FILE=preferences.json\n"
    file.write_text('{"zdr":true}', encoding="utf-8")
    for contents, expected in (
        (inline, {"provider": {"sort": "price"}}),
        (inline + file_assignment, {"provider": {"zdr": True}}),
        (inline + file_assignment + 'OPENROUTER_REQUEST_OPTIONS={"temperature":0.8}\n',
         {"temperature": 0.8}),
    ):
        env.write_text(contents, encoding="utf-8")
        output, _ = normalize_env(env, ROOT / ".env.example")
        values = parse_values(output)
        assert json.loads(values["OPENROUTER_REQUEST_OPTIONS"]) == expected
        assert values["OPENROUTER_REQUEST_OPTIONS_FILE"] == ""
        assert not any(key.startswith("OPENROUTER_PROVIDER_PREFERENCES") for key in values)
        assert file.read_text(encoding="utf-8") == '{"zdr":true}'

    env.write_text("OPENROUTER_PROVIDER_PREFERENCES_FILE=absent.json\n", encoding="utf-8")
    with pytest.raises(ValueError, match="legacy OPENROUTER_PROVIDER_PREFERENCES_FILE"):
        normalize_env(env, ROOT / ".env.example")


def test_export_migrates_legacy_db_value_without_writing_db(tmp_path):
    env = tmp_path / ".env"
    env.write_text("OPENROUTER_PROVIDER_PREFERENCES_FILE=absent.json\n", encoding="utf-8")
    db_path = tmp_path / "db.sqlite3"
    store = Store.create(str(db_path))
    try:
        store.settings.replace_startup_snapshot([
            ("openrouter_provider_preferences", '{"sort":"price"}'),
            ("_openrouter_provider_preferences_from_file", "true"),
        ])
        store.settings.set_runtime_value("openrouter_provider_preferences", '{"zdr":true}')
        output, _, _, _ = export_env(env, ROOT / ".env.example", db_path)
        values = parse_values(output)
        assert json.loads(values["OPENROUTER_REQUEST_OPTIONS"]) == {"provider": {"zdr": True}}
        assert values["OPENROUTER_REQUEST_OPTIONS_FILE"] == ""
        assert store.settings.runtime_values() == {"openrouter_provider_preferences": '{"zdr":true}'}
    finally:
        store.close()


def test_normalize_migrates_uniform_openrouter_reasoning(tmp_path, caplog):
    env = tmp_path / ".env"
    template = ROOT / ".env.example"
    env.write_text("OPENROUTER_REASONING_EFFORT=low\nOPENROUTER_FAST_REASONING_EFFORT=inherit\n"
                   "OPENROUTER_SMART_REASONING_EFFORT=low\n", encoding="utf-8")
    output, _ = normalize_env(env, template)
    values = parse_values(output)
    assert json.loads(values["OPENROUTER_REQUEST_OPTIONS"]) == {"reasoning": {"effort": "low"}}
    assert "OPENROUTER_REASONING_EFFORT" not in values
    env.write_text("OPENROUTER_REASONING_EFFORT=low\nOPENROUTER_FAST_REASONING_EFFORT=high\n",
                   encoding="utf-8")
    output, _ = normalize_env(env, template)
    assert json.loads(parse_values(output)["OPENROUTER_REQUEST_OPTIONS"]) == {}
    assert "Cannot migrate differing" in caplog.text
    env.write_text('OPENROUTER_REQUEST_OPTIONS={"reasoning":null}\nOPENROUTER_REASONING_EFFORT=low\n',
                   encoding="utf-8")
    output, _ = normalize_env(env, template)
    assert json.loads(parse_values(output)["OPENROUTER_REQUEST_OPTIONS"]) == {"reasoning": None}

def test_personal_history_budget_template_matches_code_defaults_and_keeps_operator_values(tmp_path):
    template = ROOT / ".env.example"
    source = tmp_path / ".env"
    source.write_text("DISCORD_TOKEN=test\n", encoding="utf-8")
    normalized, _ = normalize_env(source, template)
    settings = Settings(discord_token="test", openai_api_key="test")
    values = parse_values(normalized)
    assert int(values["HISTORY_TURNS"]) == settings.history_turns == 20
    assert int(values["HISTORY_MAX_CHARS"]) == settings.history_max_chars == 16000
    assert int(values["CONVERSATION_SESSION_GAP_MINUTES"]) == settings.conversation_session_gap_minutes == 480
    source.write_text("HISTORY_TURNS=12\nHISTORY_MAX_CHARS=10000\n", encoding="utf-8")
    normalized, _ = normalize_env(source, template)
    values = parse_values(normalized)
    assert values["HISTORY_TURNS"] == "12"
    assert values["HISTORY_MAX_CHARS"] == "10000"
