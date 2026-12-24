"""Bounded, unauthenticated public HTTP transport for local URL adapters."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
from dataclasses import dataclass
from time import monotonic
from urllib.parse import urljoin, urlsplit, urlunsplit

import aiohttp
from aiohttp.abc import AbstractResolver

from .local_tools import LocalToolError

MAX_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 12 * MAX_BYTES
MAX_REQUESTS = 12
TIMEOUT = 10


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


async def read_bounded(response, max_bytes=MAX_BYTES):
    data = bytearray()
    async for chunk in response.content.iter_chunked(16384):
        data.extend(chunk)
        if len(data) > max_bytes:
            raise LocalToolError("response_too_large")
    return bytes(data)



class WebHTTPError(LocalToolError):
    """Keep the public tool error stable; adapters can distinguish HTTP status."""

    def __init__(self, status: int):
        super().__init__("url_http_error")
        self.status = status


@dataclass(frozen=True)
class WebResponse:
    url: str
    content_type: str
    body: bytes
    charset: str | None

    def text(self) -> str:
        try:
            return self.body.decode(self.charset or "utf-8", errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")


class PublicWebClient:
    """One cookie-free session and shared request/byte limits per read_url call.

    The outer caller supplies the overall deadline. DNS is resolved by the
    connector itself, never by an earlier preflight that could be rebound.
    """

    def __init__(self, session):
        self.session = session
        self.requests = 0
        self.bytes_read = 0
        self.deadline = monotonic() + TIMEOUT

    def remaining(self) -> float:
        return max(0.0, self.deadline - monotonic())

    async def get(self, url: str, *, content_types: set[str], max_bytes: int = MAX_BYTES,
                  allowed_hosts: frozenset[str] | None = None) -> WebResponse:
        try:
            for _ in range(4):
                url = public_url(url)
                parts = urlsplit(url)
                if allowed_hosts is not None and (
                    parts.scheme != "https" or parts.hostname not in allowed_hosts
                ):
                    raise LocalToolError("unsafe_url")
                if self.requests >= MAX_REQUESTS or self.bytes_read >= MAX_TOTAL_BYTES:
                    raise LocalToolError("url_budget_exhausted")
                self.requests += 1
                async with self.session.get(url, allow_redirects=False) as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.headers.get("Location")
                        if not location:
                            raise LocalToolError("invalid_redirect")
                        url = urljoin(url, location)
                        continue
                    if response.status != 200:
                        raise WebHTTPError(response.status)
                    if response.content_type not in content_types:
                        raise LocalToolError("unsupported_content")
                    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                        raise LocalToolError("unsupported_encoding")
                    limit = min(max_bytes, MAX_TOTAL_BYTES - self.bytes_read)
                    length = response.content_length
                    if length is not None and length > limit:
                        raise LocalToolError("response_too_large")
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(min(16384, limit + 1)):
                        self.bytes_read += len(chunk)
                        data.extend(chunk)
                        if len(data) > limit or self.bytes_read > MAX_TOTAL_BYTES:
                            raise LocalToolError("response_too_large")
                    return WebResponse(url, response.content_type, bytes(data), response.charset)
            raise LocalToolError("redirect_limit")
        except (aiohttp.ClientError, OSError, TimeoutError) as exc:
            raise LocalToolError("url_fetch_failed") from exc


async def get_json(client: PublicWebClient, url: str, hosts: frozenset[str]) -> dict:
    """Read a bounded JSON object from an explicitly allowed public API."""
    response = await client.get(url, content_types={"application/json"}, allowed_hosts=hosts)
    try:
        data = json.loads(response.body)
    except (ValueError, RecursionError) as exc:
        raise LocalToolError("invalid_web_response") from exc
    if not isinstance(data, dict):
        raise LocalToolError("invalid_web_response")
    return data


def public_web_session():
    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(
            resolver=PublicResolver(), family=socket.AF_INET, use_dns_cache=False, force_close=True,
        ),
        trust_env=False, cookie_jar=aiohttp.DummyCookieJar(), auto_decompress=False,
        headers={"Accept-Encoding": "identity", "User-Agent": "hina-discord-bot/local-web"},
    )
