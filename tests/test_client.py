"""Offline tests for BuzzClient: HTTP bridge errors, auth handshake, huddle start."""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
import warnings

import buzzkit
import httpx2
import pytest
import websockets
from buzzkit.client import BuzzClient


async def test_post_event_surfaces_relay_error_body(monkeypatch):
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(400, json={"error": "invalid: edit target event not found"})

    real = httpx2.AsyncClient
    monkeypatch.setattr(
        httpx2,
        "AsyncClient",
        lambda **kw: real(transport=httpx2.MockTransport(handler), timeout=1),
    )
    nsec, _, _ = buzzkit.generate_keypair()
    bz = BuzzClient("wss://relay.example", nsec)
    ev = buzzkit.build_message_event(nsec, str(uuid.uuid4()), "x")
    with pytest.raises(RuntimeError, match="edit target event not found"):
        await bz.post_event(ev)


# ── One HTTP client per BuzzClient (local bridge) ────────────────────────────

_OK = b'{"accepted": true, "event_id": "e", "message": ""}'
_PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")


class _Bridge:
    """A local HTTP bridge: answers every request with an OK, keeps each
    connection alive, and counts the requests and the connections it took
    and saw closed."""

    def __init__(self) -> None:
        self.requests = 0
        self.connections = 0
        self.closed = 0
        self.all_closed = asyncio.Event()

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                lines = head.decode("latin-1").lower().split("\r\n")
                sized = [line for line in lines if line.startswith("content-length:")]
                await reader.readexactly(int(sized[0].split(":", 1)[1]) if sized else 0)
                self.requests += 1
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: %d\r\n\r\n%s" % (len(_OK), _OK)
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            self.closed += 1
            if self.closed == self.connections:
                self.all_closed.set()


