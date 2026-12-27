"""One-way migration of retired configuration at environment/SQLite boundaries."""

import json

from .config import (
    GEMINI_STORE_DOMAINS,
    canonical_scopes,
    parse_pdf_scope,
    parse_store_scopes,
)

STORE_MASTER = "gemini_store_interactions"
STORE_KEYS = {domain: f"gemini_store_{domain}_interactions" for domain in GEMINI_STORE_DOMAINS}
STORE_LEGACY = {STORE_MASTER, *STORE_KEYS.values()}
FIXED_LEGACY = {
    "public_memory_in_dm", "gemini_service_tier", "gemini_search_api_mode", "code_execution_backend",
}
RETIRED_RUNTIME_KEYS = FIXED_LEGACY | STORE_LEGACY | {"chat_web_search", "gemini_pdf_transport"}
_ENV_NAMES = {"public_memory_in_dm": "PUBLIC_SERVER_MEMORY_IN_DM"}


def env_name(key):
    return _ENV_NAMES.get(key, key.upper())


def _bool(value, key):
    if type(value) is bool:
        return value
    if isinstance(value, str) and value.lower().strip() in {"true", "false"}:
        return value.lower().strip() == "true"
    raise ValueError(f"Invalid retired boolean configuration: {key}")


def _scopes_from_legacy(values, fallback="off"):
    enabled = parse_store_scopes(fallback).split(",")
    master = values.get(STORE_MASTER)
    selected = []
    for domain, key in STORE_KEYS.items():
        value = values.get(key)
        if value is None:
            value = master
        if value is None:
            value = "all" in enabled or domain in enabled
        if _bool(value, key):
            selected.append(domain)
    return canonical_scopes(selected, GEMINI_STORE_DOMAINS)


def _pdf_legacy(values, fallback="off"):
    transport = values.get("gemini_pdf_transport")
    if transport is None:
        transport = "text" if fallback == "off" else "pdf"
    transport = transport.strip().lower() or "text"
    if transport not in {"text", "auto", "pdf"}:
        raise ValueError("Invalid retired GEMINI_PDF_TRANSPORT")
    scope = parse_pdf_scope(values.get("gemini_pdf_scope", "") or (
        fallback if fallback != "off" else "all"
    ))
    return scope if transport == "pdf" else "off"


def legacy_env_rows(values):
    """Return only legacy groups actually present, preserving inheritance."""
    rows = {}
    if any(env_name(key) in values for key in STORE_LEGACY):
        rows[STORE_MASTER] = values.get(env_name(STORE_MASTER), "false")
        rows.update({key: values.get(env_name(key)) for key in STORE_KEYS.values()})
    if "GEMINI_PDF_TRANSPORT" in values:
        rows["gemini_pdf_transport"] = values["GEMINI_PDF_TRANSPORT"]
        rows["gemini_pdf_scope"] = values.get("GEMINI_PDF_SCOPE", "all")
    if "CHAT_WEB_SEARCH" in values:
        rows["chat_web_search"] = values["CHAT_WEB_SEARCH"]
        rows["web_search_backend"] = values.get("WEB_SEARCH_BACKEND", "native")
    return rows


def migrate_simplified_env(values):
    result = dict(values)
    legacy = legacy_env_rows(values)
    if "GEMINI_STORE_SCOPES" in result:
        result["GEMINI_STORE_SCOPES"] = parse_store_scopes(result["GEMINI_STORE_SCOPES"])
    elif STORE_MASTER in legacy:
        result["GEMINI_STORE_SCOPES"] = _scopes_from_legacy(legacy)
    if "gemini_pdf_transport" in legacy:
        result["GEMINI_PDF_SCOPE"] = _pdf_legacy(legacy)
    elif "GEMINI_PDF_SCOPE" in result:
        result["GEMINI_PDF_SCOPE"] = parse_pdf_scope(result["GEMINI_PDF_SCOPE"])
    if "chat_web_search" in legacy and not _bool(legacy["chat_web_search"], "CHAT_WEB_SEARCH"):
        result["WEB_SEARCH_BACKEND"] = "off"
    if "AUDIO_INPUT_ENABLED" in result:
        enabled = result.pop("AUDIO_INPUT_ENABLED").strip().lower()
        if enabled not in {"on", "off"}:
            raise ValueError("Invalid retired AUDIO_INPUT_ENABLED")
        if enabled == "off":
            result["AUDIO_MAX_ATTACHMENTS"] = "0"
    for key in RETIRED_RUNTIME_KEYS:
        result.pop(env_name(key), None)
    return result


