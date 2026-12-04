"""Async client for a Buzz relay: HTTP bridge + authenticated WebSocket.

HTTP methods (:meth:`BuzzClient.post_event`, :meth:`send_message`,
:meth:`query`, :meth:`claim_invite`, …) need no connection. They share one
HTTP client, built at the first request with the environment's proxies and
certificates, and closed by :meth:`BuzzClient.aclose`. That client belongs
to the event loop and the process it was built in: a request from another
loop, or from a forked child, builds a new one. WebSocket methods
(:meth:`subscribe`, :meth:`publish`) require :meth:`connect` first — or use
the client as an async context manager, which closes both on exit::

    async with BuzzClient(relay_url, nsec) as bz:
        async for event in bz.subscribe_channel(channel_id):
            ...

Reconnection is intentionally left to the caller (e.g. RoomKit's SourceProvider
already owns reconnect/health); on a dropped socket, active subscriptions receive
a final ``closed`` and their iterators stop, and a :meth:`publish` still waiting
for its OK fails at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import uuid
import warnings
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import websockets

from . import _native
from .agents import verify_agent_profile

logger = logging.getLogger("buzzkit.client")

_AUTH_TIMEOUT = 20.0
_HTTP_TIMEOUT = 20.0
_OK_TIMEOUT = 20.0
# Inbound cap for frames *from* the relay. The relay's own inbound limit is
# 512 KiB by default (BUZZ_MAX_FRAME_BYTES); 1 MiB is its HTTP body limit.
_MAX_FRAME = 1 << 20
# Relays reject a huddle announcement unless its backing channel carries the
# relay's huddle TTL: 3600 s, or BUZZ_EPHEMERAL_TTL_OVERRIDE, which replaces
# whatever the client sends (block/buzz#6056).
_HUDDLE_TTL = 3600


def _running_owner() -> tuple[asyncio.AbstractEventLoop, int]:
    """The event loop and the process an HTTP client built now belongs to."""
    return asyncio.get_running_loop(), os.getpid()


def _checked(r: httpx2.Response) -> httpx2.Response:
    """Raise a readable error carrying the relay's response body on 4xx/5xx.

    The bridge explains rejections in the body (e.g. ``{"error": "invalid:
    edit target event not found"}``); a bare ``raise_for_status`` hides it.
    """
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP bridge error {r.status_code} on {r.url.path}: {r.text}")
    return r


def _to_http(relay_url: str) -> str:
    u = relay_url.rstrip("/")
    if u.startswith("wss://"):
        return "https://" + u[len("wss://") :]
    if u.startswith("ws://"):
        return "http://" + u[len("ws://") :]
    return u


def _to_ws(relay_url: str) -> str:
    u = relay_url.rstrip("/")
    if u.startswith("https://"):
        return "wss://" + u[len("https://") :]
    if u.startswith("http://"):
        return "ws://" + u[len("http://") :]
    return u


class BuzzClient:
    """A Buzz relay client, keyed by a single Nostr secret (agent identity)."""

    def __init__(self, relay_url: str, secret: str, *, auth_tag: str | None = None) -> None:
        self.relay_url = relay_url
        self._http = _to_http(relay_url)
        self._ws_url = _to_ws(relay_url)
        self._secret = secret
        self._auth_tag = auth_tag  # NIP-OA owner attestation (AUTH + profile)
        self.npub, self.pubkey_hex = _native.pubkey_from_secret(secret)
        self._verified_owner = self._verify_owner()  # attestations are immutable
        #: WebSocket close code from the last disconnect (``None`` while
        #: connected or never connected). 1012 means the relay is restarting
        #: (graceful drain): reconnect with backoff and dedupe replayed
        #: events by id after resubscribing. 1008 means the community was
        #: deleted: do not reconnect.
        self.close_code: int | None = None
        self._ws: Any = None
        self._reader: asyncio.Task | None = None
        self._auth_result: asyncio.Future | None = None
        self._auth_event_id: str | None = None
        self._subs: dict[str, asyncio.Queue] = {}
        self._pending_ok: dict[str, asyncio.Future] = {}
        self._http_client: httpx2.AsyncClient | None = None
        self._http_owner: tuple[asyncio.AbstractEventLoop, int] | None = None

    # ------------------------------------------------------------------ HTTP

    def _nip98(self, method: str, url: str, body: bytes | None) -> str:
        return _native.sign_nip98(self._secret, method, url, body)

    def _bridge(self) -> httpx2.AsyncClient:
        """The HTTP client every bridge request goes through: built at the
        first one, reading the environment's proxies and certificates then,
        and kept until :meth:`aclose`.

        Its connections belong to the event loop and the process it was
        built in, so a request from another loop, or from a forked child,
        builds a new client. The old one is dropped, not closed: closing it
        needs its own loop, and in a child it would act on connections the
        parent still uses.
        """
        owner = _running_owner()
        if self._http_client is None or self._http_owner != owner:
            self._http_client = httpx2.AsyncClient(timeout=_HTTP_TIMEOUT)
            self._http_owner = owner
        return self._http_client

    async def post_event(self, event_json: str) -> dict:
        """POST a signed event to the HTTP bridge (non-ephemeral kinds only).

        The bridge acknowledges before the event is fully indexed: a revision
        (edit/delete/reaction) sent immediately after its target can be
        rejected with "target event not found". Retrying is the caller's call.
        """
        url = f"{self._http}/events"
        body = event_json.encode("utf-8")
        headers = {
            "Authorization": self._nip98("POST", url, body),
            "Content-Type": "application/json",
        }
        return _checked(await self._bridge().post(url, content=body, headers=headers)).json()

    async def send_message(
        self,
        channel_id: str,
        content: str,
        mentions: list[str] | None = None,
        *,
        reply_to: str | None = None,
        reply_root: str | None = None,
    ) -> dict:
        """Build + post a channel chat message (kind 9).

        ``reply_to`` threads the message under that event id; for a nested
        reply also pass ``reply_root`` (the thread's root event id).
        """
        ev = _native.build_message_event(
            self._secret, channel_id, content, mentions, reply_to, reply_root
        )
        return await self.post_event(ev)

    async def react(self, target_event_id: str, emoji: str = "👍") -> dict:
        """React to an event (kind 7)."""
        ev = _native.build_reaction_event(self._secret, target_event_id, emoji)
        return await self.post_event(ev)

    async def remove_reaction(self, reaction_event_id: str) -> dict:
        """Delete one of our own reactions (kind 5) by its event id."""
        ev = _native.build_remove_reaction_event(self._secret, reaction_event_id)
        return await self.post_event(ev)

    async def edit_message(self, channel_id: str, target_event_id: str, content: str) -> dict:
        """Replace one of our own messages (kind 40003)."""
        ev = _native.build_edit_event(self._secret, channel_id, target_event_id, content)
        return await self.post_event(ev)

    async def delete_message(
        self, channel_id: str, target_event_id: str, *, reason: str | None = None
    ) -> dict:
        """Delete a message (kind 9005 tombstone). Management kind — needs
        :meth:`connect` first.

        ``reason`` (the room-facing ``public_reason``) marks the tombstone as
        a MODERATION action: the relay then requires channel owner/admin
        rights, and rejects it even for the message's own author. Omit it to
        delete your own message."""
        ev = _native.build_delete_message_event(self._secret, channel_id, target_event_id, reason)
        return await self.publish(ev)

    async def set_topic(self, channel_id: str, topic: str) -> dict:
        """Set a channel's topic (kind 9002). Needs :meth:`connect` first."""
        ev = _native.build_set_topic_event(self._secret, channel_id, topic)
        return await self.publish(ev)

    async def leave_channel(self, channel_id: str) -> dict:
        """Leave a channel (kind 9022). Needs :meth:`connect` first."""
        ev = _native.build_leave_event(self._secret, channel_id)
        return await self.publish(ev)

    async def set_profile(
        self,
        display_name: str,
        *,
        about: str | None = None,
        picture: str | None = None,
        auth_tag: str | None = None,
    ) -> dict:
        """Publish this identity's profile (kind 0) so it shows a name in Buzz.

        ``auth_tag`` defaults to the client's NIP-OA owner attestation, so a
        client constructed with one automatically shows as "managed by
        <owner>" in the Buzz desktop (which reads the tag from kind 0).
        """
        ev = _native.build_profile_event(
            self._secret,
            display_name=display_name,
            name=display_name,
            about=about,
            picture=picture,
            auth_tag=auth_tag if auth_tag is not None else self._auth_tag,
        )
        return await self.post_event(ev)

    async def join_channel(self, channel_id: str) -> dict:
        """Self-add as a bot member of a channel (NIP-29 kind 9000).

        Published over the WebSocket — NIP-29 management events are not accepted
        on the HTTP bridge — so :meth:`connect` must be called first. Required
        for the identity's messages to reach other channel members and for it to
        appear in mention autocomplete.
        """
        ev = _native.build_join_channel_event(self._secret, channel_id)
        return await self.publish(ev)

    async def start_huddle(
        self, parent_channel_id: str, *, name: str | None = None, ttl: int | None = None
    ) -> str:
        """Start a huddle in a channel; returns the ephemeral huddle channel id.

        Creates a private ephemeral channel (kind 9007, over the WebSocket —
        :meth:`connect` first) and posts the kind-48100 announcement to the
        parent channel. Join the audio with
        ``HuddleClient(..., huddle_id, parent_channel_id=parent_channel_id)``.

        ``ttl`` is deprecated and ignored: relays only accept a huddle whose
        backing channel carries their huddle TTL (3600 s, or an operator
        override that replaces the client's value), so buzzkit always sends
        3600.
        """
        if ttl is not None and ttl != _HUDDLE_TTL:
            warnings.warn(
                f"start_huddle(ttl={ttl}) is ignored: relays require a {_HUDDLE_TTL} s "
                "huddle channel; the parameter will be removed",
                DeprecationWarning,
                stacklevel=2,
            )
        huddle_id = str(uuid.uuid4())
        create_ev = _native.build_create_channel_event(
            self._secret,
            huddle_id,
            name or f"huddle-{huddle_id[:8]}",
            visibility="private",
            channel_type="stream",
            ttl=_HUDDLE_TTL,
        )
        result = await self.publish(create_ev)
        if not result["accepted"]:
            raise RuntimeError(f"huddle channel rejected: {result['message']}")
        started_ev = _native.build_huddle_started_event(self._secret, parent_channel_id, huddle_id)
        result = await self.publish(started_ev)
        if not result["accepted"]:
            raise RuntimeError(f"huddle announcement rejected: {result['message']}")
        return huddle_id

    async def publish_presence(self, status: str = "online") -> dict:
        """Announce presence (kind 20001, ephemeral) over the WebSocket.

        Cadence is the caller's job. Relays at buzz >= v0.5.x hold presence
        for a 180 s TTL and expect a heartbeat every 60 s; older relays used
        90 s / 30 s. When the relay version is unknown, 30 s is safe on both.
        """
        ev = _native.build_presence_event(self._secret, status)
        return await self.publish(ev)

    async def set_status(self, text: str, *, emoji: str | None = None) -> dict:
        """Publish a NIP-38 user status (kind 30315). Empty text clears it."""
        ev = _native.build_user_status_event(self._secret, text, emoji)
        return await self.post_event(ev)

    async def query(self, filters: list[dict]) -> list[dict]:
        """Run a NIP-01 REQ over the HTTP bridge; returns a list of events."""
        url = f"{self._http}/query"
        body = json.dumps(filters).encode("utf-8")
        headers = {
            "Authorization": self._nip98("POST", url, body),
            "Content-Type": "application/json",
        }
        data = _checked(await self._bridge().post(url, content=body, headers=headers)).json()
        return data if isinstance(data, list) else []

    async def list_channels(self) -> list[dict]:
        """List channel metadata (kind 39000) as ``{channel_id, name, event}``."""
        out = []
        for ev in await self.query([{"kinds": [39000], "limit": 500}]):
            tags = {t[0]: t[1] for t in ev.get("tags", []) if len(t) >= 2}
            out.append({"channel_id": tags.get("d"), "name": tags.get("name"), "event": ev})
        return out

    async def resolve_agent(self, name: str, owner_pubkey: str | None = None) -> list[dict]:
        """Resolve agents named ``name`` from an owner's managed-agent records.

        Mirrors upstream ``buzz users get --name X --owner …``: only kind-30177
        records authored by the owner are consulted (exact name match,
        case-insensitive), and each candidate's kind-0 profile must carry
        exactly one valid NIP-OA auth tag from that owner — cryptographically
        verified — to count as owned.

        ``owner_pubkey`` defaults to this client's own owner: the attesting
        pubkey of its NIP-OA auth tag, or its own pubkey without one. Returns
        one dict per candidate: ``{pubkey, verification, profile}`` plus
        ``owner_pubkey`` when ``verification == "verified"``.
        """
        owner = owner_pubkey or self.owner_pubkey_hex
        records = await self.query(
            [{"kinds": [_native.KIND_MANAGED_AGENT], "authors": [owner], "limit": 1000}]
        )
        pubkeys: set[str] = set()
        for ev in records:
            try:
                record_name = json.loads(ev.get("content", ""))["name"]
            except (json.JSONDecodeError, TypeError, KeyError):
                continue
            if not isinstance(record_name, str) or record_name.lower() != name.lower():
                continue
            d_tag = next((t[1] for t in ev.get("tags", []) if len(t) >= 2 and t[0] == "d"), "")
            if d_tag:
                pubkeys.add(d_tag)
        if not pubkeys:
            return []
        profiles = await self.query([{"kinds": [0], "authors": sorted(pubkeys), "limit": 1000}])
        by_author = {ev["pubkey"]: ev for ev in profiles if "pubkey" in ev}
        out = []
        for pk in sorted(pubkeys):
            profile = by_author.get(pk)
            if profile is None:
                verification = "missing_profile"
                content: dict = {}
            else:
                verification = verify_agent_profile(profile, owner)
                try:
                    content = json.loads(profile.get("content", "") or "{}")
                except json.JSONDecodeError:
                    content = {}
            entry = {"pubkey": pk, "verification": verification, "profile": content}
            if verification == "verified":
                entry["owner_pubkey"] = owner
            out.append(entry)
        return out

    @property
    def owner_pubkey_hex(self) -> str:
        """This identity's effective owner: its auth-tag attester, else itself.

        Declared, not proven — this reads the tag's owner field without
        verifying its signature. Anything that grants the owner privileges
        (e.g. honoring ``!shutdown``) must use :attr:`verified_owner_hex`.
        """
        if self._auth_tag is not None:
            return json.loads(self._auth_tag)[1]
        return self.pubkey_hex

    def _verify_owner(self) -> str | None:
        if self._auth_tag is None:
            return None
        try:
            return _native.verify_auth_tag(self._auth_tag, self.pubkey_hex)
        except ValueError as e:
            logger.warning("auth tag does not verify for this identity: %s", e)
            return None

    @property
    def verified_owner_hex(self) -> str | None:
        """The owner pubkey hex *proven* by this client's NIP-OA auth tag.

        The tag's Schnorr signature was verified against this client's own
        pubkey (:func:`verify_auth_tag`) at construction. ``None`` when the
        client has no auth tag or the tag does not verify — callers gating
        privileged actions (e.g. honoring ``!shutdown``) must treat ``None``
        as "no owner", never fall back to the unverified
        :attr:`owner_pubkey_hex`.
        """
        return self._verified_owner

    async def claim_invite(self, code_or_url: str) -> dict:
        """Redeem a relay invite: accept the join-policy (if any), then claim.

        Accepts a full ``.../invite/<code>`` URL or a bare code.
        """
        code = code_or_url.rsplit("/invite/", 1)[-1].strip().strip("/")
        c = self._bridge()
        policy = (await c.get(f"{self._http}/api/join-policy")).json().get("policy")
        receipt = None
        if policy:
            rp = await c.post(
                f"{self._http}/api/invites/accept-policy",
                json={
                    "code": code,
                    "policy_version": policy["version"],
                    "age_confirmed": True,
                },
            )
            receipt = _checked(rp).json()["receipt"]
        payload: dict = {"code": code}
        if receipt:
            payload["policy_receipt"] = receipt
        url = f"{self._http}/api/invites/claim"
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Authorization": self._nip98("POST", url, body),
            "Content-Type": "application/json",
        }
        rc = await c.post(url, content=body, headers=headers)
        return _checked(rc).json()

    # ------------------------------------------------------------- WebSocket

    async def __aenter__(self) -> BuzzClient:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def connect(self) -> None:
        """Open the WebSocket and complete the NIP-42 auth handshake.

        Raises ``RuntimeError`` as soon as the relay rejects the AUTH (e.g.
        ``restricted: not a relay member``) or closes the socket before
        accepting it, and ``TimeoutError`` when it never answers.
        """
        self.close_code = None
        self._auth_result = asyncio.get_running_loop().create_future()
        self._ws = await websockets.connect(self._ws_url, max_size=_MAX_FRAME)
        self._reader = asyncio.create_task(self._read_loop())
        try:
            await asyncio.wait_for(self._auth_result, timeout=_AUTH_TIMEOUT)
        except BaseException:
            await self.close()
            raise

    def _settle_auth(self, error: str | None) -> None:
        """Resolve the pending :meth:`connect` (no-op once settled)."""
        fut = self._auth_result
        if fut is None or fut.done():
            return
        if error is None:
            fut.set_result(None)
        else:
            fut.set_exception(RuntimeError(error))

    async def _read_loop(self) -> None:
        try:
            async for raw in self._ws:
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not msg:
                    continue
                typ = msg[0]
                if typ == "EVENT":
                    q = self._subs.get(msg[1])
                    if q is not None:
                        await q.put(("event", msg[2]))
                elif typ == "OK":
                    self._on_ok(msg)
                elif typ == "AUTH":
                    await self._on_auth_challenge(msg[1])
                elif typ == "EOSE":
                    q = self._subs.get(msg[1])
                    if q is not None:
                        await q.put(("eose", None))
                elif typ == "CLOSED":
                    q = self._subs.get(msg[1])
                    if q is not None:
                        await q.put(("closed", msg[2] if len(msg) > 2 else ""))
                elif typ == "NOTICE":
                    logger.warning("relay NOTICE: %s", msg[1] if len(msg) > 1 else "")
        except websockets.ConnectionClosed as e:
            close = e.rcvd or e.sent
            self.close_code = close.code if close else None
            logger.info("buzz websocket closed (code %s)", self.close_code)
        finally:
            self._settle_auth(
                f"connection closed before NIP-42 auth completed (code {self.close_code})"
            )
            self._settle_publishes(self._closed_before_answer())
            for q in self._subs.values():
                q.put_nowait(("closed", "connection lost"))

    def _closed_before_answer(self) -> str:
        return f"connection closed before the relay answered (code {self.close_code})"

    def _settle_publishes(self, error: str) -> None:
        """Fail every :meth:`publish` still waiting for its OK: no answer
        comes on a closed socket, so none waits out its timeout."""
        pending, self._pending_ok = self._pending_ok, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(RuntimeError(error))

    async def _on_auth_challenge(self, challenge: str) -> None:
        auth_ev = json.loads(
            _native.build_auth_event(self._secret, challenge, self._ws_url, self._auth_tag)
        )
        self._auth_event_id = auth_ev["id"]
        await self._ws.send(json.dumps(["AUTH", auth_ev]))

    def _on_ok(self, msg: list) -> None:
        event_id = msg[1]
        accepted = bool(msg[2]) if len(msg) > 2 else False
        message = msg[3] if len(msg) > 3 else ""
        if event_id == self._auth_event_id:
            if not accepted:
                logger.error("NIP-42 auth rejected: %s", message)
            self._settle_auth(None if accepted else f"NIP-42 auth rejected: {message}")
            return
        fut = self._pending_ok.pop(event_id, None)
        if fut is not None and not fut.done():
            fut.set_result((accepted, message))

    async def publish(self, event_json: str) -> dict:
        """Publish a signed event over the WebSocket and await the relay OK.

        Raises ``RuntimeError`` at once when the socket closes before the
        relay answered, and ``TimeoutError`` when no answer comes in 20 s.

        Use this for ephemeral kinds (20000–29999) which the HTTP bridge rejects.
        """
        if self._ws is None:
            raise RuntimeError("call connect() before publish()")
        if self._reader is not None and self._reader.done():
            raise RuntimeError(self._closed_before_answer())
        ev = json.loads(event_json)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending_ok[ev["id"]] = fut
        try:
            await self._ws.send(json.dumps(["EVENT", ev]))
            accepted, message = await asyncio.wait_for(fut, timeout=_OK_TIMEOUT)
        finally:
            if self._pending_ok.get(ev["id"]) is fut:
                del self._pending_ok[ev["id"]]
        return {"accepted": accepted, "event_id": ev["id"], "message": message}

    async def subscribe(
        self, filters: list[dict], *, sub_id: str = "sub", close_on_eose: bool = False
    ) -> AsyncIterator[dict]:
        """Subscribe with NIP-01 filters and async-iterate matching events."""
        if self._ws is None:
            raise RuntimeError("call connect() before subscribe()")
        q: asyncio.Queue = asyncio.Queue()
        self._subs[sub_id] = q
        await self._ws.send(json.dumps(["REQ", sub_id, *filters]))
        try:
            while True:
                kind, payload = await q.get()
                if kind == "event":
                    yield payload
                elif kind == "eose":
                    if close_on_eose:
                        break
                elif kind == "closed":
                    break
        finally:
            self._subs.pop(sub_id, None)
            # the socket may already be gone
            with contextlib.suppress(Exception):
                await self._ws.send(json.dumps(["CLOSE", sub_id]))

    async def subscribe_channel(
        self, channel_id: str, *, kinds: list[int] | None = None, **kw: Any
    ) -> AsyncIterator[dict]:
        """Subscribe to a channel's messages (default kind 9) via its h-tag."""
        f = {"kinds": kinds or [_native.KIND_STREAM_MESSAGE], "#h": [channel_id]}
        async for ev in self.subscribe([f], **kw):
            yield ev

    async def close(self) -> None:
        """Cancel the reader task and close the WebSocket.

        The WebSocket is closed even when the reader ended on an error,
        which is raised once it is. The HTTP client stays open for the
        bridge requests: :meth:`aclose` closes both.
        """
        try:
            if self._reader is not None:
                self._reader.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._reader
        finally:
            self._reader = None
            if self._ws is not None:
                await self._ws.close()
                self._ws = None

    async def aclose(self) -> None:
        """Close the WebSocket (:meth:`close`) and the HTTP client the bridge
        requests share. The HTTP client is closed even when :meth:`close`
        raises; a later bridge request builds a new one. An HTTP client built
        on another event loop, or in a parent process, is dropped unclosed
        (see :meth:`_bridge`)."""
        try:
            await self.close()
        finally:
            http_client, self._http_client = self._http_client, None
            if http_client is not None and self._http_owner == _running_owner():
                await http_client.aclose()
