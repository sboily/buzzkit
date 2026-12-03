"""Offline tests for BuzzClient: HTTP bridge errors, auth handshake, huddle start."""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
import warnings

import buzzkit
import httpx
import pytest
import websockets
from buzzkit.client import BuzzClient


async def test_post_event_surfaces_relay_error_body(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid: edit target event not found"})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), timeout=1),
    )
    nsec, _, _ = buzzkit.generate_keypair()
    bz = BuzzClient("wss://relay.example", nsec)
    ev = buzzkit.build_message_event(nsec, str(uuid.uuid4()), "x")
    with pytest.raises(RuntimeError, match="edit target event not found"):
        await bz.post_event(ev)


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
