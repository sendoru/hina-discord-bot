import json
import logging
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

from .channel_context_config import CHANNEL_CONTEXT_SETTINGS, validate_channel_context_settings
from .conversation_session import (
    DEFAULT_HISTORY_MAX_CHARS,
    DEFAULT_HISTORY_TURNS,
    DEFAULT_SESSION_GAP_MINUTES,
)

SUPPORTED_MODEL_PROVIDERS = frozenset({"openai", "gemini", "openrouter"})
OPENAI_REASONING_EFFORTS = ("default", "none", "minimal", "low", "medium", "high", "xhigh", "max")


OPENROUTER_REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
LEGACY_OPENROUTER_EFFORT_KEYS = (
    "openrouter_reasoning_effort",
    "openrouter_fast_reasoning_effort",
    "openrouter_smart_reasoning_effort",
)


def migrate_openrouter_reasoning(options: dict, legacy: dict, *, source: str) -> dict:
    """Convert a uniform legacy effort; never choose between distinct tiers."""
    if "reasoning" in options or not any(key in legacy for key in LEGACY_OPENROUTER_EFFORT_KEYS):
        return options
    fixed_key, fast_key, smart_key = LEGACY_OPENROUTER_EFFORT_KEYS
    fixed = str(legacy.get(fixed_key, "default")).strip().lower()
    efforts = [fixed]
    for key in (fast_key, smart_key):
        effort = str(legacy.get(key, "inherit")).strip().lower()
        efforts.append(fixed if effort == "inherit" else effort)
    if len(set(efforts)) != 1 or fixed not in ("default", *OPENROUTER_REASONING_EFFORTS):
        logging.getLogger("hina").warning(
            "Cannot migrate differing or invalid legacy OpenRouter reasoning settings (%s); "
            "set reasoning in OPENROUTER_REQUEST_OPTIONS manually", source,
        )
        return options
    if fixed == "default":
        return options
    reasoning = {"enabled": False} if fixed == "none" else {"effort": fixed}
    return {**options, "reasoning": reasoning}


def migrate_openrouter_reasoning_rows(
    startup: dict[str, str], overrides: dict[str, str], *, baseline: dict | None = None,
) -> None:
    """Retire encoded legacy rows, preserving whole-object override semantics."""
    option_key = "openrouter_request_options"

    def take_legacy(rows):
        return {key: json.loads(rows.pop(key)) for key in LEGACY_OPENROUTER_EFFORT_KEYS if key in rows}

    startup_legacy = take_legacy(startup)
    override_legacy = take_legacy(overrides)
    if not startup_legacy and not override_legacy:
        return
    startup_options = parse_openrouter_request_options(startup.get(option_key, "{}"))
    migrated_startup = migrate_openrouter_reasoning(startup_options, startup_legacy, source="DB startup")
    if migrated_startup != startup_options:
        startup[option_key] = json.dumps(migrated_startup, ensure_ascii=False, separators=(",", ":"))
    if not override_legacy and not (option_key in overrides and startup_legacy):
        return
    if option_key in overrides:
        options = parse_openrouter_request_options(overrides[option_key])
    else:
        options = baseline if baseline is not None else startup_options
    migrated = migrate_openrouter_reasoning(
        options, {**startup_legacy, **override_legacy}, source="DB runtime",
    )
    if migrated != options:
        overrides[option_key] = json.dumps(migrated, ensure_ascii=False, separators=(",", ":"))


def _valid_openrouter_number(value, *, allow_zero=False) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value) and (value >= 0 if allow_zero else value > 0)
    except OverflowError:
        return False


_OPENROUTER_PROVIDER_FIELDS = frozenset({
    "only", "order", "ignore", "allow_fallbacks", "require_parameters", "data_collection", "zdr",
    "sort", "preferred_max_latency", "preferred_min_throughput", "max_price",
})

# These control the bot's model, content, tool loop, output shape/budget, or transport.
_OPENROUTER_MANAGED_FIELDS = frozenset({
    "model", "models", "route", "preset", "input", "messages", "instructions", "prompt",
    "tools", "tool_choice", "functions", "function_call", "parallel_tool_calls", "max_tool_calls",
    "stop_server_tools_when", "plugins", "transforms", "stream", "stream_options", "background",
    "response_format", "text", "modalities", "n", "best_of", "include", "truncation",
    "max_tokens", "max_completion_tokens", "max_output_tokens", "max_new_tokens",
    "min_tokens", "min_output_tokens",
    "store", "previous_response_id", "previous_interaction_id", "conversation", "session_id",
    "reasoning_effort", "extra_body", "extra_headers", "extra_query", "timeout",
})


def _unique_json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON property")
    return result


def _openrouter_json_object(raw: str, name: str) -> dict:
    try:
        value = json.loads(raw, object_pairs_hook=_unique_json_object)
        # Reject non-finite numbers and unpaired surrogates before HTTP serialization.
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError):
        raise ValueError(f"Invalid {name}: expected valid JSON with unique keys") from None
    if not isinstance(value, dict):
        raise ValueError(f"Invalid {name}: expected a JSON object")  # noqa: TRY004
    return value


def _validate_openrouter_provider(preferences) -> None:
    if not isinstance(preferences, dict):
        raise ValueError("Invalid OpenRouter provider: expected an object")  # noqa: TRY004
    sorts = ("price", "latency", "throughput")
    percentiles = {"p50", "p75", "p90", "p99"}
    for key, item in preferences.items():
        if key in {"only", "order", "ignore"}:
            valid = (isinstance(item, list) and 0 < len(item) <= 64
                     and all(isinstance(name, str) and 0 < len(name.strip()) <= 128 for name in item))
        elif key == "data_collection":
            valid = item in ("allow", "deny")
        elif key == "sort":
            valid = item in sorts if isinstance(item, str) else (
                isinstance(item, dict) and not item.keys() - {"by", "partition"}
                and item.get("by") in sorts and item.get("partition", "model") in ("model", "none")
            )
        elif key in {"preferred_max_latency", "preferred_min_throughput"}:
            valid = _valid_openrouter_number(item) or (
                isinstance(item, dict) and bool(item) and not item.keys() - percentiles
                and all(_valid_openrouter_number(number) for number in item.values())
            )
        elif key == "max_price":
            valid = (
                isinstance(item, dict) and bool(item)
                and not item.keys() - {"prompt", "completion", "request"}
                and all(_valid_openrouter_number(number, allow_zero=True) for number in item.values())
            )
        elif key in {"allow_fallbacks", "require_parameters", "zdr"}:
            valid = isinstance(item, bool)
        else:
            continue
        if not valid:
            raise ValueError(f"Invalid OpenRouter provider preference {key}")


def parse_openrouter_request_options(raw: str) -> dict:
    options = _openrouter_json_object(raw, "OPENROUTER_REQUEST_OPTIONS")
    validate_openrouter_request_options(options)
    return options