@contextlib.asynccontextmanager
async def bridge():
    served = _Bridge()
    server = await asyncio.start_server(served.serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"ws://127.0.0.1:{port}", served
    finally:
        server.close()
        await server.wait_closed()


@pytest.fixture
def without_proxies(monkeypatch):
    """An environment that names no proxy and no NO_PROXY entry."""
    for name in _PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


async def test_bridge_requests_go_out_with_an_ipv6_range_in_no_proxy(without_proxies, monkeypatch):
    # httpx refused to build a client when NO_PROXY held an IPv6 range
    # (all://[fd00::/8]: "Invalid port: ':'"), so every bridge request failed.
    monkeypatch.setenv("NO_PROXY", "fd00::/8")
    nsec, _, _ = buzzkit.generate_keypair()
    async with bridge() as (url, served):
        bz = BuzzClient(url, nsec)
        try:
            for text in ("one", "two"):
                ev = buzzkit.build_message_event(nsec, str(uuid.uuid4()), text)
                answer = await asyncio.wait_for(bz.post_event(ev), 2)
                assert answer["accepted"] is True
        finally:
            await bz.aclose()
    assert served.requests == 2


async def test_one_http_client_serves_every_request_and_aclose_closes_it(without_proxies):
    nsec, _, _ = buzzkit.generate_keypair()
    async with bridge() as (url, served):
        bz = BuzzClient(url, nsec)
        for text in ("one", "two", "three"):
            ev = buzzkit.build_message_event(nsec, str(uuid.uuid4()), text)
            await asyncio.wait_for(bz.post_event(ev), 2)
        # close() is the WebSocket's alone (a reconnect loop calls it).
        await bz.close()
        await asyncio.wait_for(bz.query([{"kinds": [9], "limit": 1}]), 2)
        # One client: its kept-alive connection carries every request.
        assert (served.requests, served.connections) == (4, 1)
        await bz.aclose()
        # Nothing left open once the client is closed.
        await asyncio.wait_for(served.all_closed.wait(), 2)
        assert served.closed == 1


# ── WebSocket auth handshake (fake relay) ────────────────────────────────────


@contextlib.asynccontextmanager
async def serve(handler):
    server = await websockets.serve(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"ws://127.0.0.1:{port}"
    finally:
        server.close()
        await server.wait_closed()


async def _challenge_and_read_auth(ws) -> dict:
    await ws.send(json.dumps(["AUTH", "challenge-1"]))
    return json.loads(await ws.recv())[1]


async def test_connect_completes_on_accepted_auth():
    async def handler(ws):
        auth = await _challenge_and_read_auth(ws)
        await ws.send(json.dumps(["OK", auth["id"], True, ""]))
        await ws.wait_closed()

    nsec, _, _ = buzzkit.generate_keypair()
    async with serve(handler) as url:
        bz = BuzzClient(url, nsec)
        await asyncio.wait_for(bz.connect(), 2)
        await bz.close()


async def test_connect_fails_fast_on_rejected_auth():
    async def handler(ws):
        auth = await _challenge_and_read_auth(ws)
        await ws.send(json.dumps(["OK", auth["id"], False, "restricted: not a relay member"]))
        await ws.wait_closed()

    nsec, _, _ = buzzkit.generate_keypair()
    async with serve(handler) as url:
        bz = BuzzClient(url, nsec)
        # Well under the 20 s auth timeout: the rejection itself ends connect().
        with pytest.raises(RuntimeError, match="not a relay member"):
            await asyncio.wait_for(bz.connect(), 2)
        assert bz._ws is None


async def test_connect_fails_fast_when_closed_before_auth():
    async def handler(ws):
        await _challenge_and_read_auth(ws)
        await ws.close(code=1008, reason="community deleted")

    nsec, _, _ = buzzkit.generate_keypair()
    async with serve(handler) as url:
        bz = BuzzClient(url, nsec)
        with pytest.raises(RuntimeError, match="closed before NIP-42 auth"):
            await asyncio.wait_for(bz.connect(), 2)
        assert bz.close_code == 1008


async def test_a_publish_fails_fast_when_the_socket_closes_before_its_ok():
    async def handler(ws):
        auth = await _challenge_and_read_auth(ws)
        await ws.send(json.dumps(["OK", auth["id"], True, ""]))
        await ws.recv()  # the published event, never answered
        await ws.close(code=1011, reason="gone")

    nsec, _, _ = buzzkit.generate_keypair()
    async with serve(handler) as url:
        bz = BuzzClient(url, nsec)
        await asyncio.wait_for(bz.connect(), 2)
        event = buzzkit.build_presence_event(nsec, "online")
        # Well under the 20 s OK timeout: the closed socket ends the wait.
        with pytest.raises(
            RuntimeError, match=r"connection closed before the relay answered \(code 1011\)"
        ):
            await asyncio.wait_for(bz.publish(event), 2)
        await bz.close()


async def test_a_publish_after_the_socket_closed_fails_at_once():
    async def handler(ws):
        auth = await _challenge_and_read_auth(ws)
        await ws.send(json.dumps(["OK", auth["id"], True, ""]))
        await ws.close(code=1011, reason="gone")

    nsec, _, _ = buzzkit.generate_keypair()
    async with serve(handler) as url:
        bz = BuzzClient(url, nsec)
        await asyncio.wait_for(bz.connect(), 2)
        await asyncio.wait_for(bz._reader, 2)  # the relay's close was read
        event = buzzkit.build_presence_event(nsec, "online")
        with pytest.raises(RuntimeError, match=r"closed before the relay answered \(code 1011\)"):
            await asyncio.wait_for(bz.publish(event), 2)
        assert bz._pending_ok == {}
        await bz.close()


async def test_close_closes_the_socket_after_a_frame_the_reader_fails_on():
    closed: asyncio.Future = asyncio.get_running_loop().create_future()

    async def handler(ws):
        auth = await _challenge_and_read_auth(ws)
        await ws.send(json.dumps(["OK", auth["id"], True, ""]))
        await ws.send(json.dumps({"a": 1}))  # no list: the reader fails on it
        await ws.wait_closed()
        closed.set_result(ws.close_code)

    nsec, _, _ = buzzkit.generate_keypair()
    async with serve(handler) as url:
        bz = BuzzClient(url, nsec)
        await asyncio.wait_for(bz.connect(), 2)
        await asyncio.wait({bz._reader}, timeout=2)
        assert isinstance(bz._reader.exception(), KeyError)
        # The reader's error still reaches the caller, once the socket is closed.
        with pytest.raises(KeyError):
            await bz.close()
        assert await asyncio.wait_for(closed, 2) == 1000
        assert bz._ws is None


# ── start_huddle ─────────────────────────────────────────────────────────────


async def test_start_huddle_always_sends_the_relay_huddle_ttl(monkeypatch):
    nsec, _, _ = buzzkit.generate_keypair()
    bz = BuzzClient("wss://relay.example", nsec)
    published: list[dict] = []

    async def fake_publish(event_json: str) -> dict:
        published.append(json.loads(event_json))
        return {"accepted": True, "event_id": published[-1]["id"], "message": ""}

    monkeypatch.setattr(bz, "publish", fake_publish)
    parent = str(uuid.uuid4())
    with pytest.warns(DeprecationWarning, match="ttl=7200"):
        await bz.start_huddle(parent, ttl=7200)
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # the default and an explicit 3600 stay silent
        await bz.start_huddle(parent)
        await bz.start_huddle(parent, ttl=3600)

    created = [ev for ev in published if ev["kind"] == buzzkit.KIND_CREATE_CHANNEL]
    assert len(created) == 3
    for ev in created:
        assert ["ttl", "3600"] in ev["tags"]
