"""Bounded client-side public web tools. All returned content is untrusted."""

from __future__ import annotations

import asyncio
import json
from html import unescape
from html.parser import HTMLParser
from typing import Any, Protocol, TypeVar

import aiohttp

from hina_bot.core.config import DEFAULT_WEB_TOOL_MAX_CALLS, WEB_TOOL_CALL_LIMIT

from .local_tools import (
    LocalMediaOutput,
    LocalToolError,
    LocalToolRegistry,
    LocalToolSpec,
    ToolMediaSupport,
)
from .prompts import load_prompt
from .web_fetch import (
    TIMEOUT,
    PublicWebClient,
    public_url,
    public_web_session,
    read_bounded,
)
from .web_media import WebMediaBudget
from .web_x import XPostAdapter
from .web_youtube import YouTubeVideoAdapter

MAX_CHARS = 12000
BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"


def resolve_web_backends(settings) -> tuple[str, str]:
    provider = settings.provider
    search = getattr(settings, "web_search_backend", "native")
    url = getattr(settings, "url_context_backend", "native")
    native_search = provider in {"gemini", "openai", "openrouter"}
    if search == "auto":
        search = "native" if native_search else "local"
    if (not getattr(settings, "chat_web_search", True)
            or (search == "native" and not native_search)
            or (search == "local" and not getattr(settings, "brave_search_api_key", ""))):
        search = "off"
    if url == "auto":
        url = "native" if provider == "gemini" else "local"
    if url == "native" and provider != "gemini":
        url = "off"
    return search, url


class _PageText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript", "template", "svg", "head"}:
            self.hidden.append(tag)
        if not self.hidden:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if self.hidden and self.hidden[-1] == tag:
            self.hidden.pop()
        if not self.hidden:
            self.parts.append(" ")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def page_text(text: str, html: bool) -> str:
    if html:
        parser = _PageText()
        parser.feed(text)
        parser.close()
        text = "".join(parser.parts)
    return " ".join(text.split())[:MAX_CHARS]


# Adapters opt in by matching a canonical URL; generic URLs keep their
# original text-only contract. No site rules live in the HTTP layer.
Target = TypeVar("Target")


class URLAdapter(Protocol[Target]):
    def match(self, url: str) -> Target | None: ...

    async def read(self, client: PublicWebClient, target: Target, *, scope: str,
                   media_support: ToolMediaSupport | None,
                   media_budget: WebMediaBudget) -> dict | LocalMediaOutput: ...


URL_ADAPTERS: tuple[URLAdapter[Any], ...] = (XPostAdapter(), YouTubeVideoAdapter())


async def fetch_url(url: str, *, scope: str = "post", media_support=None,
                    media_budget: WebMediaBudget | None = None):
    url = public_url(url)
    if scope not in ("post", "thread", "conversation"):
        raise LocalToolError("invalid_arguments")
    try:
        async with asyncio.timeout(TIMEOUT), public_web_session() as session:
            client = PublicWebClient(session)
            for adapter in URL_ADAPTERS:
                if target := adapter.match(url):
                    return await adapter.read(
                        client, target, scope=scope, media_support=media_support,
                        media_budget=media_budget or WebMediaBudget(),
                    )
            if scope != "post":
                raise LocalToolError("unsupported_scope")
            response = await client.get(
                url, content_types={"text/html", "text/plain", "application/xhtml+xml"},
            )
            text = page_text(response.text(), response.content_type != "text/plain")
            if not text:
                raise LocalToolError("empty_page")
            return {"url": response.url, "text": text, "untrusted": True}
    except (aiohttp.ClientError, OSError, TimeoutError) as exc:
        raise LocalToolError("url_fetch_failed") from exc


async def search_web(query: str, api_key: str) -> dict:
    if not isinstance(query, str) or not 1 <= len(query.strip()) <= 400:
        raise LocalToolError("invalid_query")
    if not api_key:
        raise LocalToolError("search_not_configured")
    try:
        async with (
            asyncio.timeout(TIMEOUT),
            aiohttp.ClientSession(
                trust_env=False, cookie_jar=aiohttp.DummyCookieJar(), auto_decompress=False,
            ) as session,
            session.get(
                BRAVE_URL, params={"q": query.strip(), "count": 5},
                headers={"X-Subscription-Token": api_key, "Accept": "application/json",
                         "Accept-Encoding": "identity"},
                allow_redirects=False,
            ) as response,
        ):
            if response.status != 200:
                raise LocalToolError("search_http_error")
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise LocalToolError("unsupported_encoding")
            payload = json.loads(await read_bounded(response))
    except (aiohttp.ClientError, OSError, TimeoutError, ValueError) as exc:
        raise LocalToolError("search_failed") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("web", {}), dict):
        raise LocalToolError("search_failed")
    rows = payload.get("web", {}).get("results", [])
    if not isinstance(rows, list):
        raise LocalToolError("search_failed")
    results = []
    for row in rows[:5]:
        if not isinstance(row, dict):
            continue
        try:
            url = public_url(row.get("url"))
        except LocalToolError:
            continue
        results.append({
            "title": unescape(str(row.get("title") or ""))[:300],
            "url": url,
            "snippet": unescape(str(row.get("description") or ""))[:1200],
        })
    return {"results": results, "untrusted": True}


def attach_local_web_tools(
    original, *, search: bool, url: bool, api_key: str, max_calls: int = DEFAULT_WEB_TOOL_MAX_CALLS,
):
    if not 1 <= max_calls <= WEB_TOOL_CALL_LIMIT:
        raise ValueError("max_calls is outside the supported range")
    registry = original.copy() if original is not None else LocalToolRegistry()
    remaining = max_calls
    media_budget = WebMediaBudget()

    def unavailable_error():
        return "web_call_limit" if remaining == 0 else None

    def consume():
        nonlocal remaining
        remaining -= 1

    async def search_handler(arguments):
        if set(arguments) != {"query"}:
            raise LocalToolError("invalid_arguments")
        consume()
        return await search_web(arguments["query"], api_key)

    async def url_handler(arguments, media_support):
        if (not {"url"} <= set(arguments) or set(arguments) - {"url", "scope"}
                or arguments.get("scope", "post") not in ("post", "thread", "conversation")):
            raise LocalToolError("invalid_arguments")
        consume()
        return await fetch_url(
            arguments["url"], scope=arguments.get("scope", "post"),
            media_support=media_support, media_budget=media_budget,
        )

    if search:
        registry.register(LocalToolSpec(
            "search_web", "Search public web to verify current or historical facts, including fiction lore. "
            "Never include private data or secrets.",
            {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"],
             "additionalProperties": False},
        ), search_handler, unavailable_error=unavailable_error)
    if url:
        registry.register(LocalToolSpec(
            "read_url", load_prompt("read_url_tool.md", section="integration").strip(),
            {"type": "object", "properties": {
                "url": {"type": "string"},
                "scope": {"type": "string", "enum": ["post", "thread", "conversation"]},
            }, "required": ["url"], "additionalProperties": False},
        ), url_handler, unavailable_error=unavailable_error, media_aware=True)
    return registry
