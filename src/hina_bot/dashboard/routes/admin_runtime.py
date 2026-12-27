from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from hina_bot.core.channel_context_config import CHANNEL_CONTEXT_SETTINGS
from hina_bot.core.runtime_config import (
    OPENROUTER_OPTIONS_FILE_SNAPSHOT_KEY,
    PROVIDER_ROUTE_KEYS,
    RUNTIME_SETTING_SPECS,
    decode_runtime_value,
    format_runtime_value,
)

from ..admin_write import AdminCommandWriter
from ..repository import AdminRepository


def _runtime_edit_value(value: object) -> str:
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, indent=2)
    if isinstance(value, tuple):
        return ", ".join(value)
    if isinstance(value, (set, frozenset)):
        return ", ".join(str(item) for item in sorted(value))
    if isinstance(value, bool):
        return "on" if value else "off"
    if value is None:
        return "inherit"
    if value == "":
        return ""
    return str(value)


COLLECTION_KINDS = {"prefixes", "discord_ids"}


# Keep dashboard grouping independent of the runtime settings schema. Newly added
# settings without a category remain visible in the "Other" section.
RUNTIME_CONFIG_SECTIONS = (
    (
        "discord",
        "Discord & Replies",
        "Triggers, reply behavior, and cooldowns",
        (
            "call_prefixes",
            "dm_always_reply",
            "always_reply_channel_ids",
            "cooldown",
            "empty_call_reply",
            "special_dm_empty_call_reply",
            "empty_response_reply",
        ),
    ),
    (
        "models",
        "Models & Generation",
        "Model selection, routing, tokens, and thinking levels",
        (
            "provider",
            "model_routing_mode",
            "model",
            "answer_timeout_seconds",
            "decision_timeout_seconds",
            "fast_model",
            "smart_model",
            "model_routing_smart_threshold",
            "output_tokens",
            "fast_output_tokens",
            "smart_output_tokens",
            "routing_classifier_max_output_tokens",
            "openrouter_request_options",
            "openai_reasoning_effort",
            "openai_fast_reasoning_effort",
            "openai_smart_reasoning_effort",
            "gemini_thinking_level",
            "gemini_fast_thinking_level",
            "gemini_smart_thinking_level",
        ),
    ),
    (
        "context",
        "Conversation & Privacy",
        "Conversation history, context collection, and privacy boundaries",
        (
            "external_context_policy",
            "public_memory_in_dm",
            "conversation_session_gap_minutes",
            "history_max_chars",
            "gemini_pdf_transport",
            "gemini_pdf_scope",
        ),
    ),
    (
        "channel_context",
        "Channel Context Budget · 채널 문맥 예산",
        ("공통 상한 안에서 답장 → 참조 원문 → 대상 사용자 조회 → 직접 대화 → 화자 관련 → 일반 채널 대화 순으로 선택합니다. "
         "각 유형은 별도 상한이며 비율 제한이나 강제 할당량이 아닙니다. 개인 대화 기록은 별개입니다."),
        tuple(key for key, spec in CHANNEL_CONTEXT_SETTINGS.items()
              if spec.recent_attr is not None and spec.recent_attr != "limit"),
    ),
    (
        "channel_collection",
        "Channel Context Collection · 후보 수집",
        "전달 예산과 별개로 최근 채널·답장·대상 사용자 기록의 후보 수집 범위를 조절합니다.",
        (*[key for key, spec in CHANNEL_CONTEXT_SETTINGS.items()
           if spec.recent_attr is None or spec.recent_attr == "limit"],
         "recent_context_window_minutes"),
    ),
    (
        "media",
        "Media Inputs",
        "Image transfer and on-demand historical media budgets",
        ("vision_max_image_mb", "vision_max_total_mb", "history_media_tool_enabled",
         "history_media_max_calls", "history_media_max_images", "history_media_max_audio_seconds",
         "history_media_max_total_mb", "history_media_timeout_seconds"),
    ),
    (
        "memory",
        "Memory & Retrieval",
        "Memory access, extraction, lore, and retrieval settings",
        (
            "rag_mode",
            "server_memory_read",
            "personal_memory_cross_scope",
            "personal_memory_read_mode",
            "community_lore",
            "memory_output_tokens",
            "memory_routing_smart_threshold",
            "summary_every",
            "structured_memory_every",
            "structured_memory_stale_after_seconds",
            "lore_max_items",
            "lore_max_chars",
        ),
    ),
    (
        "tools",
        "Search & Tools",
        "Web search and tool execution modes",
        (
            "chat_web_search",
            "web_search_backend",
            "url_context_backend",
            "web_tool_max_calls",
            "local_tool_max_rounds",
            "gemini_service_tier",
            "gemini_search_api_mode",
            "code_execution_backend",
        ),
    ),
    (
        "repair",
        "Output Repair",
        "Response post-processing and repair fallback",
        (
            "output_repair_mode",
            "output_repair_model",
            "output_repair_timeout_seconds",
        ),
    ),
    (
        "logging",
        "Interactions Logging",
        "Gemini interactions storage and per-call overrides",
        (
            "gemini_store_interactions",
            "gemini_store_answer_interactions",
            "gemini_store_memory_interactions",
            "gemini_store_output_repair_interactions",
            "gemini_store_knowledge_interactions",
            "gemini_store_classifier_interactions",
        ),
    ),
    (
        "environment",
        "Runtime Environment",
        "Timezone, locale, and default location",
        (
            "runtime_timezone",
            "runtime_locale",
            "runtime_default_location",
        ),
    ),
)


