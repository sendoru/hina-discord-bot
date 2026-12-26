"""Model-provider adapters for the bot runtime."""

import json
import logging
import mimetypes
from time import monotonic
from types import SimpleNamespace as NS
from urllib.parse import urlsplit

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI

from hina_bot.core.config import (
    GEMINI_SERVICE_TIERS,
    SUPPORTED_MODEL_PROVIDERS,
    validate_openrouter_request_options,
)

from .local_tools import HISTORY_MEDIA_TOOL_NAME, supports_history_media
from .openrouter_capabilities import (
    EndpointCatalog,
    bounded_model,
    continuation_preferences,
    modality_support,
    native_pdf_support,
    reject_model_router,
    request_requirements,
    validate_request,
)
from .openrouter_request import record_openrouter_options
from .pdf_transport import (
    InlinePDF,
    PreparedPDFReference,
    encode_reference,
    has_reference_parts,
    instruction_original,
    original_reference_messages,
    pdf_enabled,
    project_reference_transport,
)

GEMINI_INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
GEMINI_GENERATE_CONTENT_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
)
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
SUPPORTED_PROVIDERS = SUPPORTED_MODEL_PROVIDERS
GEMINI_SEARCH_API_MODES = frozenset({"auto", "interactions", "generate_content"})
SEARCH_CIRCUIT_FAILURES = 2
SEARCH_CIRCUIT_COOLDOWN_SECONDS = 300
log = logging.getLogger("hina")


def normalize_provider(value: str) -> str:
    provider = value.strip().lower()
    if provider not in SUPPORTED_PROVIDERS:
        allowed = ", ".join(sorted(SUPPORTED_PROVIDERS))
        raise ValueError(f"지원하지 않는 LLM provider입니다: {value!r} (지원: {allowed})")
    return provider


def _safe_error_text(value, limit: int = 300) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit]


class ProviderAPIError(RuntimeError):
    """Provider error with diagnostics that are safe to write to content-free logs."""

    def __init__(self, provider: str, status_code: int, *, code: str = "", message: str = ""):
        self.provider = provider
        self.status_code = status_code
        self.error_code = _safe_error_text(code, 100)
        self.error_message = _safe_error_text(message)
        diagnostic = f"{provider} HTTP {status_code}"
        if self.error_code:
            diagnostic += f" {self.error_code}"
        if self.error_message:
            diagnostic += f": {self.error_message}"
        self.safe_diagnostic = diagnostic
        super().__init__(diagnostic)


def _gemini_http_error(response: httpx.Response) -> ProviderAPIError:
    code = ""
    message = ""
    try:
        data = response.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            raw_code = error.get("status") or error.get("code")
            if raw_code is not None:
                code = str(raw_code)
            message = error.get("message") if isinstance(error.get("message"), str) else ""
    return ProviderAPIError("gemini", response.status_code, code=code, message=message)



def _gemini_interactions_tool_error(error: ProviderAPIError) -> bool:
    """Only retry API errors that explicitly concern Gemini tool support."""
    if error.status_code not in {400, 422, 500, 501, 503}:
        return False
    diagnostic = f"{error.error_code} {error.error_message}".lower()
    # A media/tool incompatibility is a malformed *input combination*, not a
    # search endpoint failure. Retrying via generateContent replays the same
    # incompatible payload and consumes latency without a chance of recovery.
    if ("mime type" in diagnostic or "mime_type" in diagnostic) and (
        "not supported for code execution" in diagnostic
    ):
        return False
    return any(term in diagnostic for term in (
        "google_search", "google search", "url_context", "url context",
        "code_execution", "code execution",
        "tool", "function call", "function_call", "requires_action",
    ))


def _gemini_has_tool_continuation(value) -> bool:
    """Never replay a request once client-managed tool work has begun."""
    return isinstance(value, list) and any(
        isinstance(item, dict)
        and item.get("type") in {"function_call", "function_call_output", "function_result"}
        for item in value
    )


def _gemini_image_block(image_url: str, resolution: str = ""):
    if image_url.startswith("data:") and ";base64," in image_url:
        header, data = image_url.split(",", 1)
        mime_type = header[5:].split(";", 1)[0]
        if not mime_type.startswith("image/") or not data:
            return None
        image = {"type": "image", "data": data, "mime_type": mime_type}
    else:
        mime_type = mimetypes.guess_type(urlsplit(image_url).path)[0] or "image/png"
        if not mime_type.startswith("image/"):
            mime_type = "image/png"
        image = {"type": "image", "uri": image_url, "mime_type": mime_type}

    if resolution in {"low", "medium", "high", "ultra_high"}:
        image["resolution"] = resolution
    return image


