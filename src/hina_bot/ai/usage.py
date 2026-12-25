"""Content-free JSONL telemetry for logical Responses API calls and Discord turns."""

import asyncio
import json
import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from hina_bot.core.build_info import build_metadata
from hina_bot.core.observability import current_turn_id

from .openrouter_request import openrouter_trace_row
from .provider_contract import response_usage, stored_interaction_id

_TOKEN_FIELDS = ("input_tokens", "output_tokens", "total_tokens", "cached_tokens", "reasoning_tokens")


def _chat_web_search_enabled() -> bool:
    value = os.getenv("CHAT_WEB_SEARCH", "true").strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    logging.getLogger("hina").warning("Invalid CHAT_WEB_SEARCH value; web search disabled")
    return False


def _web_search_calls(response) -> int:
    details = getattr(getattr(response, "usage", None), "server_tool_use_details", None)
    reported = details.get("web_search_requests") if isinstance(details, dict) else None
    if type(reported) is int and reported >= 0:
        return reported
    count = 0
    for item in getattr(response, "output", None) or []:
        item_type = item.get("type") if isinstance(item, dict) else getattr(item, "type", None)
        if item_type == "web_search_call":
            count += 1
    return count


def _url_context_fields(responses) -> dict:
    """Provider-reported URL retrieval telemetry without logging actual URLs."""
    calls = 0
    statuses = {}
    for response in responses:
        for item in getattr(response, "output", None) or ():
            item_type = item.get("type") if isinstance(item, dict) else getattr(item, "type", None)
            if item_type == "url_context_call":
                calls += 1
        for status in getattr(response, "_hina_url_context_statuses", ()) or ():
            if status in {"success", "error", "paywall", "unsafe", "unknown"}:
                statuses[status] = statuses.get(status, 0) + 1
    return {
        "url_context_calls": calls,
        "url_context_used": calls > 0,
        "url_context_status_counts": statuses,
    }


def _safe_string_list(values, *, limit: int = 16, max_chars: int = 64) -> list[str]:
    result = []
    for value in values or ():
        if not isinstance(value, str) or not value:
            continue
        result.append(value[:max_chars])
        if len(result) >= limit:
            break
    return list(dict.fromkeys(result))


def _response_output_types(response) -> list[str]:
    values = []
    for item in getattr(response, "output", None) or ():
        item_type = item.get("type") if isinstance(item, dict) else getattr(item, "type", None)
        if isinstance(item_type, str) and item_type:
            values.append(item_type)
    return _safe_string_list(values)


def _response_error_codes(response) -> list[str]:
    return _safe_string_list(getattr(response, "_hina_error_codes", None) or ())


def _response_diagnostic_fields(response, *, has_visible_text: bool | None = None) -> dict:
    if has_visible_text is None:
        has_visible_text = bool(_visible_text(response).strip())
    from .pdf_transport import transport_coverage

    reference_transport = getattr(response, "_hina_reference_transport", None)
    observations = reference_transport or ()
    return {
        **({"pdf_coverage": transport_coverage(observations)} if observations else {}),
        **({"provider_modality_tokens": response._hina_modality_tokens}
           if getattr(response, "_hina_modality_tokens", None) else {}),
        **({"gemini_api": response._hina_gemini_api}
           if getattr(response, "_hina_gemini_api", None) else {}),
        **({"context_transport": "pdf" if any(item["transport"] == "pdf" for item in observations)
            else "text"} if reference_transport is not None or getattr(response, "_hina_gemini_api", None) else {}),
        **({"reference_transport": response._hina_reference_transport}
           if getattr(response, "_hina_reference_transport", None) else {}),
        **({"visual_delivery": response._hina_visual_delivery}
           if getattr(response, "_hina_visual_delivery", None) else {}),
        "response_has_visible_text": bool(has_visible_text),
        "response_output_types": _response_output_types(response),
        **(
            {"response_error_codes": _response_error_codes(response)}
            if _response_error_codes(response)
            else {}
        ),
    }


