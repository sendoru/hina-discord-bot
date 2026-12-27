"""Storage scopes preserve explicit domain decisions without a global switch."""

import pytest

from hina_bot.core.config import (
    GEMINI_STORE_DOMAINS,
    Settings,
    gemini_store_enabled,
    migrate_legacy_env_values,
)
from hina_bot.core.runtime_config import RUNTIME_SETTING_SPECS, RuntimeSettings
from hina_bot.core.store import Store


@pytest.mark.parametrize("domain", GEMINI_STORE_DOMAINS)
@pytest.mark.parametrize(("master", "override", "expected"), [
    (False, None, False), (True, None, True), (False, True, True),
    (True, False, False), (False, False, False), (True, True, True),
])
def test_domain_log_legacy_migration(master, override, expected, domain):
    env = {"GEMINI_STORE_INTERACTIONS": str(master).lower()}
    if override is not None:
        env[f"GEMINI_STORE_{domain.upper()}_INTERACTIONS"] = str(override).lower()
    migrated = migrate_legacy_env_values(env)
    config = Settings(discord_token="token", provider="gemini",
                      gemini_store_scopes=migrated["GEMINI_STORE_SCOPES"])
    assert gemini_store_enabled(config, domain) is expected
    assert set(migrated) == {"GEMINI_STORE_SCOPES"}


def test_other_providers_never_use_gemini_logging():
    config = Settings(discord_token="token", provider="openai", gemini_store_scopes="all")
    assert gemini_store_enabled(config, "memory") is False
    assert gemini_store_enabled(config, "classifier", provider="gemini") is True


def test_undefined_domain_is_rejected():
    with pytest.raises(ValueError, match="Unknown Gemini logging domain"):
        gemini_store_enabled(Settings(discord_token="token"), "misc")


@pytest.mark.parametrize("domain", GEMINI_STORE_DOMAINS)
def test_runtime_scopes_roundtrip(domain):
    store = Store.create(":memory:")
    try:
        config = RuntimeSettings(Settings(discord_token="token", provider="gemini",
                                          gemini_store_scopes="off"), store)
        assert "gemini_store_scopes" in RUNTIME_SETTING_SPECS
        assert config.set_text("GEMINI_STORE_SCOPES", domain) == domain
        config.reload()
        assert gemini_store_enabled(config, domain)
        assert all(not gemini_store_enabled(config, other) for other in GEMINI_STORE_DOMAINS if other != domain)
        assert config.reset("GEMINI_STORE_SCOPES") == "off"
        assert not gemini_store_enabled(config, domain)
    finally:
        store.close()