def _gemini_content(value):
    if isinstance(value, str):
        return [{"type": "text", "text": value}] if value else []
    if not isinstance(value, list):
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        return [{"type": "text", "text": text}]

    blocks = []
    for item in value:
        if isinstance(item, str):
            if item:
                blocks.append({"type": "text", "text": item})
            continue
        if isinstance(item, InlinePDF):
            blocks.append({"type": "document", "mime_type": "application/pdf", "data": item.data})
            continue
        if not isinstance(item, dict):
            continue
        block_type = item.get("type")
        if block_type in {"input_text", "text"}:
            text = item.get("text")
            if isinstance(text, str) and text:
                blocks.append({"type": "text", "text": text})
            continue
        if block_type == "input_audio":
            audio_url = item.get("audio_url")
            if isinstance(audio_url, str) and audio_url.startswith("data:audio/") and ";base64," in audio_url:
                header, data = audio_url.split(",", 1)
                mime_type = header[5:].split(";", 1)[0]
                if data:
                    block = {"type": "audio", "data": data, "mime_type": mime_type}
                    duration = item.get("_hina_audio_limit")
                    if type(duration) is int and 0 < duration <= 300:
                        block["processing"] = {"type": "static", "end_offset": f"{duration}s"}
                    blocks.append(block)
            continue
        if block_type == "input_video":
            video_url = item.get("video_url")
            prefix = "data:video/mp4;base64,"
            duration = item.get("_hina_video_limit")
            if (isinstance(video_url, str) and video_url.startswith(prefix)
                    and video_url[len(prefix):] and type(duration) is int and 0 < duration <= 30):
                blocks.append({"type": "video", "mime_type": "video/mp4",
                               "data": video_url[len(prefix):],
                               "processing": {"type": "static", "end_offset": f"{duration}s"}})
            continue
        if block_type == "input_image":
            image_url = item.get("image_url")
            if isinstance(image_url, str) and image_url:
                image = _gemini_image_block(
                    image_url,
                    str(item.get("resolution") or ""),
                )
                if image is not None:
                    blocks.append(image)
            continue
        text = item.get("text")
        if isinstance(text, str) and text:
            blocks.append({"type": "text", "text": text})
    return blocks


def _gemini_input(value):
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    steps = []
    function_names = {}
    for item in value:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type in {
            "thought",
            "model_output",
            "code_execution_call",
            "code_execution_result",
            "google_search_call",
            "google_search_result",
            "url_context_call",
            "url_context_result",
            "file_search_call",
            "file_search_result",
        }:
            steps.append(dict(item))
            continue
        if (
            item_type == "function_call"
            and item.get("id")
            and not item.get("call_id")
            and isinstance(item.get("arguments"), dict)
        ):
            call_id = str(item.get("id") or "")
            name = str(item.get("name") or "")
            if call_id and name:
                function_names[call_id] = name
                steps.append(dict(item))
            continue
        if item_type == "function_call":
            raw_arguments = item.get("arguments", {})
            if isinstance(raw_arguments, str):
                try:
                    raw_arguments = json.loads(raw_arguments)
                except ValueError:
                    raw_arguments = {}
            if not isinstance(raw_arguments, dict):
                raw_arguments = {}
            call_id = str(item.get("call_id") or item.get("id") or "")
            name = str(item.get("name") or "")
            if call_id and name:
                function_names[call_id] = name
                steps.append({
                    "type": "function_call",
                    "id": call_id,
                    "name": name,
                    "arguments": raw_arguments,
                })
            continue
        if item_type == "function_call_output":
            call_id = str(item.get("call_id") or "")
            if not call_id:
                continue
            output = item.get("output", "")
            if not isinstance(output, str):
                output = json.dumps(output, ensure_ascii=False, separators=(",", ":"))
            result = {
                "type": "function_result",
                "call_id": call_id,
                "result": [{"type": "text", "text": output},
                           *_gemini_content(item.get("_hina_media", []))],
            }
            name = item.get("name")
            if not isinstance(name, str) or not name:
                name = function_names.get(call_id, "")
            if name:
                result["name"] = name
            steps.append(result)
            continue

        role = item.get("role", "user")
        content = _gemini_content(item.get("content", ""))
        if not content:
            continue
        step_type = "model_output" if role == "assistant" else "user_input"
        steps.append({"type": step_type, "content": content})
    return steps



def _gemini_generate_content_parts(value):
    parts = []
    for block in _gemini_content(value):
        block_type = block.get("type")
        if block_type == "text":
            parts.append({"text": block["text"]})
            continue
        if block_type not in {"image", "audio", "document", "video"}:
            continue
        mime_type = block.get("mime_type") or ("audio/ogg" if block_type == "audio" else "image/png")
        if block.get("data"):
            part = {
                "inline_data": {
                    "mime_type": mime_type,
                    "data": block["data"],
                }
            }
            if block_type == "video":
                part["videoMetadata"] = {"endOffset": block["processing"]["end_offset"]}
            parts.append(part)
        elif block.get("uri"):
            parts.append({
                "file_data": {
                    "mime_type": mime_type,
                    "file_uri": block["uri"],
                }
            })
    return parts


def _gemini_generate_content_contents(value):
    if isinstance(value, str):
        return [{"role": "user", "parts": [{"text": value}]}]
    if not isinstance(value, list):
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        return [{"role": "user", "parts": [{"text": text}]}]

    contents = []
    function_names = {}

    def append(role: str, parts: list[dict]):
        if not parts:
            return
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": parts})

    for item in value:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "function_call":
            raw_arguments = item.get("arguments", {})
            if isinstance(raw_arguments, str):
                try:
                    raw_arguments = json.loads(raw_arguments)
                except ValueError:
                    raw_arguments = {}
            if not isinstance(raw_arguments, dict):
                raw_arguments = {}
            call_id = str(item.get("call_id") or item.get("id") or "")
            name = str(item.get("name") or "")
            if call_id and name:
                function_names[call_id] = name
                append("model", [{
                    "functionCall": {
                        "id": call_id,
                        "name": name,
                        "args": raw_arguments,
                    }
                }])
            continue
        if item_type == "function_call_output":
            call_id = str(item.get("call_id") or "")
            name = str(item.get("name") or function_names.get(call_id) or "")
            if not call_id or not name:
                continue
            output = item.get("output", "")
            if isinstance(output, str):
                try:
                    response = json.loads(output)
                except ValueError:
                    response = {"output": output}
            elif isinstance(output, dict):
                response = output
            else:
                response = {"output": output}
            if not isinstance(response, dict):
                response = {"output": response}
            append("user", [{
                "functionResponse": {
                    "id": call_id,
                    "name": name,
                    "response": response,
                }
            }])
            continue

        role = "model" if item.get("role") == "assistant" else "user"
        append(role, _gemini_generate_content_parts(item.get("content", "")))

    return contents


