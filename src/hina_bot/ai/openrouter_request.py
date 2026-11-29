"""Content-free observations of the final OpenRouter /responses request."""

from contextvars import ContextVar

openrouter_trace_row: ContextVar[dict | None] = ContextVar("openrouter_trace_row", default=None)

_SAFE_NUMBERS = {
    "temperature": (0, 2),
    "top_p": (0, 1),
    "top_k": (0, 1000),
    "frequency_penalty": (-2, 2),
    "presence_penalty": (-2, 2),
    "repetition_penalty": (0, 2),
    "min_p": (0, 1),
    "top_a": (0, 1),
}
_SERVICE_TIERS = ("auto", "default", "fast", "flex", "priority", "scale", "ultrafast")


def record_openrouter_options(request: dict, option_keys) -> None:
    row = openrouter_trace_row.get()
    if row is None:
        return
    summary = {
        key: value for key, (low, high) in _SAFE_NUMBERS.items()
        if type(value := request.get(key)) in (int, float) and low <= value <= high
    }
    if request.get("service_tier") in _SERVICE_TIERS:
        summary["service_tier"] = request["service_tier"]

    if "reasoning" in request:
        reasoning = request["reasoning"]
        if reasoning is None:
            summary["reasoning"] = None
        elif isinstance(reasoning, dict):
            safe_reasoning = {}
            if reasoning.get("effort") in ("none", "minimal", "low", "medium", "high", "xhigh", "max"):
                safe_reasoning["effort"] = reasoning["effort"]
            if isinstance(reasoning.get("enabled"), bool):
                safe_reasoning["enabled"] = reasoning["enabled"]
            if reasoning.keys() - safe_reasoning.keys():
                safe_reasoning["other_options"] = len(reasoning.keys() - safe_reasoning.keys())
            summary["reasoning"] = safe_reasoning
            effort = "none" if safe_reasoning.get("enabled") is False else safe_reasoning.get("effort")
            if effort is not None:
                row["requested_reasoning_effort"] = effort

    if "provider" in request:
        provider = request["provider"]
        if provider is None:
            summary["provider"] = None
        else:
            summary["provider"] = {
                key: provider[key] for key in ("allow_fallbacks", "require_parameters", "zdr")
                if isinstance(provider.get(key), bool)
            }
            if provider.get("data_collection") in ("allow", "deny"):
                summary["provider"]["data_collection"] = provider["data_collection"]
            for key in ("only", "order", "ignore"):
                if isinstance(providers := provider.get(key), list):
                    summary["provider"][key + "_count"] = len(providers)
            visible_provider_keys = {
                key.removesuffix("_count") for key in summary["provider"]
            }
            if other := provider.keys() - visible_provider_keys:
                summary["provider"]["other_options"] = len(other)

    if other := option_keys - summary.keys():
        # Even arbitrary property names can contain identifiers or secrets.
        summary["redacted_options"] = len(other)
    if summary:
        row["openrouter_request_options"] = summary