def _provider_error_fields(exc: BaseException) -> dict:
    """Return only adapter-approved diagnostics; never serialize arbitrary exception strings."""
    fields = {}
    if getattr(exc, "gemini_api", None) in {"generate_content", "interactions"}:
        fields["gemini_api"] = exc.gemini_api
    reference_transport = getattr(exc, "reference_transport", None)
    observations = reference_transport or ()
    if reference_transport is not None or "gemini_api" in fields:
        fields["context_transport"] = "pdf" if any(o["transport"] == "pdf" for o in observations) else "text"
        if observations:
            from .pdf_transport import transport_coverage

            fields["reference_transport"] = observations
            fields["pdf_coverage"] = transport_coverage(observations)
    provider = getattr(exc, "provider", None)
    status_code = getattr(exc, "status_code", None)
    response_status = getattr(exc, "response_status", None)
    error_code = getattr(exc, "error_code", None)
    error_message = getattr(exc, "error_message", None)
    response_error_codes = _safe_string_list(
        getattr(exc, "response_error_codes", None) or ()
    )
    output_types = _safe_string_list(getattr(exc, "output_types", None) or ())
    has_visible_text = getattr(exc, "has_visible_text", None)
    if isinstance(provider, str) and provider:
        fields["provider"] = provider
    if isinstance(status_code, int):
        fields["http_status"] = status_code
    if isinstance(response_status, str) and response_status:
        fields["provider_response_status"] = response_status
    if isinstance(error_code, str) and error_code:
        fields["provider_error_code"] = error_code
    if isinstance(error_message, str) and error_message:
        fields["provider_error_message"] = error_message
    if response_error_codes:
        fields["provider_response_error_codes"] = response_error_codes
    if output_types:
        fields["provider_output_types"] = output_types
    if isinstance(has_visible_text, bool):
        fields["provider_has_visible_text"] = has_visible_text
    for field in _TOKEN_FIELDS:
        value = getattr(exc, field, None)
        if isinstance(value, int):
            fields[f"provider_{field}"] = value
    return fields


def _usage_delta_fields(response, baseline: dict | None = None) -> dict:
    values = response_usage(response)
    if not baseline:
        return values

    delta = {}
    for field in _TOKEN_FIELDS:
        value = values[field]
        previous = baseline.get(field)
        if (
            isinstance(value, int)
            and isinstance(previous, int)
            and value >= previous
        ):
            delta[field] = value - previous
        else:
            # If a provider omits or resets one counter, keep the current value instead
            # of inventing a negative delta.
            delta[field] = value
    return delta


def _combined_attempt_fields(responses, *, baseline: dict | None = None) -> dict:
    combined = {field: None for field in _TOKEN_FIELDS}
    for response in responses:
        values = _usage_delta_fields(response, baseline)
        for field in _TOKEN_FIELDS:
            value = values[field]
            if isinstance(value, int):
                combined[field] = (combined[field] or 0) + value
    return combined


def _cumulative_usage_fields(response) -> dict:
    return {
        f"provider_cumulative_{field}": value
        for field, value in response_usage(response).items()
        if isinstance(value, int)
    }


def _has_function_call(response) -> bool:
    for item in getattr(response, "output", None) or ():
        item_type = item.get("type") if isinstance(item, dict) else getattr(item, "type", None)
        if item_type == "function_call":
            return True
    return False


def _visible_text(response) -> str:
    text = getattr(response, "output_text", "")
    return text if isinstance(text, str) else ""


class EmptyProviderResponseError(RuntimeError):
    """A provider completed generation without returning visible response text."""

    def __init__(self, provider: str, response):
        self.provider = provider
        self.response_status = str(getattr(response, "status", "unknown") or "unknown")
        self.error_code = "EMPTY_RESPONSE"
        self.error_message = "retry after completed empty response produced no visible text"
        self.response_error_codes = tuple(_response_error_codes(response))
        self.output_types = tuple(_response_output_types(response))
        self.has_visible_text = False
        for field, value in response_usage(response).items():
            if isinstance(value, int):
                setattr(self, field, value)
        super().__init__(f"{provider} returned no visible response text")


class ModelResponseError(RuntimeError):
    """The final provider response cannot be used as a completed user-visible answer."""

    def __init__(self, provider: str, response, *, has_visible_text: bool):
        status = str(getattr(response, "status", "unknown") or "unknown")
        self.provider = str(provider or "unknown")[:64]
        self.response_status = status[:64]
        self.error_code = (
            "NON_COMPLETED_RESPONSE" if status != "completed" else "EMPTY_RESPONSE"
        )
        self.response_error_codes = tuple(_response_error_codes(response))
        self.output_types = tuple(_response_output_types(response))
        self.has_visible_text = bool(has_visible_text)
        for field, value in response_usage(response).items():
            if isinstance(value, int):
                setattr(self, field, value)
        super().__init__("provider response is not a completed visible answer")