def _gemini_generate_content_schema(value):
    """Translate JSON Schema to the subset accepted by generateContent tools."""
    if isinstance(value, dict):
        return {
            key: _gemini_generate_content_schema(item)
            for key, item in value.items()
            if key != "additionalProperties"
        }
    if isinstance(value, list):
        return [_gemini_generate_content_schema(item) for item in value]
    return value


def _gemini_dict_field(value: dict, *names: str, default=None):
    for name in names:
        if name in value:
            return value[name]
    return default


def _gemini_grounding_citations(metadata: dict) -> list[tuple[str, str]]:
    citations = []
    seen_urls = set()
    chunks = _gemini_dict_field(
        metadata,
        "groundingChunks",
        "grounding_chunks",
        default=[],
    ) or []
    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        web = chunk.get("web")
        if not isinstance(web, dict):
            continue
        url = web.get("uri") or web.get("url")
        if not isinstance(url, str) or not url or url in seen_urls:
            continue
        seen_urls.add(url)
        title = web.get("title") if isinstance(web.get("title"), str) else ""
        citations.append((url, title))
    return citations


def _gemini_url_context_statuses(rows) -> list[str]:
    """Extract bounded retrieval statuses, never URL/content, for telemetry."""
    if isinstance(rows, dict):
        rows = _gemini_dict_field(
            rows, "urlMetadata", "url_metadata", "urlsMetadata",
            "urls_metadata", "result", default=[],
        )
    if not isinstance(rows, list):
        return []
    statuses = []
    for item in rows[:20]:
        if not isinstance(item, dict):
            continue
        status = str(_gemini_dict_field(
            item, "status", "urlRetrievalStatus", "url_retrieval_status", default="",
        )).lower()
        if not status:
            status = "unknown"
        elif "paywall" in status:
            status = "paywall"
        elif "unsafe" in status:
            status = "unsafe"
        elif status.endswith("success"):
            status = "success"
        elif status.endswith("error"):
            status = "error"
        else:
            status = "unknown"
        statuses.append(status)
    return statuses


def _gemini_modality_counts(value):
    if not isinstance(value, list):
        return None
    counts = {}
    for entry in value:
        if not isinstance(entry, dict):
            continue
        modality = str(entry.get("modality") or entry.get("type") or "").lower()
        count = entry.get("tokenCount", entry.get("token_count", entry.get("tokens")))
        if modality in {"text", "image", "audio", "video", "document", "pdf"} and type(count) is int and count >= 0:
            counts[modality] = counts.get(modality, 0) + count
    return counts or None


def _gemini_modality_usage(usage):
    if not isinstance(usage, dict):
        return {}
    fields = {}
    for name, keys in {
        "input": ("promptTokensDetails", "prompt_tokens_details", "input_tokens_details"),
        "cached": ("cacheTokensDetails", "cache_tokens_details", "cached_tokens_details"),
        "output": ("candidatesTokensDetails", "candidates_tokens_details", "output_tokens_details"),
    }.items():
        for key in keys:
            counts = _gemini_modality_counts(usage.get(key))
            if counts is not None:
                fields[name] = counts
                break
    return fields


