"""Bounded HTTPS media retrieval for the optional GM import route (SEC-30)."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
import zlib
from collections.abc import Iterable
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urlsplit

import anyio
import httpcore
import httpx

CONNECT_SECONDS = 3.0
TOTAL_SECONDS = 20.0
MAX_REDIRECTS = 3
MAX_URL_CHARS = 2048
_DECODE_CHUNK_BYTES = 64 * 1024
_REDIRECTS = {301, 302, 303, 307, 308}
_TRANSITION_NETWORKS = tuple(ipaddress.IPv6Network(prefix) for prefix in (
    "64:ff9b::/96", "64:ff9b:1::/48", "2001::/32", "2002::/16",
))
_UNCLEAN_URL = re.compile(r"[\x00-\x20\x7f\\]")
_PRIVATE_TRACE: ContextVar[bool] = ContextVar("remote_media_private_trace", default=False)


def _allow_trace(_record: logging.LogRecord) -> bool:
    return not _PRIVATE_TRACE.get()


# httpcore's debug record can include response headers, such as a redirect URL.
# Suppress those records only in the import task, including when DEBUG is on.
for _logger_name in ("httpcore.connection", "httpcore.http11"):
    logging.getLogger(_logger_name).addFilter(_allow_trace)


class RemoteMediaError(Exception):
    """A short refusal with no source URL or remote text."""


class RemoteMediaTooLarge(RemoteMediaError):
    pass


def target_url(value: str) -> httpx.URL:
    """Parse the same canonical hostname that the HTTP layer will use for TLS."""
    if not value or len(value) > MAX_URL_CHARS or _UNCLEAN_URL.search(value):
        raise RemoteMediaError()
    try:
        split = urlsplit(value)
        if split.scheme != "https" or split.port not in (None, 443) or "@" in split.netloc:
            raise RemoteMediaError()
        if split.fragment or "#" in value:
            raise RemoteMediaError()
        url = httpx.URL(value)
    except (ValueError, httpx.InvalidURL):
        raise RemoteMediaError() from None
    if not url.raw_host or url.host.rstrip(".").casefold() == "metadata.google.internal" or "%" in url.host:
        raise RemoteMediaError()
    return url


def _public_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise RemoteMediaError() from None
    if not address.is_global or address.is_multicast or address.is_reserved:
        raise RemoteMediaError()
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None or address.scope_id is not None or address.is_site_local:
            raise RemoteMediaError()
        if any(address in prefix for prefix in _TRANSITION_NETWORKS):
            raise RemoteMediaError()
    return address


async def _resolve(host: str) -> str:
    literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        return str(_public_ip(str(literal)))
    loop = asyncio.get_running_loop()
    results = await loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    # Validate the entire response before selecting a candidate.
    addresses = [_public_ip(str(row[4][0])) for row in results]
    if not addresses:
        raise RemoteMediaError()
    return str(addresses[0])


class _PinnedNetwork(httpcore.AnyIOBackend):
    def __init__(self, hostname: str, address: str) -> None:
        self._hostname = hostname
        self._address = address

    async def connect_tcp(
        self, host: str, port: int, timeout: float | None = None, local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if (host, port) != (self._hostname, 443):
            raise RemoteMediaError()
        # httpcore still starts TLS with the origin hostname. The dial uses only the checked literal.
        return await super().connect_tcp(self._address, port, timeout, local_address, socket_options)


def _header(response: httpcore.Response, name: bytes) -> bytes | None:
    values = [value for key, value in response.headers if key.lower() == name]
    if len(values) > 1:
        raise RemoteMediaError()
    return values[0] if values else None


async def _write_body(response: httpcore.Response, destination: Path, max_bytes: int) -> int:
    encoding = (_header(response, b"content-encoding") or b"identity").strip().lower()
    if encoding == b"identity":
        decoder = None
    elif encoding == b"gzip":
        decoder = zlib.decompressobj(wbits=31)
    else:
        raise RemoteMediaError()
    count = 0
    async with await anyio.open_file(destination, "wb") as sink:
        async for raw in response.aiter_stream():
            while raw:
                if decoder is None:
                    data, raw = raw, b""
                else:
                    data = decoder.decompress(raw, min(_DECODE_CHUNK_BYTES, max_bytes - count + 1))
                    raw = decoder.unconsumed_tail
                    if decoder.unused_data:
                        raise RemoteMediaError()
                count += len(data)
                if count > max_bytes:
                    raise RemoteMediaTooLarge()
                if data:
                    await sink.write(data)
        if count == 0 or (decoder is not None and not decoder.eof):
            raise RemoteMediaError()
    return count


async def _download(url: httpx.URL, destination: Path, max_bytes: int) -> int:
    for hop in range(MAX_REDIRECTS + 1):
        hostname = url.raw_host.decode("ascii")
        async with asyncio.timeout(CONNECT_SECONDS):
            address = await _resolve(hostname)
        async with httpcore.AsyncConnectionPool(
            network_backend=_PinnedNetwork(hostname, address), max_connections=1,
        ) as pool, pool.stream(
            "GET", str(url), headers={"Accept-Encoding": "identity, gzip"},
            extensions={"timeout": {"connect": CONNECT_SECONDS}},
        ) as response:
            if response.status == 200:
                return await _write_body(response, destination, max_bytes)
            location = _header(response, b"location")
            if response.status not in _REDIRECTS or not location or hop == MAX_REDIRECTS:
                raise RemoteMediaError()
            value = location.decode("ascii")
            if _UNCLEAN_URL.search(value):
                raise RemoteMediaError()
            url = target_url(str(url.join(value)))
    raise RemoteMediaError()


async def download(url: httpx.URL, destination: Path, max_bytes: int) -> int:
    """Download decoded bytes to isolated storage, with one deadline for all hops."""
    private_trace = _PRIVATE_TRACE.set(True)
    try:
        async with asyncio.timeout(TOTAL_SECONDS):
            return await _download(url, destination, max_bytes)
    except (
        OSError, TimeoutError, UnicodeError, ValueError, httpx.InvalidURL, zlib.error,
        httpcore.NetworkError, httpcore.TimeoutException, httpcore.ProtocolError, httpcore.UnsupportedProtocol,
    ):
        pass
    finally:
        _PRIVATE_TRACE.reset(private_trace)
    raise RemoteMediaError()