def migrate_simplified_rows(startup, overrides, *, baseline=None, env=None, prefer_env=True):
    """Canonicalize old rows atomically, preserving effective scope restrictions.

    Rows are JSON strings. Only affected groups are changed. A new consolidated
    store override wins over stale legacy rows. The old startup snapshot supplies
    components not explicitly overridden (notably disabled per-domain storage).
    """
    keys = startup.keys() | overrides.keys()
    env = env or {}
    legacy_env = legacy_env_rows(env)
    # A pre-upgrade database may contain only the scope/backend override,
    # without a recorded startup snapshot. Honor the old env gate once;
    # a canonical startup snapshot means subsequent edits use the new API.
    pdf_legacy = "gemini_pdf_transport" in keys or (
        "gemini_pdf_transport" in legacy_env
        and "gemini_pdf_scope" in overrides and "gemini_pdf_scope" not in startup
    )
    search_legacy = "chat_web_search" in keys or (
        "chat_web_search" in legacy_env
        and "web_search_backend" in overrides and "web_search_backend" not in startup
    )
    if not (RETIRED_RUNTIME_KEYS & keys or pdf_legacy or search_legacy):
        return
    relevant = set()
    if STORE_LEGACY & keys:
        relevant.update(STORE_LEGACY | {"gemini_store_scopes"})
    if pdf_legacy:
        relevant.update({"gemini_pdf_transport", "gemini_pdf_scope"})
    if search_legacy:
        relevant.update({"chat_web_search", "web_search_backend"})

    def decoded(rows):
        return {key: json.loads(value) for key, value in rows.items() if key in relevant}

    old_start = decoded(startup)
    old_override = decoded(overrides)
    converted_env = migrate_simplified_env(env)
    base = {key: converted_env.get(env_name(key), default) for key, default in (
        ("gemini_store_scopes", "off"), ("gemini_pdf_scope", "off"), ("web_search_backend", "native"),
    )}
    base.update(baseline or {})
    if "GEMINI_STORE_SCOPES" in env:
        # New explicit list supersedes stale legacy env declarations.
        legacy_env = {key: value for key, value in legacy_env.items() if key not in STORE_LEGACY}
    # Actual current legacy env, when available, supersedes the previous snapshot.
    inherit = ({**old_start, **legacy_env} if prefer_env else {**legacy_env, **old_start})
    effective = {**inherit, **old_override}

    def put(rows, key, value):
        rows[key] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    if STORE_LEGACY & old_start.keys() and "gemini_store_scopes" not in old_start:
        put(startup, "gemini_store_scopes", _scopes_from_legacy(old_start))
    if STORE_LEGACY & old_override.keys() and "gemini_store_scopes" not in old_override:
        fallback = old_start.get("gemini_store_scopes", base["gemini_store_scopes"]) if not prefer_env else base["gemini_store_scopes"]
        put(overrides, "gemini_store_scopes", _scopes_from_legacy(effective, fallback))

    if "gemini_pdf_transport" in old_start:
        put(startup, "gemini_pdf_scope", _pdf_legacy(old_start))
    if ("gemini_pdf_transport" in old_override
            or ("gemini_pdf_scope" in old_override and "gemini_pdf_transport" in inherit)):
        fallback = old_start.get("gemini_pdf_scope", base["gemini_pdf_scope"]) if not prefer_env else base["gemini_pdf_scope"]
        put(overrides, "gemini_pdf_scope", _pdf_legacy(effective, fallback))

    if "chat_web_search" in old_start and not _bool(old_start["chat_web_search"], "chat_web_search"):
        put(startup, "web_search_backend", "off")
    if ("chat_web_search" in old_override
            or ("web_search_backend" in old_override and "chat_web_search" in inherit)):
        value = effective.get("web_search_backend", base.get("web_search_backend", "native"))
        if not _bool(effective.get("chat_web_search", True), "chat_web_search"):
            value = "off"
        put(overrides, "web_search_backend", value)

    for rows in (startup, overrides):
        for key in RETIRED_RUNTIME_KEYS:
            rows.pop(key, None)