def _runtime_sections(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    grouped = {
        section_id: [] for section_id, _, _, _ in RUNTIME_CONFIG_SECTIONS
    }
    grouped["other"] = []
    categories = {
        key: section_id
        for section_id, _, _, keys in RUNTIME_CONFIG_SECTIONS
        for key in keys
    }
    for row in rows:
        grouped[categories.get(str(row["key"]), "other")].append(row)

    sections = [
        {
            "id": section_id,
            "title": title,
            "description": description,
            "rows": (
                sorted(grouped[section_id], key=lambda row: keys.index(str(row["key"])))
                if section_id in {"channel_context", "channel_collection"}
                else grouped[section_id]
            ),
        }
        for section_id, title, description, keys in RUNTIME_CONFIG_SECTIONS
        if grouped[section_id]
    ]
    if grouped["other"]:
        sections.append(
            {
                "id": "other",
                "title": "Other",
                "description": "Settings that have not yet been categorized",
                "rows": grouped["other"],
            }
        )
    return sections



def _collection_items(value: object, kind: str) -> list[str]:
    if kind == "prefixes" and isinstance(value, tuple):
        return [str(item) for item in value]
    if kind == "discord_ids" and isinstance(value, (set, frozenset)):
        return [str(item) for item in sorted(value)]
    return []


def _collection_meta(spec) -> dict[str, object]:
    if spec.kind == "prefixes":
        item_label = "Prefix"
        item_placeholder = "new prefix"
    elif spec.kind == "discord_ids":
        item_label = "Discord channel ID"
        item_placeholder = "new channel ID"
    else:
        return {}
    return {
        "item_label": item_label,
        "item_placeholder": item_placeholder,
        "max_items": int(spec.maximum or 0),
        "empty_allowed": bool(spec.empty_allowed),
        "ordered": spec.kind == "prefixes",
    }


def _scalar_editor_meta(spec) -> dict[str, object]:
    if spec.kind == "optional_bool":
        return {
            "editor_type": "select",
            "editor_choices": ("inherit", "off", "on"),
            "editor_required": True,
        }
    if spec.kind == "bool":
        return {
            "editor_type": "select",
            "editor_choices": ("off", "on"),
            "editor_required": True,
        }
    if spec.choices:
        return {
            "editor_type": "select",
            "editor_choices": spec.choices,
            "editor_required": True,
        }
    if spec.kind == "int":
        return {
            "editor_type": "number",
            "editor_min": spec.minimum,
            "editor_max": spec.maximum,
            "editor_step": "1",
            "editor_required": True,
        }
    if spec.kind == "float":
        return {
            "editor_type": "number",
            "editor_min": spec.minimum,
            "editor_max": spec.maximum,
            "editor_step": "any",
            "editor_required": True,
        }
    return {
        "editor_type": "text",
        "editor_maxlength": (
            int(spec.maximum)
            if spec.kind == "string" and spec.maximum is not None
            else None
        ),
        "editor_required": not spec.empty_allowed,
    }


def _runtime_help_meta(spec) -> dict[str, object]:
    type_labels = {
        "bool": "boolean",
        "optional_bool": "inherit / boolean",
        "int": "integer",
        "float": "number",
        "string": "string",
        "gemini_thinking_level": "enum",
        "prefixes": "ordered list",
        "discord_ids": "Discord ID set",
        "openrouter_request_options": "JSON object",
    }
    constraints: list[str] = []

    if spec.kind == "optional_bool":
        constraints.append("inherit / on / off")
    elif spec.kind == "bool":
        constraints.append("on / off")
    elif spec.choices:
        constraints.append("choices: " + " / ".join(spec.choices))

    if spec.kind in {"int", "float"}:
        if spec.minimum is not None and spec.maximum is not None:
            constraints.append(f"range: {spec.minimum}–{spec.maximum}")
        elif spec.minimum is not None:
            constraints.append(f"minimum: {spec.minimum}")
        elif spec.maximum is not None:
            constraints.append(f"maximum: {spec.maximum}")
    elif spec.kind == "string" and spec.maximum is not None:
        constraints.append(f"max {int(spec.maximum)} chars")
    elif spec.kind in COLLECTION_KINDS and spec.maximum is not None:
        constraints.append(f"max {int(spec.maximum)} items")

    if spec.empty_allowed and spec.kind == "string":
        constraints.append("none / null / off / - clears the value")
    elif spec.empty_allowed and spec.kind in COLLECTION_KINDS:
        constraints.append("may be empty")

    return {
        "help_description": spec.description,
        "help_type": type_labels.get(spec.kind, spec.kind),
        "help_constraints": tuple(constraints),
    }


def _runtime_rows(
    repository: AdminRepository, *, override_rows: list[dict[str, object]] | None = None
) -> list[dict[str, object]]:
    if override_rows is None:
        override_rows = repository.runtime_config_rows()
    overrides = {str(row["key"]): row for row in override_rows}
    startup = {
        str(row["key"]): row
        for row in repository.runtime_config_startup_rows()
    }
    rows: list[dict[str, object]] = []
    for key, spec in RUNTIME_SETTING_SPECS.items():
        stored = overrides.get(key)
        snapshot = startup.get(key)

        decoded_startup = None
        startup_value = None
        startup_edit_value = ""
        startup_error = ""
        if snapshot is not None:
            try:
                decoded_startup = decode_runtime_value(spec, str(snapshot["value"]))
                startup_value = format_runtime_value(decoded_startup)
                startup_edit_value = _runtime_edit_value(decoded_startup)
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                startup_error = type(exc).__name__

        decoded_override = None
        override_value = None
        override_edit_value = ""
        override_error = ""
        if stored is not None:
            try:
                decoded_override = decode_runtime_value(spec, str(stored["value"]))
                override_value = format_runtime_value(decoded_override)
                override_edit_value = _runtime_edit_value(decoded_override)
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                override_error = type(exc).__name__

        override_valid = stored is not None and not override_error
        startup_available = snapshot is not None and not startup_error
        effective_value = override_value if override_valid else startup_value
        effective_edit_value = (
            override_edit_value if override_valid else startup_edit_value
        )
        effective_decoded = decoded_override if override_valid else decoded_startup
        is_json = spec.kind == "openrouter_request_options"
        if is_json and not effective_edit_value:
            effective_edit_value = "{}"
        startup_from_file = is_json and startup.get(
            OPENROUTER_OPTIONS_FILE_SNAPSHOT_KEY, {}
        ).get("value") == "true"
        is_collection = spec.kind in COLLECTION_KINDS
        collection_items = (
            _collection_items(effective_decoded, spec.kind) if is_collection else []
        )
        startup_items = (
            _collection_items(decoded_startup, spec.kind) if is_collection else []
        )
        collection_meta = _collection_meta(spec) if is_collection else {}
        scalar_editor_meta = _scalar_editor_meta(spec) if not is_collection else {}
        preview_limit = 2
        rows.append(
            {
                "key": key,
                "env_name": spec.env_name,
                "label": (
                    CHANNEL_CONTEXT_SETTINGS[key].label if key in CHANNEL_CONTEXT_SETTINGS
                    else "채널 후보 시간 범위(분)" if key == "recent_context_window_minutes"
                    else ""
                ),
                "kind": spec.kind,
                "source": "db" if override_valid else "startup",
                **_runtime_help_meta(spec),
                "value": effective_value,
                "is_json": is_json,
                "json_count": len(effective_decoded) if isinstance(effective_decoded, dict) else 0,
                "startup_json_count": len(decoded_startup) if isinstance(decoded_startup, dict) else 0,
                "startup_edit_value": startup_edit_value,
                "startup_from_file": startup_from_file,
                "edit_value": effective_edit_value,
                "startup_value": startup_value,
                "startup_captured_at": (
                    snapshot.get("captured_at") if snapshot else None
                ),
                "startup_error": startup_error,
                "startup_available": startup_available,
                "has_override": stored is not None,
                "override_value": override_value,
                "override_error": override_error,
                "updated_at": stored.get("updated_at") if stored else None,
                "is_collection": is_collection,
                "collection_items": collection_items,
                "collection_preview": collection_items[:preview_limit],
                "collection_extra": max(0, len(collection_items) - preview_limit),
                "startup_items": startup_items,
                "startup_preview": startup_items[:preview_limit],
                "startup_extra": max(0, len(startup_items) - preview_limit),
                **collection_meta,
                **scalar_editor_meta,
            }
        )
    return rows


def build_router(
    repository: AdminRepository,
    writer: AdminCommandWriter,
    templates: Jinja2Templates,
) -> APIRouter:
    router = APIRouter()

    @router.get("/admin/runtime", response_class=HTMLResponse)
    def runtime_config(request: Request, queued: int | None = None):
        override_rows = repository.runtime_config_rows()
        return templates.TemplateResponse(
            request=request,
            name="admin_runtime.html",
            context={
                "sections": _runtime_sections(_runtime_rows(repository, override_rows=override_rows)),
                "override_count": len(override_rows),
                "actions": repository.admin_command_rows(
                    action_prefix="runtime.",
                    limit=30,
                ),
                "queued": queued,
            },
        )

    def command_response(request: Request, command_id: int):
        if request.headers.get("accept") == "application/json":
            return JSONResponse({"command_id": command_id}, status_code=202)
        return RedirectResponse(
            url=f"/admin/runtime?queued={command_id}", status_code=303,
        )

    @router.post("/admin/runtime/provider")
    async def set_runtime_provider(request: Request):
        form = await writer.form(request)
        payload = {key: form.get(key, "") for key in PROVIDER_ROUTE_KEYS}
        command_id, _ = writer.enqueue(
            request_id=form.get("_request_id", ""),
            action="runtime.provider",
            target="provider",
            payload=payload,
        )
        return command_response(request, command_id)

    @router.post("/admin/runtime/set")
    async def set_runtime_config(request: Request):
        form = await writer.form(request)
        key = form.get("key", "")
        if key not in RUNTIME_SETTING_SPECS or key == "provider":
            raise HTTPException(status_code=422, detail="unknown or grouped runtime setting")
        value = form.get("value", "")
        request_id = form.get("_request_id", "")
        command_id, _ = writer.enqueue(
            request_id=request_id,
            action="runtime.set",
            target=key,
            payload={"key": key, "value": value},
        )
        return command_response(request, command_id)

    @router.post("/admin/runtime/reset")
    async def reset_runtime_config(request: Request):
        form = await writer.form(request)
        key = form.get("key", "")
        if key not in RUNTIME_SETTING_SPECS:
            raise HTTPException(status_code=422, detail="unknown runtime setting")
        request_id = form.get("_request_id", "")
        command_id, _ = writer.enqueue(
            request_id=request_id,
            action="runtime.reset",
            target=key,
            payload={"key": key},
        )
        return command_response(request, command_id)

    @router.post("/admin/runtime/reset-all")
    async def reset_all_runtime_config(request: Request):
        form = await writer.form(request)
        if form.get("confirm") != "yes":
            raise HTTPException(status_code=422, detail="bulk reset confirmation required")
        command_id, _ = writer.enqueue(
            request_id=form.get("_request_id", ""),
            action="runtime.reset_all",
            target="all",
        )
        return command_response(request, command_id)

    return router
