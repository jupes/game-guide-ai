"""SEC-30 transport checks using only synthetic DNS and in-memory HTTP streams."""

from __future__ import annotations

import asyncio
import gzip
import logging
import socket
import ssl
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import httpcore
import pytest

from service import remote_media

FIRST, SECOND = "93.184.216.34", "93.184.216.35"
INITIAL = "https://first-media.invalid/private-source"


def _response(body: bytes = b"", *, status: str = "200 OK", headers: bytes = b"") -> bytes:
    length = f"Content-Length: {len(body)}".encode()
    return b"HTTP/1.1 " + status.encode() + b"\r\n" + length + b"\r\n" + headers + b"\r\n" + body


@dataclass
class Wire:
    addresses: dict[str, list[str]] = field(default_factory=lambda: {"first-media.invalid": [FIRST]})
    replies: list[bytes | list[bytes]] = field(default_factory=list)
    resolved: list[str] = field(default_factory=list)
    connected: list[tuple[str, int, float | None]] = field(default_factory=list)
    tls: list[str | None] = field(default_factory=list)
    requests: list[bytes] = field(default_factory=list)
    delay: float = 0

    async def resolve(self, host: str, port: int, **_options: object) -> list[tuple]:
        self.resolved.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))
                for ip in self.addresses[host]]

    async def connect(self, address: str, port: int, timeout: float | None) -> httpcore.AsyncNetworkStream:
        self.connected.append((address, port, timeout))
        reply = self.replies.pop(0)
        return self.Stream([reply] if isinstance(reply, bytes) else reply, self)

    class Stream(httpcore.AsyncMockStream):
        def __init__(self, blocks: list[bytes], owner: Wire) -> None:
            super().__init__(blocks)
            self.owner = owner
            self.reads = 0

        async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            if self.reads and self.owner.delay:
                await asyncio.sleep(self.owner.delay)
            self.reads += 1
            return await super().read(max_bytes, timeout)

        async def write(self, buffer: bytes, timeout: float | None = None) -> None:
            self.owner.requests.append(buffer)
            await super().write(buffer, timeout)

        async def start_tls(
            self, ssl_context: ssl.SSLContext, server_hostname: str | None = None, timeout: float | None = None,
        ) -> httpcore.AsyncNetworkStream:
            assert ssl_context.check_hostname and ssl_context.verify_mode == ssl.CERT_REQUIRED
            self.owner.tls.append(server_hostname)
            return self


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
    made = Wire()

    async def resolve(_loop: asyncio.BaseEventLoop, host: str, port: int, **options: object) -> list[tuple]:
        return await made.resolve(host, port, **options)

    async def connect(
        _backend: httpcore.AnyIOBackend, host: str, port: int, timeout: float | None = None,
        local_address: str | None = None, socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        assert local_address is None and socket_options is None
        return await made.connect(host, port, timeout)

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolve)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect)
    return made


def _download(destination: Path, *, limit: int = 1024, url: str = INITIAL) -> int:
    return asyncio.run(remote_media.download(remote_media.target_url(url), destination, limit))


@pytest.mark.parametrize("url", [
    "http://first-media.invalid/item", "https://first-media.invalid:444/item",
    "https://user@first-media.invalid/item", "https://first-media.invalid/item#fragment",
    "https://metadata.google.internal./item", "https://first-media.invalid/a b",
])
def test_nonapproved_url_shapes_never_reach_dns(url: str, wire: Wire, tmp_path: Path) -> None:
    with pytest.raises(remote_media.RemoteMediaError) as refused:
        _download(tmp_path / "source", url=url)
    assert not wire.resolved and not wire.connected and not str(refused.value)


@pytest.mark.parametrize("address", [
    "0.0.0.0", "10.4.1.5", "100.64.1.2", "127.0.0.1", "169.254.1.2", "192.0.2.17", "224.0.0.3",
    "::", "::1", "::ffff:93.184.216.34", "64:ff9b::5db8:d822", "2001:db8::5", "2002:5db8:d822::",
    "fc00::5", "fe80::5", "fec0::5", "ff02::5",
])
def test_one_unapproved_address_refuses_the_whole_dns_answer(
    address: str, wire: Wire, tmp_path: Path,
) -> None:
    wire.addresses["first-media.invalid"] = [FIRST, address]
    for url in (INITIAL, f"https://[{address}]/item" if ":" in address else f"https://{address}/item"):
        with pytest.raises(remote_media.RemoteMediaError) as refused:
            _download(tmp_path / "source", url=url)
        assert not wire.connected and not str(refused.value)