def validate_openrouter_request_options(options: dict) -> None:
    managed = _OPENROUTER_MANAGED_FIELDS.intersection(options)
    if managed:
        fields = ", ".join(sorted(managed))
        raise ValueError(f"OpenRouter request options contain managed fields: {fields}")
    if any(key.startswith("_hina_") for key in options):
        raise ValueError("OpenRouter request options contain a reserved internal field")
    if _OPENROUTER_PROVIDER_FIELDS.intersection(options):
        raise ValueError("OpenRouter routing preferences belong inside the provider object")
    if options.get("provider") is not None:
        _validate_openrouter_provider(options["provider"])
    reasoning = options.get("reasoning")
    if reasoning is None:
        return
    if not isinstance(reasoning, dict):
        raise ValueError("Invalid OpenRouter reasoning: expected an object or null")  # noqa: TRY004
    if "effort" in reasoning and reasoning["effort"] not in OPENROUTER_REASONING_EFFORTS:
        raise ValueError("Invalid OpenRouter reasoning.effort")
    if "enabled" in reasoning and not isinstance(reasoning["enabled"], bool):
        raise ValueError("Invalid OpenRouter reasoning.enabled")
    if "exclude" in reasoning and reasoning["exclude"] is not False:
        raise ValueError("OpenRouter reasoning.exclude must be false to preserve replay")
    if reasoning.get("enabled") is False and reasoning.get("effort") not in (None, "none"):
        raise ValueError("Conflicting OpenRouter reasoning.enabled and reasoning.effort")


def migrate_openrouter_provider_json(raw: str) -> str:
    """Convert a saved provider-only object for the offline tools or DB upgrade."""
    provider = _openrouter_json_object(raw, "legacy OpenRouter provider preferences")
    _validate_openrouter_provider(provider)
    return json.dumps({"provider": provider} if provider else {}, ensure_ascii=False, separators=(",", ":"))


