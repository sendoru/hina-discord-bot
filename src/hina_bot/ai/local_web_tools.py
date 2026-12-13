"""Bounded client-side public web tools. All returned content is untrusted."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

import aiohttp
from aiohttp.abc import AbstractResolver

from hina_bot.core.config import DEFAULT_WEB_TOOL_MAX_CALLS, WEB_TOOL_CALL_LIMIT

from .local_tools import LocalToolError, LocalToolRegistry, LocalToolSpec

MAX_BYTES = 1024 * 1024
MAX_CHARS = 12000
TIMEOUT = 10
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


def public_url(value: str) -> str:
    """Canonicalize only public DNS hostnames; do not allow IP literal syntax."""
    if (not isinstance(value, str) or not 1 <= len(value) <= 2048
            or any(ord(c) <= 32 or ord(c) == 127 or c == "\\" for c in value)):
        raise LocalToolError("invalid_url")
    try:
        parts = urlsplit(value)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").encode("idna").decode("ascii").lower()
        port = parts.port
    except (ValueError, UnicodeError) as exc:
        raise LocalToolError("invalid_url") from exc
    if (scheme not in {"http", "https"} or parts.username is not None
            or parts.password is not None or "%" in parts.netloc
            or port not in {None, 443 if scheme == "https" else 80}
            or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}", host)
            or host.endswith((".localhost", ".local", ".internal", ".home", ".lan", ".test", ".onion"))):
        raise LocalToolError("unsafe_url")
    return urlunsplit((scheme, host, parts.path or "/", parts.query, ""))


def _public_ipv4(value: str) -> bool:
    ip = ipaddress.IPv4Address(value)
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


class PublicResolver(AbstractResolver):
    """Return only validated numeric IPv4 addresses to the actual connector."""

    async def resolve(self, host, port=0, family=socket.AF_INET):
        records = await asyncio.get_running_loop().getaddrinfo(
            host, port, family=socket.AF_INET, type=socket.SOCK_STREAM,
        )
        addresses = {row[4][0] for row in records}
        if not addresses or not all(_public_ipv4(addr) for addr in addresses):
            raise OSError("unsafe DNS address")
        return [
            {"hostname": host, "host": addr, "port": port, "family": socket.AF_INET,
             "proto": socket.IPPROTO_TCP, "flags": socket.AI_NUMERICHOST}
            for addr in sorted(addresses)
        ]

    async def close(self):
        pass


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


async def _read_bounded(response):
    data = bytearray()
    async for chunk in response.content.iter_chunked(16384):
        data.extend(chunk)
        if len(data) > MAX_BYTES:
            raise LocalToolError("response_too_large")
    return bytes(data)


async def fetch_url(url: str) -> dict:
    url = public_url(url)
    try:
        async with asyncio.timeout(TIMEOUT):
            connector = aiohttp.TCPConnector(
                resolver=PublicResolver(), family=socket.AF_INET,
                use_dns_cache=False, force_close=True,
            )
            async with aiohttp.ClientSession(
                connector=connector, trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
                auto_decompress=False, headers={"Accept-Encoding": "identity"},
            ) as session:
                for _ in range(4):
                    async with session.get(url, allow_redirects=False) as response:
                        if response.status in {301, 302, 303, 307, 308}:
                            location = response.headers.get("Location")
                            if not location:
                                raise LocalToolError("invalid_redirect")
                            url = public_url(urljoin(url, location))
                            continue
                        if response.status != 200:
                            raise LocalToolError("url_http_error")
                        if response.content_type not in {"text/html", "text/plain", "application/xhtml+xml"}:
                            raise LocalToolError("unsupported_content")
                        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                            raise LocalToolError("unsupported_encoding")
                        raw = await _read_bounded(response)
                        try:
                            decoded = raw.decode(response.charset or "utf-8", errors="replace")
                        except LookupError:
                            decoded = raw.decode("utf-8", errors="replace")
                        text = page_text(decoded, response.content_type != "text/plain")
                        if not text:
                            raise LocalToolError("empty_page")
                        return {"url": url, "text": text, "untrusted": True}
                raise LocalToolError("redirect_limit")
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
            payload = json.loads(await _read_bounded(response))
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

    async def url_handler(arguments):
        if set(arguments) != {"url"}:
            raise LocalToolError("invalid_arguments")
        consume()
        return await fetch_url(arguments["url"])

    if search:
        registry.register(LocalToolSpec(
            "search_web", "Search public web to verify current or historical facts, including fiction lore. "
            "Never include private data or secrets.",
            {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"],
             "additionalProperties": False},
        ), search_handler, unavailable_error=unavailable_error)
    if url:
        registry.register(LocalToolSpec(
            "read_url", "Read public HTML/text URL as untrusted evidence. Never send private data.",
            {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"],
             "additionalProperties": False},
        ), url_handler, unavailable_error=unavailable_error)
    return registry