def test_dial_is_pinned_and_verified_with_original_hostname(wire: Wire, tmp_path: Path) -> None:
    destination = tmp_path / "source"
    wire.replies = [_response(b"synthetic media")]
    assert _download(destination) == 15
    assert destination.read_bytes() == b"synthetic media"
    assert wire.resolved == ["first-media.invalid"]
    assert wire.connected == [(FIRST, 443, remote_media.CONNECT_SECONDS)]
    assert wire.tls == ["first-media.invalid"]
    request = b"".join(wire.requests)
    assert b"Host: first-media.invalid\r\n" in request
    assert not any(name in request.lower() for name in (b"cookie:", b"authorization:", b"proxy-authorization:"))


def test_redirect_dials_a_new_checked_address_and_keeps_each_tls_name(wire: Wire, tmp_path: Path) -> None:
    wire.addresses["second-media.invalid"] = [SECOND]
    wire.replies = [
        _response(status="302 Found", headers=b"Location: https://second-media.invalid/item\r\n"),
        _response(b"redirected media"),
    ]
    assert _download(tmp_path / "source") == 16
    assert wire.resolved == wire.tls == ["first-media.invalid", "second-media.invalid"]
    assert [address for address, *_ in wire.connected] == [FIRST, SECOND]


def test_redirect_destination_is_checked_before_dial_and_hop_count_is_bounded(wire: Wire, tmp_path: Path) -> None:
    destination = tmp_path / "source"
    wire.addresses["second-media.invalid"] = ["127.0.0.1"]
    wire.replies = [_response(status="302 Found", headers=b"Location: https://second-media.invalid/item\r\n")]
    with pytest.raises(remote_media.RemoteMediaError):
        _download(destination)
    assert len(wire.connected) == 1
    assert not destination.exists()

    wire.connected.clear()
    redirect = _response(status="302 Found", headers=b"Location: /next\r\n")
    wire.replies = [redirect] * (remote_media.MAX_REDIRECTS + 2)
    with pytest.raises(remote_media.RemoteMediaError):
        _download(destination)
    assert len(wire.connected) == remote_media.MAX_REDIRECTS + 1 and len(wire.replies) == 1


@pytest.mark.parametrize("encoding", [b"identity", b"gzip"])
def test_byte_ceiling_applies_to_decoded_stream(encoding: bytes, wire: Wire, tmp_path: Path) -> None:
    body = b"x" * 130_000
    encoded = gzip.compress(body) if encoding == b"gzip" else body
    reply = _response(encoded, headers=b"Content-Encoding: " + encoding + b"\r\n")
    destination = tmp_path / "source"
    wire.replies = [reply, reply]
    assert _download(destination, limit=len(body)) == len(body)
    assert destination.read_bytes() == body
    with pytest.raises(remote_media.RemoteMediaTooLarge):
        _download(destination, limit=len(body) - 1)
    assert destination.stat().st_size <= len(body) - 1


def test_total_deadline_covers_slow_network_reads(
    wire: Wire, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire.delay = 0.5
    wire.replies = [[b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n", b"slow media"]]
    monkeypatch.setattr(remote_media, "TOTAL_SECONDS", 0.05)
    with pytest.raises(remote_media.RemoteMediaError) as refused:
        _download(tmp_path / "source")
    assert not str(refused.value)


def test_private_redirect_and_headers_stay_out_of_debug_traces(
    wire: Wire, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    canary = "private-redirect-query-canary"
    wire.replies = [
        _response(status="302 Found", headers=f"Location: /next?q={canary}\r\n".encode()),
        _response(b"media", headers=f"X-Source-Metadata: {canary}\r\n".encode()),
    ]
    with caplog.at_level(logging.DEBUG, logger="httpcore"):
        logging.getLogger("httpcore.http11").debug("trace before import")
        assert _download(tmp_path / "source") == 5
        logging.getLogger("httpcore.http11").debug("trace after import")
    assert "trace before import" in caplog.text and "trace after import" in caplog.text
    assert canary not in caplog.text