def load_openrouter_request_options(file_name: str, inline: str) -> dict:
    """Load the startup baseline; an explicit file never silently falls back."""
    if not file_name:
        return parse_openrouter_request_options(inline)
    path = Path(file_name)
    try:
        return parse_openrouter_request_options(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        raise ValueError("Unable to read OPENROUTER_REQUEST_OPTIONS_FILE") from None
    except ValueError as exc:
        raise ValueError(f"Invalid OPENROUTER_REQUEST_OPTIONS_FILE: {exc}") from None


def parse_openai_effort(value: str) -> str:
    effort = value.strip().lower()
    if effort not in OPENAI_REASONING_EFFORTS:
        raise ValueError(f"OpenAI reasoning effort must be one of {OPENAI_REASONING_EFFORTS}")
    return effort


GEMINI_THINKING_LEVELS = frozenset({"minimal", "low", "medium", "high"})
GEMINI_SERVICE_TIERS = frozenset({"standard", "flex"})
GEMINI_SEARCH_API_MODES = frozenset({"auto", "interactions", "generate_content"})
WEB_TOOL_BACKENDS = frozenset({"auto", "native", "local", "off"})
DEFAULT_WEB_TOOL_MAX_CALLS = 4
DEFAULT_LOCAL_TOOL_MAX_ROUNDS = 4
WEB_TOOL_CALL_LIMIT = 64
LOCAL_TOOL_ROUND_LIMIT = 16
CODE_EXECUTION_BACKENDS = frozenset({"auto", "native", "delegated"})
GEMINI_STORE_DOMAINS = frozenset({
    "answer", "memory", "classifier", "output_repair", "knowledge",
})


def parse_tool_budget(value: str, variable: str, maximum: int) -> int:
    try:
        budget = int(value)
    except ValueError as exc:
        raise ValueError(f"{variable}는 정수여야 합니다.") from exc
    if not 1 <= budget <= maximum:
        raise ValueError(f"{variable}는 1~{maximum}이어야 합니다.")
    return budget


def gemini_store_enabled(settings, domain: str, *, provider: str | None = None) -> bool:
    """Resolve an optional domain-specific storage override over the global switch."""
    if domain not in GEMINI_STORE_DOMAINS:
        raise ValueError(f"Unknown Gemini logging domain: {domain}")
    if (provider or getattr(settings, "provider", None)) != "gemini":
        return False
    override = getattr(settings, f"gemini_store_{domain}_interactions", None)
    if override is not None:
        return override
    return bool(getattr(settings, "gemini_store_interactions", False))
EXTERNAL_CONTEXT_POLICIES = frozenset({"full", "bot_interactions_only"})
MODEL_ROUTING_MODES = frozenset({"fixed", "adaptive"})
ROUTING_CLASSIFIER_MODES = frozenset({"off", "shadow", "active"})
DECISION_MODES = frozenset({"decision"})
RAG_MODES = frozenset({"off", "full", "tool"}) | DECISION_MODES
PERSONAL_MEMORY_READ_MODES = frozenset({"full"}) | DECISION_MODES


def parse_call_prefixes(value: str) -> tuple[str, ...]:
    """Parse comma-separated call prefixes, preserving meaningful trailing whitespace."""
    prefixes = tuple(dict.fromkeys(part.lstrip() for part in value.split(",") if part.strip()))
    if not prefixes or len(prefixes) > 20:
        raise ValueError("CALL_PREFIXES는 쉼표로 구분한 1~20개의 접두어여야 합니다.")
    if any(len(prefix) > 32 or any(char in prefix for char in "\r\n\0")
           for prefix in prefixes):
        raise ValueError("각 호출 접두어는 줄바꿈 없이 1~32자여야 합니다.")
    return prefixes


def parse_discord_id_set(value: str, variable: str) -> frozenset[int]:
    """Parse a comma-separated set of positive Discord snowflake IDs."""
    parts = [part.strip() for part in value.split(",") if part.strip()]
    if len(parts) > 100:
        raise ValueError(f"{variable}는 최대 100개의 Discord ID를 지정할 수 있습니다.")
    try:
        values = frozenset(int(part) for part in parts)
    except ValueError as exc:
        raise ValueError(f"{variable}는 쉼표로 구분한 Discord ID 목록이어야 합니다.") from exc
    if any(value <= 0 for value in values):
        raise ValueError(f"{variable}의 Discord ID는 양수여야 합니다.")
    return values


def _provider(value: str, variable: str) -> str:
    provider = value.strip().lower()
    if provider not in SUPPORTED_MODEL_PROVIDERS:
        allowed = ", ".join(sorted(SUPPORTED_MODEL_PROVIDERS))
        raise ValueError(f"{variable}는 {allowed} 중 하나여야 합니다.")
    return provider


def parse_external_context_policy(value: str) -> str:
    policy = value.strip().lower()
    if policy not in EXTERNAL_CONTEXT_POLICIES:
        allowed = ", ".join(sorted(EXTERNAL_CONTEXT_POLICIES))
        raise ValueError(f"EXTERNAL_CONTEXT_POLICY는 {allowed} 중 하나여야 합니다.")
    return policy


def canonical_rag_mode(value: str) -> str:
    return "full" if value in {"v1", "decision_shadow"} else value


def canonical_memory_read_mode(value: str) -> str:
    """Read the pre-#508 spelling from startup settings, stored config or historical traces."""
    return "full" if value in {"legacy", "shadow", "tiered_shadow", "tiered", "decision_shadow"} else value


GEMINI_PDF_SCOPES = ("answer", "memory", "knowledge", "decisions")


def parse_pdf_scope(value: str) -> str:
    parts = [part.strip().lower() for part in value.split(",")]
    if parts == ["all"]:
        return "all"
    if not parts or any(part not in GEMINI_PDF_SCOPES for part in parts):
        raise ValueError("Invalid GEMINI_PDF_SCOPE")
    selected = set(parts)
    return "all" if selected == set(GEMINI_PDF_SCOPES) else ",".join(
        domain for domain in GEMINI_PDF_SCOPES if domain in selected
    )


def parse_pdf_transport(value: str, *, legacy=False) -> str:
    mode = value.strip().lower()
    if legacy and mode == "auto":
        return "text"
    if mode not in {"text", "pdf"}:
        raise ValueError("GEMINI_PDF_TRANSPORT must be text or pdf")
    return mode


def migrate_legacy_env_values(values, *, warn: bool = False) -> dict[str, str]:
    """Translate retired dotenv keys/values at the input boundary only."""
    result = dict(values)
    for key in ("OPENAI_REASONING_EFFORT", "OPENAI_FAST_REASONING_EFFORT", "OPENAI_SMART_REASONING_EFFORT"):
        if key in result:
            result[key] = parse_openai_effort(result[key])
    old_model = result.pop("OPENAI_MODEL", "").strip()
    if old_model and not result.get("LLM_MODEL", "").strip():
        result["LLM_MODEL"] = old_model
    result.pop("MEMORY_SESSION_FOLLOWUP", None)
    result.pop("CONTEXT_INPUT_MODE", None)
    for key, canonical in (
        ("RAG_MODE", canonical_rag_mode),
        ("PERSONAL_MEMORY_READ_MODE", canonical_memory_read_mode),
    ):
        if key in result:
            raw = result[key].strip().lower()
            converted = canonical(raw)
            if converted != raw:
                result[key] = converted
    if "GEMINI_PDF_TRANSPORT" in result:
        result["GEMINI_PDF_TRANSPORT"] = parse_pdf_transport(
            result["GEMINI_PDF_TRANSPORT"].strip() or "text", legacy=True,
        )
    if "GEMINI_PDF_SCOPE" in result:
        result["GEMINI_PDF_SCOPE"] = parse_pdf_scope(result["GEMINI_PDF_SCOPE"].strip() or "all")
    if warn and any(values.get(key) != result.get(key) for key in (
        "OPENAI_MODEL", "MEMORY_SESSION_FOLLOWUP", "RAG_MODE", "PERSONAL_MEMORY_READ_MODE",
        "GEMINI_PDF_TRANSPORT", "GEMINI_PDF_SCOPE", "CONTEXT_INPUT_MODE",
    )):
        logging.getLogger("hina").warning(
            "Retired configuration migrated on read; update the environment or run hina-env-normalize"
        )
    if warn and (
        values.get("OPENROUTER_PROVIDER_PREFERENCES") or values.get("OPENROUTER_PROVIDER_PREFERENCES_FILE")
        or any(values.get(key.upper()) for key in LEGACY_OPENROUTER_EFFORT_KEYS)
    ):
        logging.getLogger("hina").warning(
            "Retired OpenRouter settings are ignored; run hina-env-normalize"
        )
    return result


def _env_key(provider: str) -> str:
    return {
        "openai": "OPENAI_API_KEY",
        "gemini": "GEMINI_API_KEY",
        "openrouter": "OPENROUTER_API_KEY",
    }[provider]


@dataclass(frozen=True, kw_only=True)
class Settings:
    discord_token: str
    model: str = "gpt-4.1-mini"
    model_routing_mode: str = "fixed"
    model_routing_smart_threshold: float = 2.0
    memory_routing_smart_threshold: float = 2.0
    fast_model: str = "gpt-4.1-mini"
    smart_model: str = "gpt-4.1-mini"
    fast_output_tokens: int = 4096
    smart_output_tokens: int = 8192
    answer_timeout_seconds: float = 45.0
    decision_timeout_seconds: float = 1.5
    memory_output_tokens: int = 4096
    # Runtime-editable output proofreader; .env supplies startup values.
    output_repair_mode: str = "off"
    output_repair_model: str = "auto"
    output_repair_timeout_seconds: float = 3.0
    routing_classifier_mode: str = "off"
    routing_classifier_provider: str = "openai"
    routing_classifier_model: str = "gpt-4.1-mini"
    routing_classifier_api_key: str = ""
    routing_classifier_timeout_seconds: float = 4.0
    routing_classifier_max_output_tokens: int = 256
    provider: str = "openai"
    openai_api_key: str = ""
    gemini_api_key: str = ""
    openrouter_affinity_secret: str = field(default="", repr=False)
    openrouter_api_key: str = ""
    openrouter_request_options: dict = field(default_factory=dict, repr=False)
    openrouter_request_options_file: str = ""
    openai_reasoning_effort: str = "default"
    openai_fast_reasoning_effort: str = "default"
    openai_smart_reasoning_effort: str = "default"
    gemini_thinking_level: str = "low"
    gemini_fast_thinking_level: str = "minimal"
    gemini_smart_thinking_level: str = "medium"
    gemini_store_interactions: bool = False
    gemini_store_answer_interactions: bool | None = None
    gemini_store_memory_interactions: bool | None = None
    gemini_store_classifier_interactions: bool | None = None
    gemini_store_output_repair_interactions: bool | None = None
    gemini_store_knowledge_interactions: bool | None = None
    gemini_service_tier: str = "standard"
    gemini_search_api_mode: str = "auto"
    code_execution_backend: str = "auto"
    db_path: str = "data/hina.sqlite3"
    prompt_path: str = ""
    call_prefixes: tuple[str, ...] = ("히나야",)
    empty_call_reply: str = "무슨 일이야?"
    special_dm_empty_call_reply: str = ""
    empty_response_reply: str = "..."
    dm_always_reply: bool = False
    always_reply_channel_ids: frozenset[int] = frozenset()
    public_memory_in_dm: bool = True
    external_context_policy: str = "bot_interactions_only"
    allowed_guild_ids: frozenset[int] = frozenset()
    cooldown: float = 5
    concurrency: int = 3
    output_tokens: int = 1000
    summary_every: int = 8
    structured_memory_every: int = 4
    structured_memory_stale_after_seconds: int = 8 * 60 * 60
    structured_memory_sweep_interval_seconds: int = 60 * 60
    history_turns: int = DEFAULT_HISTORY_TURNS
    raw_retention_turns: int = 1000
    history_max_chars: int = DEFAULT_HISTORY_MAX_CHARS
    usage_log_path: str = "data/logs/usage.jsonl"
    event_log_path: str = "data/logs/events.jsonl"
    channel_context_chars: int = CHANNEL_CONTEXT_SETTINGS["channel_context_chars"].default
    channel_context_max_messages: int = CHANNEL_CONTEXT_SETTINGS["channel_context_max_messages"].default
    channel_reply_context_max_chars: int = CHANNEL_CONTEXT_SETTINGS["channel_reply_context_max_chars"].default
    channel_reply_context_max_messages: int = CHANNEL_CONTEXT_SETTINGS["channel_reply_context_max_messages"].default
    channel_prior_source_context_max_chars: int = CHANNEL_CONTEXT_SETTINGS["channel_prior_source_context_max_chars"].default
    channel_prior_source_context_max_messages: int = CHANNEL_CONTEXT_SETTINGS["channel_prior_source_context_max_messages"].default
    channel_target_basic_context_max_chars: int = CHANNEL_CONTEXT_SETTINGS["channel_target_basic_context_max_chars"].default
    channel_target_basic_context_max_messages: int = CHANNEL_CONTEXT_SETTINGS["channel_target_basic_context_max_messages"].default
    channel_target_deep_context_max_chars: int = CHANNEL_CONTEXT_SETTINGS["channel_target_deep_context_max_chars"].default
    channel_target_deep_context_max_messages: int = CHANNEL_CONTEXT_SETTINGS["channel_target_deep_context_max_messages"].default
    channel_thread_context_max_chars: int = CHANNEL_CONTEXT_SETTINGS["channel_thread_context_max_chars"].default
    channel_thread_context_max_messages: int = CHANNEL_CONTEXT_SETTINGS["channel_thread_context_max_messages"].default
    channel_related_context_max_chars: int = CHANNEL_CONTEXT_SETTINGS["channel_related_context_max_chars"].default
    channel_related_context_max_messages: int = CHANNEL_CONTEXT_SETTINGS["channel_related_context_max_messages"].default
    channel_ambient_context_max_chars: int = CHANNEL_CONTEXT_SETTINGS["channel_ambient_context_max_chars"].default
    channel_ambient_context_max_messages: int = CHANNEL_CONTEXT_SETTINGS["channel_ambient_context_max_messages"].default
    channel_context_candidate_messages: int = CHANNEL_CONTEXT_SETTINGS["channel_context_candidate_messages"].default
    channel_reply_lookup_depth: int = CHANNEL_CONTEXT_SETTINGS["channel_reply_lookup_depth"].default
    channel_target_basic_lookup_messages: int = CHANNEL_CONTEXT_SETTINGS["channel_target_basic_lookup_messages"].default
    channel_target_basic_lookup_days: int = CHANNEL_CONTEXT_SETTINGS["channel_target_basic_lookup_days"].default
    channel_target_deep_lookup_messages: int = CHANNEL_CONTEXT_SETTINGS["channel_target_deep_lookup_messages"].default
    channel_target_deep_lookup_days: int = CHANNEL_CONTEXT_SETTINGS["channel_target_deep_lookup_days"].default
    recent_context_window_minutes: int = 60
    conversation_session_gap_minutes: int = DEFAULT_SESSION_GAP_MINUTES
    gemini_pdf_scope: str = "all"
    gemini_pdf_transport: str = "text"
    special_dm_user_id: int | None = None
    bot_admin_ids: frozenset[int] = frozenset()
    lore_path: str = ""
    lore_max_items: int = 6
    lore_max_chars: int = 3200
    community_lore: bool = True
    chat_web_search: bool = True
    web_search_backend: str = "native"
    url_context_backend: str = "native"
    web_tool_max_calls: int = DEFAULT_WEB_TOOL_MAX_CALLS
    local_tool_max_rounds: int = DEFAULT_LOCAL_TOOL_MAX_ROUNDS
    brave_search_api_key: str = field(default="", repr=False)
    rag_mode: str = "full"
    runtime_timezone: str = "Asia/Seoul"
    personal_memory_cross_scope: str = "on"
    server_memory_read: str = "on"
    personal_memory_read_mode: str = "full"
    runtime_locale: str = "ko-KR"
    runtime_default_location: str = ""
    audio_input_enabled: bool = True
    audio_max_attachments: int = 2
    audio_max_seconds: int = 300
    history_media_tool_enabled: bool = False
    history_media_max_calls: int = 2
    history_media_max_images: int = 3
    history_media_max_audio_seconds: int = 300
    history_media_max_total_mb: int = 12
    history_media_timeout_seconds: int = 15
    vision_max_attachments: int = 4
    vision_max_emojis: int = 12
    vision_max_stickers: int = 8
    vision_max_image_mb: int = 5
    vision_max_total_mb: int = 12
    # Startup-only: empty disables the fixed image reference.
    vision_hina_reference_path: str = ""
    # Startup-only (#472): keep a user's own photos on disk until memory extraction has
    # read them, then delete. Off by default.
    memory_visual_input: bool = False
    memory_visual_pending_max_mb: int = 256
    # Startup-only: pending native audio for future memory extraction (P1 storage only).
    memory_audio_input: bool = False
    memory_audio_max_attachments: int = 2
    memory_audio_max_seconds: int = 120
    memory_audio_pending_max_mb: int = 256

    def api_key_for(self, provider: str) -> str:
        provider = _provider(provider, "provider")
        return {
            "openai": self.openai_api_key,
            "gemini": self.gemini_api_key,
            "openrouter": self.openrouter_api_key,
        }[provider].strip()

    def routing_classifier_key(self) -> str:
        """Use a dedicated classifier credential when configured, otherwise the provider key."""
        return self.routing_classifier_api_key.strip() or self.api_key_for(
            self.routing_classifier_provider
        )

    @classmethod
    def load(cls):
        load_dotenv(Path.cwd() / ".env.local", override=False)
        load_dotenv(Path.cwd() / ".env", override=False)

        migrated_env = migrate_legacy_env_values(os.environ, warn=True)
        token = os.getenv("DISCORD_TOKEN", "").strip()
        if not token:
            raise ValueError(".env.local에 DISCORD_TOKEN을 설정해 주세요.")

        provider = _provider(os.getenv("LLM_PROVIDER", "openai"), "LLM_PROVIDER")

        rag_mode = migrated_env.get("RAG_MODE", "full").strip().lower() or "full"
        if rag_mode not in RAG_MODES:
            allowed = ", ".join(sorted(RAG_MODES))
            raise ValueError(f"RAG_MODE는 {allowed} 중 하나여야 합니다.")


        model = (migrated_env.get("LLM_MODEL", "").strip()
                 or ("gpt-4.1-mini" if provider == "openai" else ""))
        if not model:
            raise ValueError("LLM_MODEL을 설정해 주세요.")

        model_routing_mode = os.getenv("MODEL_ROUTING_MODE", "fixed").strip().lower()
        if model_routing_mode not in MODEL_ROUTING_MODES:
            allowed = ", ".join(sorted(MODEL_ROUTING_MODES))
            raise ValueError(f"MODEL_ROUTING_MODE은 {allowed} 중 하나여야 합니다.")

        try:
            model_routing_smart_threshold = float(
                os.getenv("MODEL_ROUTING_SMART_THRESHOLD", "2.0")
            )
            memory_routing_smart_threshold = float(
                os.getenv("MEMORY_ROUTING_SMART_THRESHOLD", "2.0")
            )
        except ValueError as exc:
            raise ValueError(
                "MODEL_ROUTING_SMART_THRESHOLD와 MEMORY_ROUTING_SMART_THRESHOLD는 숫자여야 합니다."
            ) from exc
        for variable, threshold in (
            ("MODEL_ROUTING_SMART_THRESHOLD", model_routing_smart_threshold),
            ("MEMORY_ROUTING_SMART_THRESHOLD", memory_routing_smart_threshold),
        ):
            if not math.isfinite(threshold) or not 0.1 <= threshold <= 10.0:
                raise ValueError(f"{variable}는 0.1~10.0 사이의 유한한 숫자여야 합니다.")

        fast_model = os.getenv("LLM_FAST_MODEL", "").strip() or model
        smart_model = os.getenv("LLM_SMART_MODEL", "").strip() or model
        if any(len(value) > 200 or any(c in value for c in "\r\n\0")
               for value in (fast_model, smart_model)):
            raise ValueError("LLM_FAST_MODEL과 LLM_SMART_MODEL은 줄바꿈 없이 200자 이하여야 합니다.")

        routing_classifier_mode = os.getenv(
            "ROUTING_CLASSIFIER_MODE", "off"
        ).strip().lower()
        if routing_classifier_mode not in ROUTING_CLASSIFIER_MODES:
            allowed = ", ".join(sorted(ROUTING_CLASSIFIER_MODES))
            raise ValueError(f"ROUTING_CLASSIFIER_MODE은 {allowed} 중 하나여야 합니다.")
        routing_classifier_provider = _provider(
            os.getenv("ROUTING_CLASSIFIER_PROVIDER", provider) or provider,
            "ROUTING_CLASSIFIER_PROVIDER",
        )
        classifier_model_value = os.getenv("ROUTING_CLASSIFIER_MODEL", "").strip()
        if (routing_classifier_mode != "off" and not classifier_model_value
                and routing_classifier_provider != provider):
            raise ValueError(
                "다른 provider의 routing classifier를 사용하려면 "
                "ROUTING_CLASSIFIER_MODEL을 설정해 주세요."
            )
        routing_classifier_model = classifier_model_value or fast_model
        if (len(routing_classifier_model) > 200
                or any(c in routing_classifier_model for c in "\r\n\0")):
            raise ValueError("ROUTING_CLASSIFIER_MODEL은 줄바꿈 없이 200자 이하여야 합니다.")
        try:
            routing_classifier_timeout_seconds = float(
                os.getenv("ROUTING_CLASSIFIER_TIMEOUT_SECONDS", "4")
            )
            routing_classifier_max_output_tokens = int(
                os.getenv("ROUTING_CLASSIFIER_MAX_OUTPUT_TOKENS", "256")
            )
        except ValueError as exc:
            raise ValueError(
                "ROUTING_CLASSIFIER_TIMEOUT_SECONDS와 "
                "ROUTING_CLASSIFIER_MAX_OUTPUT_TOKENS는 숫자여야 합니다."
            ) from exc

        memory_output_tokens = int(os.getenv("MEMORY_MAX_OUTPUT_TOKENS", "4096"))
        try:
            answer_timeout_seconds = float(os.getenv("ANSWER_TIMEOUT_SECONDS", "45.0"))
        except ValueError as exc:
            raise ValueError("ANSWER_TIMEOUT_SECONDS는 숫자여야 합니다.") from exc
        if not (math.isfinite(answer_timeout_seconds)
                and 1.0 <= answer_timeout_seconds <= 300.0):
            raise ValueError("ANSWER_TIMEOUT_SECONDS는 1~300 사이의 유한한 숫자여야 합니다.")

        try:
            decision_timeout_seconds = float(os.getenv("DECISION_TIMEOUT_SECONDS", "1.5"))
        except ValueError as exc:
            raise ValueError("DECISION_TIMEOUT_SECONDS는 숫자여야 합니다.") from exc
        if not (math.isfinite(decision_timeout_seconds)
                and 0.25 <= decision_timeout_seconds <= 30.0):
            raise ValueError("DECISION_TIMEOUT_SECONDS는 0.25~30.0 사이의 유한한 숫자여야 합니다.")

        output_repair_mode = os.getenv("OUTPUT_REPAIR_MODE", "off").strip().lower()
        if output_repair_mode not in {"off", "conservative", "aggressive"}:
            raise ValueError(
                "OUTPUT_REPAIR_MODE는 off, conservative, aggressive 중 하나여야 합니다."
            )
        output_repair_model = os.getenv("OUTPUT_REPAIR_MODEL", "auto").strip()
        if not output_repair_model or len(output_repair_model) > 200 or any(
            c in output_repair_model for c in "\r\n\0"
        ):
            raise ValueError("OUTPUT_REPAIR_MODEL은 줄바꿈 없이 1~200자여야 합니다.")
        try:
            output_repair_timeout_seconds = float(
                os.getenv("OUTPUT_REPAIR_TIMEOUT_SECONDS", "3.0")
            )
        except ValueError as exc:
            raise ValueError("OUTPUT_REPAIR_TIMEOUT_SECONDS는 숫자여야 합니다.") from exc
        if not (math.isfinite(output_repair_timeout_seconds)
                and 0.25 <= output_repair_timeout_seconds <= 30.0):
            raise ValueError(
                "OUTPUT_REPAIR_TIMEOUT_SECONDS는 0.25~30.0 사이의 유한한 숫자여야 합니다."
            )

        keys = {
            "openai": os.getenv("OPENAI_API_KEY", "").strip(),
            "gemini": os.getenv("GEMINI_API_KEY", "").strip(),
            "openrouter": os.getenv("OPENROUTER_API_KEY", "").strip(),
        }
        if not keys[provider]:
            raise ValueError(f"{_env_key(provider)}를 설정해 주세요.")

        routing_classifier_api_key = os.getenv("ROUTING_CLASSIFIER_API_KEY", "").strip()
        if (routing_classifier_mode != "off"
                and not routing_classifier_api_key
                and not keys[routing_classifier_provider]):
            raise ValueError(
                "ROUTING_CLASSIFIER_API_KEY 또는 "
                f"{_env_key(routing_classifier_provider)}를 설정해 주세요."
            )

        output_tokens = int(os.getenv("MAX_OUTPUT_TOKENS", "1000"))
        fast_output_tokens = int(os.getenv("FAST_MAX_OUTPUT_TOKENS", "4096"))
        smart_output_tokens = int(os.getenv("SMART_MAX_OUTPUT_TOKENS", "8192"))
        gemini_thinking_level = os.getenv("GEMINI_THINKING_LEVEL", "low").strip().lower()
        if gemini_thinking_level not in GEMINI_THINKING_LEVELS:
            allowed = ", ".join(sorted(GEMINI_THINKING_LEVELS))
            raise ValueError(f"GEMINI_THINKING_LEVEL은 {allowed} 중 하나여야 합니다.")
        gemini_fast_thinking_level = os.getenv(
            "GEMINI_FAST_THINKING_LEVEL", "minimal").strip().lower()
        gemini_smart_thinking_level = os.getenv(
            "GEMINI_SMART_THINKING_LEVEL", "medium").strip().lower()
        for variable, level in (
            ("GEMINI_FAST_THINKING_LEVEL", gemini_fast_thinking_level),
            ("GEMINI_SMART_THINKING_LEVEL", gemini_smart_thinking_level),
        ):
            if level not in GEMINI_THINKING_LEVELS:
                allowed = ", ".join(sorted(GEMINI_THINKING_LEVELS))
                raise ValueError(f"{variable}은 {allowed} 중 하나여야 합니다.")
        gemini_service_tier = os.getenv("GEMINI_SERVICE_TIER", "standard").strip().lower()
        if gemini_service_tier not in GEMINI_SERVICE_TIERS:
            raise ValueError("GEMINI_SERVICE_TIER은 standard 또는 flex여야 합니다.")
        gemini_search_api_mode = os.getenv(
            "GEMINI_SEARCH_API_MODE", "auto"
        ).strip().lower()
        if gemini_search_api_mode not in GEMINI_SEARCH_API_MODES:
            allowed = ", ".join(sorted(GEMINI_SEARCH_API_MODES))
            raise ValueError(f"GEMINI_SEARCH_API_MODE는 {allowed} 중 하나여야 합니다.")
        code_execution_backend = os.getenv("CODE_EXECUTION_BACKEND", "auto").strip().lower()
        if code_execution_backend not in CODE_EXECUTION_BACKENDS:
            allowed = ", ".join(sorted(CODE_EXECUTION_BACKENDS))
            raise ValueError(f"CODE_EXECUTION_BACKEND는 {allowed} 중 하나여야 합니다.")
        gemini_store_interactions = os.getenv(
            "GEMINI_STORE_INTERACTIONS", "false"
        ).strip().lower()
        if gemini_store_interactions not in {"true", "false"}:
            raise ValueError("GEMINI_STORE_INTERACTIONS는 true 또는 false여야 합니다.")
        store_overrides = {}
        for domain in ("ANSWER", "MEMORY", "CLASSIFIER", "OUTPUT_REPAIR", "KNOWLEDGE"):
            variable = f"GEMINI_STORE_{domain}_INTERACTIONS"
            raw = os.getenv(variable)
            if raw is None:
                store_overrides[domain] = None
                continue
            value = raw.strip().lower()
            if value not in {"true", "false"}:
                raise ValueError(f"{variable}는 true 또는 false여야 합니다.")
            store_overrides[domain] = value == "true"

        dm = os.getenv("DM_ALWAYS_REPLY", "false").lower()
        if dm not in {"true", "false"}:
            raise ValueError("DM_ALWAYS_REPLY는 true 또는 false여야 합니다.")
        public_memory = os.getenv("PUBLIC_SERVER_MEMORY_IN_DM", "true").lower()
        if public_memory not in {"true", "false"}:
            raise ValueError("PUBLIC_SERVER_MEMORY_IN_DM은 true 또는 false여야 합니다.")
        external_context_policy = parse_external_context_policy(
            os.getenv("EXTERNAL_CONTEXT_POLICY", "bot_interactions_only")
        )
        community_lore = os.getenv("COMMUNITY_LORE", "true").lower()
        if community_lore not in {"true", "false"}:
            raise ValueError("COMMUNITY_LORE는 true 또는 false여야 합니다.")
        web_search_backend = os.getenv("WEB_SEARCH_BACKEND", "native").strip().lower()
        url_context_backend = os.getenv("URL_CONTEXT_BACKEND", "native").strip().lower()
        for variable, value in (("WEB_SEARCH_BACKEND", web_search_backend), ("URL_CONTEXT_BACKEND", url_context_backend)):
            if value not in WEB_TOOL_BACKENDS:
                raise ValueError(f"{variable}는 auto/native/local/off 중 하나여야 합니다.")
        chat_web_search = os.getenv("CHAT_WEB_SEARCH", "true").lower()
        if chat_web_search not in {"true", "false"}:
            raise ValueError("CHAT_WEB_SEARCH는 true 또는 false여야 합니다.")

        empty_call_reply = os.getenv("EMPTY_CALL_REPLY", "무슨 일이야?").strip()
        special_dm_empty_call_reply = os.getenv("SPECIAL_DM_EMPTY_CALL_REPLY", "").strip()
        empty_response_reply = os.getenv("EMPTY_RESPONSE_REPLY", "...").strip()
        if not empty_call_reply or not empty_response_reply:
            raise ValueError("EMPTY_CALL_REPLY와 EMPTY_RESPONSE_REPLY는 비울 수 없습니다.")
        for variable, value in (
            ("EMPTY_CALL_REPLY", empty_call_reply),
            ("SPECIAL_DM_EMPTY_CALL_REPLY", special_dm_empty_call_reply),
            ("EMPTY_RESPONSE_REPLY", empty_response_reply),
        ):
            if len(value) > 200 or any(c in value for c in "\r\n\0"):
                raise ValueError(f"{variable}는 줄바꿈 없이 200자 이하여야 합니다.")

        runtime_timezone = os.getenv("RUNTIME_TIMEZONE", "Asia/Seoul").strip() or "Asia/Seoul"
        try:
            ZoneInfo(runtime_timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"알 수 없는 RUNTIME_TIMEZONE입니다: {runtime_timezone}") from exc
        runtime_locale = os.getenv("RUNTIME_LOCALE", "ko-KR").strip() or "ko-KR"
        runtime_default_location = os.getenv("RUNTIME_DEFAULT_LOCATION", "").strip()
        if (len(runtime_locale) > 32 or any(c in runtime_locale for c in "\r\n\0")
                or len(runtime_default_location) > 100
                or any(c in runtime_default_location for c in "\r\n\0")):
            raise ValueError("RUNTIME_LOCALE은 32자, RUNTIME_DEFAULT_LOCATION은 100자 이하여야 합니다.")

        # The environment migration boundary has already parsed these values.
        pdf_scope = migrated_env.get("GEMINI_PDF_SCOPE", "all")
        pdf_mode = migrated_env.get("GEMINI_PDF_TRANSPORT", "text")
        personal_memory_cross_scope = os.getenv("PERSONAL_MEMORY_CROSS_SCOPE", "on").strip().lower()
        if personal_memory_cross_scope not in {"on", "off"}:
            raise ValueError("PERSONAL_MEMORY_CROSS_SCOPE must be on or off")
        server_memory_read = os.getenv("SERVER_MEMORY_READ", "on").strip().lower()
        if server_memory_read not in {"on", "off"}:
            raise ValueError("SERVER_MEMORY_READ must be on or off")
        personal_memory_read_mode = (
            migrated_env.get("PERSONAL_MEMORY_READ_MODE", "full").strip().lower() or "full"
        )
        if personal_memory_read_mode not in PERSONAL_MEMORY_READ_MODES:
            allowed = ", ".join(sorted(PERSONAL_MEMORY_READ_MODES))
            raise ValueError(f"PERSONAL_MEMORY_READ_MODE는 {allowed} 중 하나여야 합니다.")

        audio_input_enabled = os.getenv("AUDIO_INPUT_ENABLED", "on").strip().lower()
        if audio_input_enabled not in {"on", "off"}:
            raise ValueError("AUDIO_INPUT_ENABLED은 on 또는 off여야 합니다.")
        audio_max_attachments = int(os.getenv("AUDIO_MAX_ATTACHMENTS", "2"))
        audio_max_seconds = int(os.getenv("AUDIO_MAX_SECONDS", "300"))
        history_media_enabled = os.getenv("HISTORY_MEDIA_TOOL_ENABLED", "off").strip().lower()
        if history_media_enabled not in {"on", "off"}:
            raise ValueError("HISTORY_MEDIA_TOOL_ENABLED must be on or off")
        vision_max_attachments = int(os.getenv("VISION_MAX_ATTACHMENTS", "4"))
        vision_max_emojis = int(os.getenv("VISION_MAX_EMOJIS", "12"))
        vision_max_stickers = int(os.getenv("VISION_MAX_STICKERS", "8"))
        vision_max_image_mb = int(os.getenv("VISION_MAX_IMAGE_MB", "5"))
        vision_max_total_mb = int(os.getenv("VISION_MAX_TOTAL_MB", "12"))

        memory_visual_input = os.getenv("MEMORY_VISUAL_INPUT", "off").strip().lower() or "off"
        if memory_visual_input not in {"off", "on"}:
            raise ValueError("MEMORY_VISUAL_INPUT은 off 또는 on이어야 합니다.")
        memory_visual_pending_max_mb = int(os.getenv("MEMORY_VISUAL_PENDING_MAX_MB", "256"))
        memory_audio_input = os.getenv("MEMORY_AUDIO_INPUT", "off").strip().lower() or "off"
        if memory_audio_input not in {"off", "on"}:
            raise ValueError("MEMORY_AUDIO_INPUT은 off 또는 on이어야 합니다.")
        memory_audio_max_attachments = int(os.getenv("MEMORY_AUDIO_MAX_ATTACHMENTS", "2"))
        memory_audio_max_seconds = int(os.getenv("MEMORY_AUDIO_MAX_SECONDS", "120"))
        memory_audio_pending_max_mb = int(os.getenv("MEMORY_AUDIO_PENDING_MAX_MB", "256"))

        s = cls(
            discord_token=token,
            provider=provider,
            model_routing_mode=model_routing_mode,
            model_routing_smart_threshold=model_routing_smart_threshold,
            memory_routing_smart_threshold=memory_routing_smart_threshold,
            fast_model=fast_model, smart_model=smart_model,
            fast_output_tokens=fast_output_tokens,
            smart_output_tokens=smart_output_tokens,
            answer_timeout_seconds=answer_timeout_seconds,
            decision_timeout_seconds=decision_timeout_seconds,
            output_repair_mode=output_repair_mode,
            output_repair_model=output_repair_model,
            output_repair_timeout_seconds=output_repair_timeout_seconds,
            routing_classifier_mode=routing_classifier_mode,
            routing_classifier_provider=routing_classifier_provider,
            routing_classifier_model=routing_classifier_model,
            routing_classifier_api_key=routing_classifier_api_key,
            routing_classifier_timeout_seconds=routing_classifier_timeout_seconds,
            routing_classifier_max_output_tokens=routing_classifier_max_output_tokens,
            openai_api_key=keys["openai"], gemini_api_key=keys["gemini"],
            openrouter_affinity_secret=os.getenv("OPENROUTER_AFFINITY_SECRET", "").strip(),
            openrouter_api_key=keys["openrouter"],
            openrouter_request_options=load_openrouter_request_options(
                os.getenv("OPENROUTER_REQUEST_OPTIONS_FILE", "").strip(),
                os.getenv("OPENROUTER_REQUEST_OPTIONS", "{}"),
            ),
            openrouter_request_options_file=os.getenv(
                "OPENROUTER_REQUEST_OPTIONS_FILE", ""
            ).strip(),
            openai_reasoning_effort=parse_openai_effort(os.getenv("OPENAI_REASONING_EFFORT", "default")),
            openai_fast_reasoning_effort=parse_openai_effort(os.getenv("OPENAI_FAST_REASONING_EFFORT", "default")),
            openai_smart_reasoning_effort=parse_openai_effort(os.getenv("OPENAI_SMART_REASONING_EFFORT", "default")),
            gemini_thinking_level=gemini_thinking_level,
            gemini_fast_thinking_level=gemini_fast_thinking_level,
            gemini_smart_thinking_level=gemini_smart_thinking_level,
            gemini_store_interactions=gemini_store_interactions == "true",
            gemini_service_tier=gemini_service_tier,
            gemini_search_api_mode=gemini_search_api_mode,
            code_execution_backend=code_execution_backend,
            gemini_store_answer_interactions=store_overrides["ANSWER"],
            gemini_store_memory_interactions=store_overrides["MEMORY"],
            gemini_store_classifier_interactions=store_overrides["CLASSIFIER"],
            gemini_store_output_repair_interactions=store_overrides["OUTPUT_REPAIR"],
            gemini_store_knowledge_interactions=store_overrides["KNOWLEDGE"],
            special_dm_user_id=int(os.environ["SPECIAL_DM_USER_ID"])
            if os.getenv("SPECIAL_DM_USER_ID", "").strip() else None,
            bot_admin_ids=frozenset(int(x.strip()) for x in
                                   os.getenv("BOT_ADMIN_IDS", "").split(",") if x.strip()),
            model=model,
            memory_output_tokens=memory_output_tokens,
            db_path=os.getenv("DATABASE_PATH", "data/hina.sqlite3"),
            prompt_path=os.getenv("CHARACTER_PROMPT_PATH", ""),
            call_prefixes=parse_call_prefixes(os.getenv("CALL_PREFIXES", "히나야")),
            empty_call_reply=empty_call_reply,
            special_dm_empty_call_reply=special_dm_empty_call_reply,
            empty_response_reply=empty_response_reply,
            dm_always_reply=dm == "true",
            always_reply_channel_ids=parse_discord_id_set(
                os.getenv("ALWAYS_REPLY_CHANNEL_IDS", ""),
                "ALWAYS_REPLY_CHANNEL_IDS",
            ),
            public_memory_in_dm=public_memory == "true",
            external_context_policy=external_context_policy,
            personal_memory_cross_scope=personal_memory_cross_scope,
            server_memory_read=server_memory_read,
            personal_memory_read_mode=personal_memory_read_mode,
            allowed_guild_ids=frozenset(int(x.strip()) for x in
                                       os.getenv("ALLOWED_GUILD_IDS", "").split(",") if x.strip()),
            cooldown=float(os.getenv("COOLDOWN_SECONDS", "5")),
            concurrency=int(os.getenv("MAX_CONCURRENT_REQUESTS", "3")),
            output_tokens=output_tokens,
            summary_every=int(os.getenv("SUMMARY_EVERY", "8")),
            structured_memory_every=int(os.getenv("STRUCTURED_MEMORY_EVERY", "4")),
            structured_memory_stale_after_seconds=int(
                os.getenv("STRUCTURED_MEMORY_STALE_AFTER_SECONDS", str(8 * 60 * 60))
            ),
            structured_memory_sweep_interval_seconds=int(
                os.getenv("STRUCTURED_MEMORY_SWEEP_INTERVAL_SECONDS", str(60 * 60))
            ),
            **{
                key: int(os.getenv(key.upper(), str(spec.default)))
                for key, spec in CHANNEL_CONTEXT_SETTINGS.items()
            },
            recent_context_window_minutes=int(os.getenv("RECENT_CONTEXT_WINDOW_MINUTES", "60")),
            conversation_session_gap_minutes=int(os.getenv("CONVERSATION_SESSION_GAP_MINUTES", str(DEFAULT_SESSION_GAP_MINUTES))),
            gemini_pdf_transport=pdf_mode,
            gemini_pdf_scope=pdf_scope,
            history_turns=int(os.getenv("HISTORY_TURNS", str(DEFAULT_HISTORY_TURNS))),
            raw_retention_turns=int(os.getenv("RAW_RETENTION_TURNS", "1000")),
            history_max_chars=int(os.getenv("HISTORY_MAX_CHARS", str(DEFAULT_HISTORY_MAX_CHARS))),
            usage_log_path=os.getenv("USAGE_LOG_PATH", "data/logs/usage.jsonl"),
            event_log_path=os.getenv("EVENT_LOG_PATH", "data/logs/events.jsonl"),
            lore_path=os.getenv("LORE_PATH", ""),
            lore_max_items=int(os.getenv("LORE_MAX_ITEMS", "6")),
            lore_max_chars=int(os.getenv("LORE_MAX_CHARS", "3200")),
            community_lore=community_lore == "true",
            chat_web_search=chat_web_search == "true",
            web_search_backend=web_search_backend,
            url_context_backend=url_context_backend,
            web_tool_max_calls=parse_tool_budget(
                os.getenv("WEB_TOOL_MAX_CALLS", str(DEFAULT_WEB_TOOL_MAX_CALLS)),
                "WEB_TOOL_MAX_CALLS", WEB_TOOL_CALL_LIMIT,
            ),
            local_tool_max_rounds=parse_tool_budget(
                os.getenv("LOCAL_TOOL_MAX_ROUNDS", str(DEFAULT_LOCAL_TOOL_MAX_ROUNDS)),
                "LOCAL_TOOL_MAX_ROUNDS", LOCAL_TOOL_ROUND_LIMIT,
            ),
            brave_search_api_key=os.getenv("BRAVE_SEARCH_API_KEY", "").strip(),
            rag_mode=rag_mode,
            runtime_timezone=runtime_timezone,
            runtime_locale=runtime_locale,
            runtime_default_location=runtime_default_location,
            audio_input_enabled=audio_input_enabled == "on",
            audio_max_attachments=audio_max_attachments,
            audio_max_seconds=audio_max_seconds,
            history_media_tool_enabled=history_media_enabled == "on",
            history_media_max_calls=int(os.getenv("HISTORY_MEDIA_MAX_CALLS", "2")),
            history_media_max_images=int(os.getenv("HISTORY_MEDIA_MAX_IMAGES", "3")),
            history_media_max_audio_seconds=int(os.getenv("HISTORY_MEDIA_MAX_AUDIO_SECONDS", "300")),
            history_media_max_total_mb=int(os.getenv("HISTORY_MEDIA_MAX_TOTAL_MB", "12")),
            history_media_timeout_seconds=int(os.getenv("HISTORY_MEDIA_TIMEOUT_SECONDS", "15")),
            vision_max_attachments=vision_max_attachments,
            vision_max_emojis=vision_max_emojis,
            vision_max_stickers=vision_max_stickers,
            vision_max_image_mb=vision_max_image_mb,
            vision_max_total_mb=vision_max_total_mb,
            vision_hina_reference_path=os.getenv("VISION_HINA_REFERENCE_PATH", "").strip(),
            memory_visual_input=memory_visual_input == "on",
            memory_visual_pending_max_mb=memory_visual_pending_max_mb,
            memory_audio_input=memory_audio_input == "on",
            memory_audio_max_attachments=memory_audio_max_attachments,
            memory_audio_max_seconds=memory_audio_max_seconds,
            memory_audio_pending_max_mb=memory_audio_pending_max_mb,
        )
        validate_channel_context_settings(s)
        if s.special_dm_user_id is not None and s.special_dm_user_id <= 0:
            raise ValueError("SPECIAL_DM_USER_ID는 양의 Discord 사용자 ID여야 합니다.")
        vision_total = s.vision_max_attachments + s.vision_max_emojis + s.vision_max_stickers
        if not (0 <= s.cooldown <= 3600 and 1 <= s.concurrency <= 20
                and 128 <= s.output_tokens <= 65536
                and 128 <= s.fast_output_tokens <= s.smart_output_tokens <= 65536
                and 128 <= s.memory_output_tokens <= 65536
                and 0.25 <= s.routing_classifier_timeout_seconds <= 30.0
                and 32 <= s.routing_classifier_max_output_tokens <= 1024
                and 0.1 <= s.model_routing_smart_threshold <= 10.0
                and 0.1 <= s.memory_routing_smart_threshold <= 10.0
                and 0 <= s.history_max_chars <= 120000
                and 15 <= s.recent_context_window_minutes <= 180
                and (s.conversation_session_gap_minutes == 0
                     or 15 <= s.conversation_session_gap_minutes <= 1440)
                and 2 <= s.structured_memory_every <= s.history_turns <= 30
                and 2 <= s.summary_every <= s.history_turns
                and 60 <= s.structured_memory_stale_after_seconds <= 7 * 24 * 60 * 60
                and (s.structured_memory_sweep_interval_seconds == 0
                     or 60 <= s.structured_memory_sweep_interval_seconds <= 24 * 60 * 60)
                and 0 <= s.lore_max_items <= 20 and 0 <= s.lore_max_chars <= 12000
                and 0 <= s.audio_max_attachments <= 8
                and 1 <= s.audio_max_seconds <= 1800
                and 1 <= s.history_media_max_calls <= 2
                and 1 <= s.history_media_max_images <= 3
                and 1 <= s.history_media_max_audio_seconds <= 300
                and 1 <= s.history_media_max_total_mb <= 12
                and 1 <= s.history_media_timeout_seconds <= 15
                and 0 <= s.vision_max_attachments <= 32
                and 0 <= s.vision_max_emojis <= 32
                and 0 <= s.vision_max_stickers <= 32
                and vision_total <= 32
                and 1 <= s.vision_max_image_mb <= 20
                and 1 <= s.vision_max_total_mb <= 32
                and 16 <= s.memory_visual_pending_max_mb <= 4096
                and 0 <= s.memory_audio_max_attachments <= 2
                and 1 <= s.memory_audio_max_seconds <= 1800
                and 16 <= s.memory_audio_pending_max_mb <= 4096):
            raise ValueError("설정 범위 오류: cooldown 0~3600, concurrency 1~20, "
                             "output_tokens 128~65536, fast output <= smart output, "
                             "memory output tokens 128~65536, "
                             "routing classifier timeout 0.25~30초, output tokens 32~1024, "
                             "model/memory routing smart threshold 0.1~10.0, "
                             "recent context window 15~180분, "
                             "conversation session gap 15~1440분, "
                             "structured_memory_every와 summary_every는 각각 2 <= cadence <= history_turns <= 30, "
                             "structured memory stale은 60초~7일, sweep interval은 0 또는 60초~24시간, "
                             "lore_max_items 0~20, lore_max_chars 0~12000, "
                             "audio attachments 0~8, audio max duration 1~1800초, "
                             "vision source quota는 각각 0~32이고 합계는 32 이하, "
                             "vision image 1~20 MiB, total 1~32 MiB, "
                             "memory visual pending 상한은 16~4096 MB, memory audio pending 상한은 16~4096 MB, "
                             "memory audio attachments 0~2, seconds 1~AUDIO_MAX_SECONDS")
        if not s.history_turns <= s.raw_retention_turns <= 100000:
            raise ValueError("RAW_RETENTION_TURNS는 HISTORY_TURNS 이상, 100000 이하여야 해요.")
        return s