def _gemini_generate_content_output(data: dict):
    candidates = data.get("candidates") or []
    candidate = candidates[0] if candidates and isinstance(candidates[0], dict) else {}
    content = candidate.get("content") if isinstance(candidate.get("content"), dict) else {}
    parts = content.get("parts") or []
    metadata = _gemini_dict_field(
        candidate,
        "groundingMetadata",
        "grounding_metadata",
        default={},
    )
    if not isinstance(metadata, dict):
        metadata = {}

    output = []
    final_text_pieces = []
    last_text_part = None
    web_search_calls = 0
    url_context_calls = 0
    url_context_statuses = []
    last_code_id = ""
    tool_evidence = []

    for index, part in enumerate(parts):
        if not isinstance(part, dict) or part.get("thought") is True:
            continue

        tool_call = _gemini_dict_field(part, "toolCall", "tool_call")
        if isinstance(tool_call, dict):
            tool_type = str(
                _gemini_dict_field(tool_call, "toolType", "tool_type", default="")
            )
            if tool_type.startswith("GOOGLE_SEARCH"):
                output.append(NS(type="web_search_call"))
                web_search_calls += 1
            elif tool_type.startswith("URL_CONTEXT"):
                output.append(NS(type="url_context_call"))
                url_context_calls += 1
            final_text_pieces = []
            last_text_part = None
            continue

        tool_response = _gemini_dict_field(part, "toolResponse", "tool_response")
        if isinstance(tool_response, dict):
            tool_evidence.append({
                "name": _gemini_dict_field(tool_response, "toolType", "tool_type"),
                "result": _gemini_dict_field(tool_response, "result", "response"),
            })
            if str(_gemini_dict_field(tool_response, "toolType", "tool_type", default="")).startswith("URL_CONTEXT"):
                url_context_statuses.extend(_gemini_url_context_statuses(
                    _gemini_dict_field(tool_response, "result", "response", default=[])
                ))
            final_text_pieces = []
            last_text_part = None
            continue

        executable = _gemini_dict_field(part, "executableCode", "executable_code")
        if isinstance(executable, dict):
            code_id = str(executable.get("id") or f"code_{index}")
            last_code_id = code_id
            output.append(NS(
                type="code_execution_call",
                id=code_id,
                arguments={
                    "code": executable.get("code") or "",
                    "language": executable.get("language") or "",
                },
            ))
            final_text_pieces = []
            last_text_part = None
            continue

        code_result = _gemini_dict_field(
            part,
            "codeExecutionResult",
            "code_execution_result",
        )
        if isinstance(code_result, dict):
            tool_evidence.append({"name": "code_execution", "result": code_result})
            outcome = str(code_result.get("outcome") or "")
            call_id = str(code_result.get("id") or last_code_id)
            output.append(NS(
                type="code_execution_result",
                call_id=call_id,
                result=code_result.get("output") or "",
                is_error=outcome != "OUTCOME_OK",
            ))
            final_text_pieces = []
            last_text_part = None
            continue

        function_call = _gemini_dict_field(part, "functionCall", "function_call")
        if isinstance(function_call, dict):
            call_id = str(function_call.get("id") or "")
            name = str(function_call.get("name") or "")
            if call_id and name:
                output.append(NS(
                    type="function_call",
                    id=call_id,
                    call_id=call_id,
                    name=name,
                    arguments=json.dumps(
                        function_call.get("args") or {},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                ))
            final_text_pieces = []
            last_text_part = None
            continue

        text = part.get("text")
        if not isinstance(text, str) or not text:
            continue
        normalized_part = NS(type="output_text", text=text, annotations=[])
        output.append(NS(type="message", content=[normalized_part]))
        final_text_pieces.append(text)
        last_text_part = normalized_part

    queries = _gemini_dict_field(
        metadata,
        "webSearchQueries",
        "web_search_queries",
        default=[],
    ) or []
    citations = _gemini_grounding_citations(metadata)
    url_context_metadata = _gemini_dict_field(
        candidate, "urlContextMetadata", "url_context_metadata", default={},
    )
    if not url_context_statuses:
        url_context_statuses = _gemini_url_context_statuses(url_context_metadata)
    if url_context_calls == 0 and url_context_statuses:
        url_context_calls = 1
        output.insert(0, NS(type="url_context_call"))
    if web_search_calls == 0 and (queries or citations):
        output.insert(0, NS(type="web_search_call"))
        web_search_calls = 1

    if last_text_part is not None and citations:
        for url, title in citations:
            suffix = f" ({_citation_label(url)})"
            start = len(last_text_part.text)
            last_text_part.text += suffix
            last_text_part.annotations.append(NS(
                type="url_citation",
                start_index=start,
                end_index=len(last_text_part.text),
                url=url,
                title=title,
            ))
        if final_text_pieces:
            final_text_pieces[-1] = last_text_part.text

    usage_data = _gemini_dict_field(
        data,
        "usageMetadata",
        "usage_metadata",
        default={},
    )
    if not isinstance(usage_data, dict):
        usage_data = {}
    usage = NS(
        input_tokens=_gemini_dict_field(
            usage_data,
            "promptTokenCount",
            "prompt_token_count",
        ),
        output_tokens=_gemini_dict_field(
            usage_data,
            "candidatesTokenCount",
            "candidates_token_count",
        ),
        total_tokens=_gemini_dict_field(
            usage_data,
            "totalTokenCount",
            "total_token_count",
        ),
        input_tokens_details=NS(cached_tokens=_gemini_dict_field(
            usage_data,
            "cachedContentTokenCount",
            "cached_content_token_count",
        )),
        output_tokens_details=NS(reasoning_tokens=_gemini_dict_field(
            usage_data,
            "thoughtsTokenCount",
            "thoughts_token_count",
        )),
    )

    finish_reason = str(
        _gemini_dict_field(candidate, "finishReason", "finish_reason", default="")
    )
    completed = bool(candidate) and finish_reason in {
        "",
        "STOP",
        "FINISH_REASON_UNSPECIFIED",
    }
    response = NS(
        status="completed" if completed else "incomplete",
        model=_gemini_dict_field(data, "modelVersion", "model_version"),
        output_text="".join(final_text_pieces),
        output=output,
        usage=usage,
    )
    response._hina_modality_tokens = _gemini_modality_usage(usage_data)
    response._hina_web_search_calls = web_search_calls
    response._hina_url_context_calls = url_context_calls
    response._hina_url_context_statuses = tuple(url_context_statuses)
    response._hina_tool_evidence = tuple(tool_evidence)
    response._hina_error_codes = (
        [] if completed or not finish_reason else [finish_reason]
    )
    return response



def _citation_label(url: str) -> str:
    parsed = urlsplit(url)
    host = parsed.netloc.removeprefix("www.")
    path = parsed.path.rstrip("/")
    return (host + path) if host else url


def _gemini_output(data: dict):
    output = []
    final_text_pieces = []
    previous_step_was_model_output = False
    web_search_calls = 0
    url_context_calls = 0
    url_context_statuses = []

    for step in data.get("steps") or []:
        step_type = step.get("type")
        if step_type != "model_output":
            previous_step_was_model_output = False
        if step_type == "google_search_call":
            output.append(NS(type="web_search_call"))
            web_search_calls += 1
            continue
        if step_type == "url_context_call":
            output.append(NS(type="url_context_call"))
            url_context_calls += 1
            continue
        if step_type == "url_context_result":
            url_context_statuses.extend(_gemini_url_context_statuses(step.get("result")))
            continue
        if step_type == "function_call":
            call_id = str(step.get("id") or "")
            name = str(step.get("name") or "")
            if call_id and name:
                output.append(NS(
                    type="function_call",
                    id=call_id,
                    call_id=call_id,
                    name=name,
                    arguments=json.dumps(
                        step.get("arguments") or {},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                ))
            continue
        if step_type == "code_execution_call":
            output.append(NS(
                type="code_execution_call",
                id=str(step.get("id") or ""),
                arguments=step.get("arguments") or {},
            ))
            continue
        if step_type == "code_execution_result":
            output.append(NS(
                type="code_execution_result",
                call_id=str(step.get("call_id") or ""),
                result=step.get("result") or "",
                is_error=bool(step.get("is_error", False)),
            ))
            continue
        if step_type != "model_output":
            continue

        if not previous_step_was_model_output:
            final_text_pieces = []
        previous_step_was_model_output = True

        parts = []
        for block in step.get("content") or []:
            if block.get("type") != "text":
                continue
            text = block.get("text") or ""
            annotations = []
            seen_urls = set()
            for annotation in block.get("annotations") or []:
                if annotation.get("type") != "url_citation":
                    continue
                url = annotation.get("url")
                if not isinstance(url, str) or not url or url in seen_urls:
                    continue
                seen_urls.add(url)
                suffix = f" ({_citation_label(url)})"
                start = len(text)
                text += suffix
                annotations.append(NS(
                    type="url_citation",
                    start_index=start,
                    end_index=len(text),
                    url=url,
                    title=annotation.get("title") or "",
                ))
            final_text_pieces.append(text)
            parts.append(NS(type="output_text", text=text, annotations=annotations))
        if parts:
            output.append(NS(type="message", content=parts))

    usage_data = data.get("usage") or {}
    usage = NS(
        input_tokens=usage_data.get("total_input_tokens"),
        output_tokens=usage_data.get("total_output_tokens"),
        total_tokens=usage_data.get("total_tokens"),
        input_tokens_details=NS(cached_tokens=usage_data.get("total_cached_tokens")),
        output_tokens_details=NS(reasoning_tokens=usage_data.get("total_thought_tokens")),
    )
    response = NS(
        status=data.get("status", "completed"),
        output_text="".join(final_text_pieces),
        output=output,
        usage=usage,
    )
    response._hina_modality_tokens = _gemini_modality_usage(usage_data)
    response._hina_web_search_calls = web_search_calls
    response._hina_url_context_calls = url_context_calls
    response._hina_url_context_statuses = tuple(url_context_statuses)
    # Only completed provider-managed result steps, never thoughts or calls.
    response._hina_tool_evidence = tuple(
        {"name": step["type"], "result": step.get("result"), "is_error": step.get("is_error", False)}
        for step in data.get("steps") or ()
        if isinstance(step, dict) and step.get("type") in {
            "google_search_result", "url_context_result", "code_execution_result", "file_search_result",
        }
    )
    response._hina_error_codes = [
        error.get("code") for error in data.get("errors") or []
        if isinstance(error, dict) and isinstance(error.get("code"), str)
    ]
    if response.status == "requires_action" and not any(
        item.type == "function_call" for item in output
    ):
        # Server-managed tools should complete without client-side action.
        # Surface a distinct failure code if that old provider regression returns.
        response._hina_error_codes.append("unexpected_requires_action")
    return response


class _GeminiResponses:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        thinking_level: str = "low",
        settings=None,
    ):
        self.http = http
        self.thinking_level = thinking_level
        self.settings = settings
        self._search_failures = 0
        self._search_circuit_until = 0.0

    async def _reference_transport(self, payload, kwargs, field, convert):
        domain = kwargs.get("_hina_operation_reference", "answer")
        if not pdf_enabled(self.settings, domain):
            return []
        code_execution = any(
            tool.get("type") == "code_execution" or "code_execution" in tool
            for tool in payload.get("tools", ())
        )
        instructions = payload.get("system_instruction", "")
        if isinstance(instructions, dict):
            instructions = instructions["parts"][0]["text"]
        projection = await project_reference_transport(
            kwargs.get("input"), instructions if isinstance(instructions, str) else "",
            operation_reference=kwargs.get("_hina_operation_reference"),
            native_reason="code_execution_incompatible" if code_execution else "",
            encoder=encode_reference,
        )
        if projection.has_pdf:
            candidate = {**payload, field: convert(projection.messages)}
            if projection.instructions is not None and projection.instructions != instructions:
                candidate["system_instruction"] = (
                    {"parts": [{"text": projection.instructions}]} if field == "contents"
                    else projection.instructions
                )
            if projection.accept_wire(candidate):
                payload.update(candidate)
        return projection.observations

    async def _generate_content(
        self,
        *,
        web_tools: list[dict],
        function_tools: list[dict],
        code_execution_tools: list[dict],
        url_context_tools: list[dict],
        **kwargs,
    ):
        # Historical native result blocks are deliberately scoped to the
        # Interactions API. Do not advertise this tool after a search fallback.
        if kwargs.get("_hina_history_media"):
            raise ValueError("Historical media continuation requires Gemini Interactions")
        function_tools = [tool for tool in function_tools
                          if tool.get("name") != HISTORY_MEDIA_TOOL_NAME]
        model = str(kwargs["model"]).removeprefix("models/")
        thinking_level = kwargs.get("thinking_level", self.thinking_level)
        if thinking_level not in {"minimal", "low", "medium", "high"}:
            raise ValueError("Gemini thinking_level 값이 잘못되었습니다.")

        instructions = kwargs.get("instructions") or ""
        if web_tools and kwargs.get("tool_choice") == "required":
            guidance = (
                "이 요청은 외부 확인이 필수입니다. Google Search를 사용해 필요한 사실을 "
                "확인한 뒤, 충분한 근거를 얻으면 검색을 반복하지 말고 최종 답변을 작성하세요."
            )
            instructions = (instructions + "\n\n" + guidance).strip()

        payload = {
            "contents": _gemini_generate_content_contents(kwargs.get("input", "")),
            "store": bool(kwargs.get("store", False)),
            "generationConfig": {
                "thinkingConfig": {"thinkingLevel": thinking_level},
            },
        }
        if instructions:
            payload["system_instruction"] = {
                "parts": [{"text": instructions}],
            }

        max_output_tokens = kwargs.get("max_output_tokens")
        if isinstance(max_output_tokens, int):
            payload["generationConfig"]["maxOutputTokens"] = max_output_tokens

        payload_tools = []
        if web_tools:
            payload_tools.append({"google_search": {}})
        if url_context_tools:
            payload_tools.append({"url_context": {}})
        if function_tools:
            payload_tools.append({
                "function_declarations": [{
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "parameters": _gemini_generate_content_schema(
                        tool.get("parameters")
                        or {"type": "object", "properties": {}}
                    ),
                } for tool in function_tools]
            })
        if code_execution_tools:
            payload_tools.append({"code_execution": {}})
        if payload_tools:
            payload["tools"] = payload_tools

        if kwargs.get("tool_choice") == "none":
            payload["toolConfig"] = {"functionCallingConfig": {"mode": "NONE"}}
        elif (web_tools or url_context_tools) and function_tools:
            payload["toolConfig"] = {
                "includeServerSideToolInvocations": True,
                "functionCallingConfig": {"mode": "VALIDATED"},
            }

        if kwargs.get("service_tier") == "flex":
            payload["service_tier"] = "flex"
        url = GEMINI_GENERATE_CONTENT_URL.format(model=model)
        metrics = await self._reference_transport(payload, kwargs, "contents", _gemini_generate_content_contents)
        response = await self.http.post(url, json=payload)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            error = (ProviderAPIError("gemini", response.status_code, code="document_request_failed")
                     if any(item["transport"] == "pdf" for item in metrics)
                     else _gemini_http_error(response))
            error.gemini_api = "generate_content"
            error.reference_transport = metrics
            log.warning("Provider request failed (%s)", error.safe_diagnostic)
            raise error from exc
        normalized = _gemini_generate_content_output(response.json())
        normalized._hina_gemini_api = "generate_content"
        normalized._hina_reference_transport = metrics
        return normalized

    async def _interaction(
        self,
        *,
        web_tools: list[dict],
        function_tools: list[dict],
        code_execution_tools: list[dict],
        url_context_tools: list[dict],
        **kwargs,
    ):
        payload = {
            "model": kwargs["model"],
            "input": _gemini_input(kwargs.get("input", "")),
            "store": bool(kwargs.get("store", False)),
        }
        previous_interaction_id = kwargs.get("previous_interaction_id")
        if previous_interaction_id:
            payload["previous_interaction_id"] = str(previous_interaction_id)
        instructions = kwargs.get("instructions") or ""
        if web_tools and kwargs.get("tool_choice") == "required":
            # Forcing tool_choice=any can loop on server-side tools. Ask for search
            # in the instructions instead; the API executes Google Search itself.
            guidance = (
                "이 요청은 외부 확인이 필수입니다. Google Search를 사용해 필요한 사실을 "
                "확인한 뒤, 충분한 근거를 얻으면 검색을 반복하지 말고 최종 답변을 작성하세요."
            )
            instructions = (instructions + "\n\n" + guidance).strip()
        if instructions:
            payload["system_instruction"] = instructions

        thinking_level = kwargs.get("thinking_level", self.thinking_level)
        if thinking_level not in {"minimal", "low", "medium", "high"}:
            raise ValueError("Gemini thinking_level 값이 잘못되었습니다.")
        generation_config = {"thinking_level": thinking_level}
        if kwargs.get("tool_choice") == "none":
            generation_config["tool_choice"] = "none"
        max_output_tokens = kwargs.get("max_output_tokens")
        if isinstance(max_output_tokens, int):
            generation_config["max_output_tokens"] = max_output_tokens

        payload_tools = []
        if web_tools:
            payload_tools.append({"type": "google_search"})
        if url_context_tools:
            payload_tools.append({"type": "url_context"})
        for tool in function_tools:
            payload_tools.append({
                "type": "function",
                "name": tool["name"],
                "description": tool.get("description", ""),
                "parameters": (
                    tool.get("parameters")
                    or {"type": "object", "properties": {}}
                ),
            })
        if code_execution_tools:
            payload_tools.append({"type": "code_execution"})
        if payload_tools:
            payload["tools"] = payload_tools

        if kwargs.get("service_tier") == "flex":
            payload["service_tier"] = "flex"
        payload["generation_config"] = generation_config
        metrics = await self._reference_transport(payload, kwargs, "input", _gemini_input)
        response = await self.http.post(GEMINI_INTERACTIONS_URL, json=payload)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            error = (ProviderAPIError("gemini", response.status_code, code="document_request_failed")
                     if any(item["transport"] == "pdf" for item in metrics)
                     else ProviderAPIError("gemini", response.status_code, code="history_media_request_failed")
                     if kwargs.get("_hina_history_media")
                     else _gemini_http_error(response))
            error.gemini_api = "interactions"
            error.reference_transport = metrics
            log.warning("Provider request failed (%s)", error.safe_diagnostic)
            raise error from exc
        data = response.json()
        normalized = _gemini_output(data)
        normalized._hina_gemini_api = "interactions"
        normalized._hina_reference_transport = metrics
        # Only the initial stored interaction may authorize moving prompt components
        # out of subsequent native system text; rejected/full-fallback calls cannot.
        if any(o["transport"] == "pdf" for o in metrics):
            moved_labels = {o["section"] for o in metrics if o["transport"] == "pdf"}
            normalized._hina_pdf_moved_sources = tuple(
                instruction.source
                for message in kwargs.get("input", ()) if isinstance(message, dict)
                and isinstance(message.get("content"), list)
                for part in message["content"]
                if isinstance(part, PreparedPDFReference)
                and (instruction := instruction_original(part)) is not None
                and instruction.section in moved_labels
            )
        normalized._hina_interaction_id = (
            str(data.get("id") or "") if payload["store"] else ""
        )
        normalized._hina_interaction_steps = tuple(
            dict(step)
            for step in (data.get("steps") or ())
            if isinstance(step, dict)
        )
        return normalized

    def _search_failure(self, reason: str) -> None:
        self._search_failures += 1
        if self._search_failures >= SEARCH_CIRCUIT_FAILURES:
            self._search_circuit_until = monotonic() + SEARCH_CIRCUIT_COOLDOWN_SECONDS
            log.warning("Gemini search API circuit opened (%s)", reason)
        else:
            log.warning("Gemini Interactions search fallback (%s)", reason)

    def _circuit_open(self) -> bool:
        if not self._search_circuit_until:
            return False
        if monotonic() < self._search_circuit_until:
            return True
        self._search_circuit_until = 0.0
        self._search_failures = 0
        return False

    async def create(self, **kwargs):
        tools = list(kwargs.get("tools") or [])
        unknown_tools = [
            tool for tool in tools
            if tool.get("type") not in {"web_search", "url_context", "function", "code_execution"}
        ]
        if unknown_tools:
            raise ValueError("Gemini provider가 지원하지 않는 tool type입니다.")

        web_tools = [tool for tool in tools if tool.get("type") == "web_search"]
        url_context_tools = [tool for tool in tools if tool.get("type") == "url_context"]
        function_tools = [tool for tool in tools if tool.get("type") == "function"]
        if not supports_history_media("gemini", kwargs.get("model", "")):
            function_tools = [tool for tool in function_tools
                              if tool.get("name") != HISTORY_MEDIA_TOOL_NAME]
        code_execution_tools = [
            tool for tool in tools if tool.get("type") == "code_execution"
        ]
        tool_kwargs = {
            "web_tools": web_tools,
            "url_context_tools": url_context_tools,
            "function_tools": function_tools,
            "code_execution_tools": code_execution_tools,
            **kwargs,
        }

        if kwargs.get("service_tier", "standard") not in GEMINI_SERVICE_TIERS:
            raise ValueError("GEMINI_SERVICE_TIER가 잘못되었습니다.")

        # Callers resolve domain overrides; bare requests inherit the global default.
        tool_kwargs.setdefault(
            "store", bool(getattr(self.settings, "gemini_store_interactions", False))
        )

        mode = getattr(self.settings, "gemini_search_api_mode", "auto")
        if mode not in GEMINI_SEARCH_API_MODES:
            raise ValueError("GEMINI_SEARCH_API_MODE가 잘못되었습니다.")
        pinned_api = kwargs.get("_hina_gemini_api")
        previous_id = kwargs.get("previous_interaction_id")
        continuing = bool(pinned_api or previous_id or _gemini_has_tool_continuation(
            kwargs.get("input")
        ))
        if previous_id:
            selected_api = "interactions"
        elif pinned_api in {"interactions", "generate_content"}:
            selected_api = pinned_api
        elif not web_tools:
            selected_api = "interactions"
        elif mode == "generate_content" or (mode == "auto" and self._circuit_open()):
            selected_api = "generate_content"
        else:
            selected_api = "interactions"

        if selected_api == "generate_content":
            return await self._generate_content(**tool_kwargs)

        # A retried continuation can duplicate already-executed local actions.
        can_fallback = mode == "auto" and bool(web_tools or url_context_tools) and not continuing
        try:
            response = await self._interaction(**tool_kwargs)
        except ProviderAPIError as exc:
            if can_fallback and _gemini_interactions_tool_error(exc):
                self._search_failure("tool_http_error")
                response = await self._generate_content(**tool_kwargs)
                response._hina_gemini_http_attempts = 2
                return response
            raise

        broken_builtin = (
            response.status == "requires_action"
            and "unexpected_requires_action" in response._hina_error_codes
        )
        if broken_builtin and can_fallback:
            self._search_failure("unexpected_requires_action")
            response = await self._generate_content(**tool_kwargs)
            response._hina_gemini_http_attempts = 2
            return response
        if (web_tools or url_context_tools) and not broken_builtin and response.status in {"completed", "requires_action"}:
            self._search_failures = 0
        return response


class GeminiClient:
    provider_name = "gemini"

    def __init__(
        self,
        credential: str,
        *,
        timeout: float = 45,
        thinking_level: str = "low",
        settings=None,
    ):
        self._http = httpx.AsyncClient(
            timeout=timeout,
            headers={"x-goog-api-key": credential, "Content-Type": "application/json"},
        )
        self.responses = _GeminiResponses(
            self._http,
            thinking_level=thinking_level,
            settings=settings,
        )

    async def close(self):
        await self._http.aclose()


def _openrouter_pdf_input(messages):
    """Serialize only the locally generated document, preserving the replay envelope."""
    result = []
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            result.append(message)
            continue
        parts = [
            {"type": "input_file", "filename": "context.pdf",
             "file_data": "data:application/pdf;base64," + part.data}
            if isinstance(part, InlinePDF) else part
            for part in content
        ]
        result.append({**message, "content": parts})
    return result


class _OpenRouterResponses:
    def __init__(self, responses, settings=None, catalog=None):
        self._catalog = catalog
        self._responses = responses
        self._settings = settings

    async def media_support(self, model):
        reject_model_router(model)
        data = await bounded_model(self._catalog, model)
        return {kind: modality_support(data, kind) for kind in ("image", "audio")}

    async def native_pdf_support(self, model):
        return await native_pdf_support(self._catalog, model)

    async def create(self, **kwargs):
        request = dict(kwargs)
        reject_model_router(request.get("model"))
        options = dict(getattr(self._settings, "openrouter_request_options", {}))
        validate_openrouter_request_options(options)
        selected = request.pop("_hina_openrouter_selected_provider", None)
        preserve_output = request.pop("_hina_openrouter_preserve_output", False)
        operation_reference = request.pop("_hina_operation_reference", None)
        request.pop("_hina_vision_policy_prepared", None)
        if preserve_output or request.get("tools") or "structured_outputs" in request_requirements(request):
            # Global stop strings can truncate tool calls and required output.
            options.pop("stop", None)
        # SDK extra_body overlays the SDK parameters on the wire. Caller-owned
        # additions (currently answer affinity) take precedence over settings.
        extra_body = {**options, **(request.pop("extra_body", None) or {})}
        effective = {**request, **extra_body}
        preferences = dict(effective.get("provider") or {})
        if selected:
            preferences = await continuation_preferences(
                self._catalog, request.get("model"), preferences, selected,
            )
        if request_requirements(effective):
            # Do not permit the router to silently drop reasoning, schema or function tools.
            preferences["require_parameters"] = True
        if self._catalog is not None:
            await validate_request(self._catalog, effective, preferences)
        if preferences:
            extra_body["provider"] = preferences
        if extra_body:
            request["extra_body"] = extra_body
        tools = list(request.get("tools") or [])
        unknown_tools = [
            tool for tool in tools
            if tool.get("type") not in {"web_search", "function"}
        ]
        if unknown_tools:
            raise ValueError("OpenRouter provider가 지원하지 않는 tool type입니다.")

        if tools:
            wire_tools = []
            for tool in tools:
                if tool["type"] == "function":
                    wire_tools.append(tool)
                    continue
                parameters = {"max_results": 3, "max_uses": 1}
                if tool.get("search_context_size"):
                    parameters["search_context_size"] = tool["search_context_size"]
                wire_tools.append({"type": "openrouter:web_search", "parameters": parameters})
            request["tools"] = wire_tools
            if request.get("tool_choice") == "required" and any(
                tool["type"] == "openrouter:web_search" for tool in wire_tools
            ) and len(wire_tools) > 1:
                request["tool_choice"] = {
                    "type": "allowed_tools", "mode": "required",
                    "tools": [{"type": "openrouter:web_search"}],
                }
        messages = request.get("input")
        marked_references = has_reference_parts(messages)
        metrics = []
        if (pdf_enabled(self._settings, operation_reference or "answer")
                and (operation_reference or marked_references)):
            support = await self.native_pdf_support(request.get("model"))
            reason = "" if support is True else (
                "native_pdf_unsupported" if support is False else "native_pdf_unknown"
            )
            projection = await project_reference_transport(
                messages, request.get("instructions") or "",
                operation_reference=operation_reference, native_reason=reason,
                encoder=encode_reference,
            )
            metrics = projection.observations
            if projection.has_pdf:
                candidate = {**request, "input": _openrouter_pdf_input(projection.messages)}
                if projection.instructions is not None and projection.instructions != (request.get("instructions") or ""):
                    candidate["instructions"] = projection.instructions
                native_extra = {**extra_body, "plugins": [
                    {"id": "file-parser", "pdf": {"engine": "native"}},
                ]}
                # Check the merged wire body, not the SDK's extra_body wrapper.
                wire = {key: value for key, value in candidate.items() if key != "extra_body"}
                if projection.accept_wire({**wire, **native_extra}):
                    extra_body = native_extra
                    request = {**candidate, "extra_body": extra_body}
        if not any(item["transport"] == "pdf" for item in metrics) and marked_references:
            request["input"] = original_reference_messages(messages)
        record_openrouter_options({**request, **extra_body}, options.keys())
        try:
            response = await self._responses.create(**request)
        except (APITimeoutError, APIConnectionError, APIStatusError) as exc:
            if isinstance(exc, APITimeoutError):
                error = ProviderAPIError("openrouter", 408, code="timeout")
            elif isinstance(exc, APIConnectionError):
                error = ProviderAPIError("openrouter", 502, code="connection_error")
            else:
                error = ProviderAPIError("openrouter", exc.status_code, code="upstream_error")
            error.reference_transport = metrics
            raise error from None
        response._hina_reference_transport = metrics
        return response


class OpenAIClient(AsyncOpenAI):
    """Native Responses client with attribution for metered operations."""

    provider_name = "openai"


class OpenRouterClient:
    provider_name = "openrouter"

    def __init__(self, credential: str, *, timeout: float = 45, max_retries: int = 0, settings=None):
        self._client = AsyncOpenAI(
            api_key=credential,
            base_url=OPENROUTER_BASE_URL,
            default_headers={"X-OpenRouter-Metadata": "enabled"},
            timeout=timeout,
            max_retries=max_retries,
        )
        self._metadata_http = httpx.AsyncClient(base_url=OPENROUTER_BASE_URL + "/", timeout=3)
        self.responses = _OpenRouterResponses(
            self._client.responses, settings, EndpointCatalog(self._metadata_http),
        )

    async def native_pdf_support(self, model):
        return await self.responses.native_pdf_support(model)

    async def close(self):
        await self._metadata_http.aclose()
        await self._client.close()


def create_provider_client(
    settings,
    provider: str,
    *,
    credential: str | None = None,
    timeout: float = 45,
    max_retries: int | None = None,
    thinking_level: str | None = None,
):
    provider = normalize_provider(provider)
    credential = credential if credential is not None else settings.api_key_for(provider)
    if not credential:
        raise ValueError(f"{provider} provider API key가 설정되지 않았습니다.")
    if provider == "gemini":
        return GeminiClient(
            credential,
            timeout=timeout,
            thinking_level=thinking_level or settings.gemini_thinking_level,
            settings=settings,
        )
    if provider == "openrouter":
        return OpenRouterClient(credential, timeout=timeout, max_retries=max_retries or 0, settings=settings)
    return OpenAIClient(api_key=credential, timeout=timeout, max_retries=max_retries or 0)
