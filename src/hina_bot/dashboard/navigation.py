"""Dashboard sections and allowlisted list navigation for detail pages."""
from __future__ import annotations

from urllib.parse import unquote, urlencode, urlsplit

from fastapi import Request

DASHBOARD_SECTIONS = (
    ("", (("/", "Overview"),)),
    ("Observability", (("/traces", "Traces"), ("/analytics", "Analytics"), ("/usage", "Usage"))),
    ("Context", (
        ("/conversations", "Conversations"), ("/memory", "Memory"),
        ("/relationships", "Relationships"), ("/state", "Memory & Context"),
    )),
    ("Memory ops", (
        ("/summaries", "Shared summaries"), ("/memory/cursors", "Cursors"),
        ("/reconciliation", "Reconciliation"),
    )),
    ("Admin", (("/admin/runtime", "Runtime Config"), ("/admin/prompts", "Prompt State"))),
)


def current_section(path: str) -> tuple[str, str]:
    if path == "/server-memory":
        return "/memory", "서버 공유 기억"
    section = max(
        (
            (href, label)
            for _, links in DASHBOARD_SECTIONS
            for href, label in links
            if path == href or (href != "/" and path.startswith(href + "/"))
        ),
        key=lambda item: len(item[0]),
        default=("", "Dashboard"),
    )
    return section


def safe_return_to(value: str, default: str) -> str:
    try:
        decoded = unquote(value)
        parts = urlsplit(value)
    except ValueError:
        return default
    if (parts.scheme or parts.netloc or parts.path != default or parts.fragment
            or "\\" in decoded or any(ord(char) < 32 or ord(char) == 127 for char in decoded)):
        return default
    return value


def back_url(request: Request, default: str) -> str:
    return safe_return_to(request.query_params.get("return_to", ""), default)


def detail_url(path: str, request: Request, default: str) -> str:
    if request.url.path == default:
        query = str(request.url.query)
        target = default + ("?" + query if query else "")
    else:
        target = back_url(request, default)
    return path + "?" + urlencode({"return_to": target})