class RequestDeadlineExceeded(TimeoutError):
    """A logical provider request exceeded its caller-owned wall-clock deadline."""


class UsageLogger:
    def __init__(self, path: str):
        self.handler = self._handler(path)
        self.build = build_metadata()
        self.exchange_handler = None
        if path:
            # Keep aggregate rows separate so summing usage.jsonl never double-counts tokens.
            exchange_path = Path(path).with_name("discord-usage.jsonl")
            self.exchange_handler = self._handler(str(exchange_path))
        self._exchange = ContextVar(f"hina_usage_exchange_{id(self)}", default=None)
        # Gemini Interactions reports cumulative usage for stateful continuations.
        # Keep only short-lived baselines for interactions that requested a local function.
        self._interaction_usage: dict[str, dict] = {}

    @staticmethod
    def _handler(path: str):
        if not path:
            return None
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            path, maxBytes=5_000_000, backupCount=3, encoding="utf-8", delay=True)
        handler.setFormatter(logging.Formatter("%(message)s"))
        return handler

    @staticmethod
    def _emit(handler, row: dict):
        if not handler:
            return
        try:
            handler.handle(logging.LogRecord(
                "hina.usage", logging.INFO, "", 0,
                json.dumps(row, ensure_ascii=False), (), None))
        except OSError:
            logging.getLogger("hina").warning("Usage log write failed")

    def close(self):
        if self.handler:
            self.handler.close()
        if self.exchange_handler:
            self.exchange_handler.close()

    @staticmethod
    def _bucket() -> dict:
        return {
            "calls": 0,
            "failed_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cached_tokens": 0,
            "reasoning_tokens": 0,
            "web_search_calls": 0,
            "url_context_calls": 0,
            "usage_complete": True,
        }

    @staticmethod
    def _add_usage(bucket: dict, row: dict):
        bucket["calls"] += 1
        if row.get("status") == "error":
            bucket["failed_calls"] += 1
        if not isinstance(row.get("total_tokens"), int):
            bucket["usage_complete"] = False
        for field in _TOKEN_FIELDS:
            value = row.get(field)
            if isinstance(value, int):
                bucket[field] += value
        web_calls = row.get("web_search_calls")
        if isinstance(web_calls, int):
            bucket["web_search_calls"] += web_calls
        url_calls = row.get("url_context_calls")
        if isinstance(url_calls, int):
            bucket["url_context_calls"] += url_calls

    def _accumulate(self, row: dict):
        state = self._exchange.get()
        if state is None:
            return
        self._add_usage(state, row)
        operation = row["operation"]
        bucket = state["operations"].setdefault(operation, self._bucket())
        self._add_usage(bucket, row)
        state["models"].add(row["model"])

    @contextmanager
    def exchange(self, scope: str):
        """Aggregate all API calls caused by one Discord conversational response."""
        if not self.exchange_handler:
            yield
            return
        state = self._bucket()
        state.update({
            "at": datetime.now(UTC).isoformat(),
            "scope": scope,
            "operations": {},
            "models": set(),
            **self.build,
        })
        turn_id = current_turn_id()
        if turn_id:
            state["turn_id"] = turn_id
        started = perf_counter()
        token = self._exchange.set(state)
        error_type = None
        error_fields = {}
        try:
            yield
        except BaseException as exc:
            error_type = type(exc).__name__
            error_fields = _provider_error_fields(exc)
            raise
        finally:
            self._exchange.reset(token)
            state["elapsed_ms"] = round((perf_counter() - started) * 1000)
            if error_type:
                state["status"] = "error"
                state["error_type"] = error_type
                state.update(error_fields)
            elif state["failed_calls"]:
                state["status"] = "completed_with_api_errors"
            else:
                state["status"] = "completed"
            self._emit(self.exchange_handler, {**state, "models": sorted(state["models"])})

    async def request(
        self,
        client,
        operation: str,
        *,
        route_metadata=None,
        accumulate: bool = True,
        deadline_seconds: float | None = None,
        retry_empty: bool = True,
        **kwargs,
    ):
        started = perf_counter()
        row = {
            "at": datetime.now(UTC).isoformat(),
            "operation": operation,
            "model": kwargs["model"],
            "usage_request_id": uuid4().hex,
            **self.build,
        }
        provider = getattr(client, "provider_name", "")
        if isinstance(provider, str) and provider:
            row["provider"] = provider
        if provider == "openai" and kwargs.get("reasoning"):
            row["requested_reasoning_effort"] = (
                "none" if kwargs["reasoning"].get("enabled") is False else kwargs["reasoning"].get("effort")
            )
        turn_id = current_turn_id()
        if turn_id:
            row["turn_id"] = turn_id
        if route_metadata:
            allowed = {
                "model_tier", "model_route_score", "model_route_threshold",
                "model_route_margin", "model_route_reasons", "model_route_policy",
                "model_route_components", "requested_max_output_tokens",
                "requested_thinking_level", "requested_total_output_tokens",
                "code_execution_backend", "code_execution_mode",
                "semantic_route_mode", "semantic_route_status", "semantic_route_level",
                "semantic_route_codes", "model_route_decision_source",
                "model_route_baseline_tier", "routing_classifier_provider",
                "routing_classifier_visual_count",
                "routing_classifier_visual_context_kinds",
                "search_route_mode", "search_route_baseline_mode", "search_route_locked",
                "search_route_reason", "search_route_decision_source",
                "semantic_web_need", "semantic_web_codes", "semantic_web_uncertain",
            }
            row.update({key: value for key, value in route_metadata.items() if key in allowed})
        if provider in {"gemini", "openrouter"} and operation in {
            "extract_memory_items_shadow", "summarize_shared", "knowledge_ingest",
        }:
            kwargs["_hina_operation_reference"] = "knowledge" if operation == "knowledge_ingest" else "memory"
        responses = []
        previous_interaction_id = str(kwargs.get("previous_interaction_id") or "")
        cumulative_baseline = (
            self._interaction_usage.get(previous_interaction_id)
            if provider == "gemini" and previous_interaction_id
            else None
        )

        def record_partial_attempts():
            if not responses:
                return
            row.update(_combined_attempt_fields(
                responses,
                baseline=cumulative_baseline,
            ))
            row.update(_response_diagnostic_fields(responses[-1]))
            row["actual_model"] = getattr(responses[-1], "model", None)
            if cumulative_baseline is not None:
                row["usage_accounting"] = "gemini_interaction_delta"
                row.update(_cumulative_usage_fields(responses[-1]))
            web_calls = sum(_web_search_calls(item) for item in responses)
            row["web_search_calls"] = web_calls
            row["web_search_used"] = web_calls > 0
            row.update(_url_context_fields(responses))
            row["api_attempts"] = sum(getattr(item, "_hina_gemini_http_attempts", 1) for item in responses)

        async def perform_request():
            response = await client.responses.create(**kwargs)
            responses.append(response)
            completed_empty = (
                provider == "gemini"
                and getattr(response, "status", None) == "completed"
                and not _has_function_call(response)
                and not _visible_text(response).strip()
            )
            if completed_empty and retry_empty:
                response = await client.responses.create(**kwargs)
                responses.append(response)
                row["empty_response_retries"] = 1
                if not _visible_text(response).strip():
                    raise EmptyProviderResponseError("gemini", response)

            web_calls = sum(_web_search_calls(item) for item in responses)
            usage_fields = _combined_attempt_fields(
                responses,
                baseline=cumulative_baseline,
            )
            row.update(
                status=response.status,
                actual_model=getattr(response, "model", None),
                **usage_fields,
                **_response_diagnostic_fields(response),
                web_search_calls=web_calls,
                web_search_used=web_calls > 0,
                **_url_context_fields(responses),
                api_attempts=sum(getattr(item, "_hina_gemini_http_attempts", 1) for item in responses),
            )
            if cumulative_baseline is not None:
                row["usage_accounting"] = "gemini_interaction_delta"
                row.update(_cumulative_usage_fields(response))
            if provider == "openrouter":
                usage = getattr(response, "usage", None)
                details = getattr(usage, "input_tokens_details", None)
                metadata = getattr(response, "openrouter_metadata", None)
                endpoints = metadata.get("endpoints") if isinstance(metadata, dict) else None
                available = endpoints.get("available") if isinstance(endpoints, dict) else None
                selected = next((item for item in available if isinstance(item, dict)
                                 and item.get("selected") is True), {}) if isinstance(available, list) else {}
                row.update(
                    upstream_provider=selected.get("provider") or getattr(response, "provider", None),
                    generation_id=getattr(response, "id", None),
                    cost_usd=getattr(usage, "cost", None),
                    cache_write_tokens=getattr(details, "cache_write_tokens", None),
                )
            if previous_interaction_id:
                self._interaction_usage.pop(previous_interaction_id, None)
            interaction_id = stored_interaction_id(response)
            if (
                provider == "gemini"
                and interaction_id
                and _has_function_call(response)
            ):
                if len(self._interaction_usage) >= 256:
                    self._interaction_usage.pop(next(iter(self._interaction_usage)))
                self._interaction_usage[interaction_id] = response_usage(response)
            error_codes = []
            for item in responses:
                error_codes.extend(getattr(item, "_hina_error_codes", None) or [])
            if completed_empty and retry_empty:
                error_codes.append("empty_response_retried")
            if error_codes:
                row["response_error_codes"] = list(dict.fromkeys(error_codes))
            return response

        trace_token = openrouter_trace_row.set(row) if provider == "openrouter" else None
        try:
            if deadline_seconds is None:
                return await perform_request()

            deadline = asyncio.timeout(deadline_seconds)
            try:
                async with deadline:
                    return await perform_request()
            except TimeoutError as exc:
                if deadline.expired():
                    raise RequestDeadlineExceeded from exc
                raise
        except RequestDeadlineExceeded:
            row.update(
                status="timeout",
                timeout_source="request_deadline",
                timeout_seconds=deadline_seconds,
            )
            record_partial_attempts()
            raise
        except BaseException as exc:
            row.update(status="error", error_type=type(exc).__name__)
            row.update(_provider_error_fields(exc))
            record_partial_attempts()
            if getattr(exc, "_hina_visual_delivery", None):
                row["visual_delivery"] = exc._hina_visual_delivery
            raise
        finally:
            if trace_token is not None:
                openrouter_trace_row.reset(trace_token)
            row["elapsed_ms"] = round((perf_counter() - started) * 1000)
            # Background extraction can outlive the Discord exchange that spawned it.
            if accumulate and operation != "extract_server_memory":
                self._accumulate(row)
            self._emit(self.handler, row)

    def record_decision(self, domain: str, metrics: dict) -> None:
        """Account for a Decisions API call once, including billed partial replies."""
        operation = f"decision.{domain}"
        if metrics["decision_request_ms"] is None:
            self.routing_event(operation, **metrics)
            return
        from .decisions import MODEL

        tokens = metrics["decision_input_tokens"]
        row = {
            **metrics,
            "at": datetime.now(UTC).isoformat(),
            "operation": operation,
            "provider": metrics.get("provider", "gemini"),
            "model": metrics.get("model", MODEL),
            "usage_request_id": uuid4().hex,
            **({"gemini_api": "decisions"} if metrics.get("provider", "gemini") == "gemini" else {}),
            "context_transport": metrics.get("decision_transport", {}).get("transport", "text"),
            "elapsed_ms": metrics["decision_request_ms"],
            "input_tokens": tokens,
            "cached_tokens": metrics.get("decision_cached_tokens"),
            "cache_write_tokens": metrics.get("decision_cache_write_tokens"),
            "reasoning_tokens": metrics.get("decision_reasoning_tokens"),
            "output_tokens": metrics.get("decision_output_tokens") or 0,
            "total_tokens": tokens + (metrics.get("decision_output_tokens") or 0) if tokens is not None else None,
            **self.build,
        }
        if turn_id := current_turn_id():
            row["turn_id"] = turn_id
        accounting = {**row, "status": "error"} if metrics["decision_reason"] else row
        self._accumulate(accounting)
        self._emit(self.handler, row)

    def routing_event(self, operation: str, **metadata):
        """Write a content-free routing/lifecycle event that is not a second API usage row."""
        allowed = {
            "status", "semantic_route_mode", "semantic_route_status",
            "output_repair_mode", "output_repair_model",
            "output_repair_original_chars", "output_repair_candidate_chars",
            "output_repair_changed", "output_repair_elapsed_ms", "output_markers_removed",
            "output_escapes_normalized",
            "semantic_route_level", "semantic_route_codes",
            "model_route_decision_source", "model_route_baseline_tier",
            "model_route_proposed_tier", "routing_classifier_provider",
            "model_route_policy", "search_route_baseline_mode",
            "search_route_proposed_mode", "search_route_locked", "search_route_reason",
            "semantic_web_need", "semantic_web_codes", "semantic_web_uncertain",
            "memory_kind", "memory_result_reason", "pending_turns", "batch_turns", "payload_chars",
            "context_items", "old_memory_chars", "candidate_items", "evidence_turns",
            "accepted_items", "stored_items", "duplicate_items", "rejected_items",
            "proposal_items", "applied_reconciliations", "deferred_reconciliations",
            "rejected_relations", "rejected_relationship_evidence",
            "annotated_items", "reconfirmed_items", "reinforced_annotations",
            "suppressed_relationship_items",
            "directive_items", "verified_directives", "rejected_directives",
            "visual_images", "visual_bytes", "visual_fallback", "visual_grounded_items",
            "memory_read_mode", "memory_t0_items", "memory_t1_items", "memory_t2_items",
            "memory_t4_items", "memory_quiet_boundaries", "memory_followup_attempted",
            "memory_excluded_permission", "memory_excluded_threshold", "memory_excluded_sensitive",
            "memory_excluded_similarity", "memory_excluded_cooldown",
            "memory_excluded_cluster", "memory_excluded_expired", "memory_excluded_t0_cap",
            "memory_excluded_t1_cap", "memory_excluded_t2_cap", "memory_excluded_t1_attempts",
            "memory_tp_items", "memory_t2_carry_items", "memory_excluded_tp_cap",
            "memory_excluded_tp_space", "memory_coverage_covered_profile",
            "memory_coverage_covered_carry",
            "memory_space", "memory_visual_turn", "memory_recent_own_turn",
            "memory_used_items", "memory_followups", "memory_followups_used",
            "memory_coverage_notes", "memory_coverage_used", "memory_coverage_covered",
            "memory_coverage_missed", "memory_coverage_missed_unprompted",
            "memory_coverage_missed_current", "memory_coverage_missed_ambient",
            "memory_coverage_missed_contextual", "memory_coverage_missed_sensitive",
            "memory_coverage_missed_importance_3",
            "context_channel_items", "context_reply_items", "context_public_items",
            "context_structured_items", "context_lore_items", "context_visual_items",
            "context_adapter_blocked", "context_provider_blocked",
            "context_cross_channel_memory",
            "factual_recall_detected", "factual_recall_candidates",
            "factual_recall_selected", "factual_recall_status",
            "context_chars_total",
            "context_structured_memory_chars", "context_recent_chars",
            "context_public_chars", "context_channel_chars", "context_reply_chars",
            "context_history_chars", "context_lore_chars", "context_emoji_chars",
            "instruction_chars", "instruction_base_chars", "instruction_reference_chars",
            "instruction_identity_chars", "instruction_world_core_chars",
            "instruction_character_chars", "instruction_lore_chars",
            "instruction_relationship_chars", "instruction_runtime_chars",
            "instruction_memory_chars", "instruction_context_policy_chars",
            "instruction_search_chars", "instruction_world_chars",
            "instruction_tools_chars", "instruction_dynamic_chars",
            "instruction_response_chars", "instruction_separator_chars",
            "request_input_chars", "request_chars_total", "visible_input_chars",
            "rag_mode", "rag_selected_context",
            "rag_full_items", "rag_full_chars", "rag_full_audience_excluded",
            "rag_tool_calls", "rag_tool_query_count", "rag_tool_result_items",
            "rag_tool_result_chars", "rag_tool_result_ids", "rag_tool_elapsed_ms",
            "rag_tool_turn_calls", "rag_tool_turn_requeries",
            "rag_tool_turn_queries", "rag_tool_turn_hits", "rag_tool_turn_empty",
            "rag_tool_turn_errors", "rag_tool_turn_result_items",
            "rag_tool_turn_result_chars",
            "decision_mode", "decision_applied", "decision_reason", "decision_fallback",
            "decision_candidates", "decision_questions", "decision_selected",
            "decision_request_bytes", "decision_input_tokens", "decision_score_bands",
            "decision_request_ms", "decision_elapsed_ms", "decision_http_status",
            "decision_baseline_chars", "decision_selected_chars",
        }
        row = {
            "at": datetime.now(UTC).isoformat(),
            "operation": operation,
            **self.build,
        }
        turn_id = current_turn_id()
        if turn_id:
            row["turn_id"] = turn_id
        row.update({key: value for key, value in metadata.items() if key in allowed})
        self._emit(self.handler, row)
