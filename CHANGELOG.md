# Changelog

All notable changes to buzzkit are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- `BuzzClient`'s HTTP bridge requests (`post_event` and every method that
  posts, `query`, `claim_invite`) run on `httpx2` (≥ 2.14) in place of
  `httpx`, and share one HTTP client per `BuzzClient`: built at the first
  request, with the environment's proxies and certificates read then, and
  its connections kept alive between requests. Before, each request built
  a client of its own. A failed request raises `httpx2`'s exceptions
  (`httpx2.ConnectError`, `httpx2.InvalidURL`, …) where it raised
  `httpx`'s. Without `SSL_CERT_FILE` or `SSL_CERT_DIR`, certificates are
  verified against the system's store (`httpx2`'s default) where `httpx`
  used `certifi`'s.
- New `BuzzClient.aclose()`: closes the WebSocket, as `close()` does, and
  the HTTP client. Leaving `async with BuzzClient(...)` now calls it. A
  bridge request after it builds a new client. `close()` still closes the
  WebSocket alone, so a reconnect loop that calls it keeps the HTTP client.

### Fixed

- An IPv6 range in `NO_PROXY` (`fd00::/8`, common in corporate lists) no
  longer fails every bridge request: `httpx` refused to build a client
  with it (`InvalidURL: Invalid port: ':'`, encode/httpx#3221). `httpx2`
  reads IPv4 and IPv6 ranges and bracketed addresses (`[::1]`) in
  `NO_PROXY` as ranges and addresses.

## [0.3.2] — 2026-12-02

### Fixed

- `BuzzClient.publish` (and `join_channel`, `publish_presence`, every
  WebSocket publish) fails at once with `RuntimeError("connection closed
  before the relay answered (code …)")` when the socket closes before the
  relay's OK. It waited out its 20 s timeout and raised a `TimeoutError`
  with no message: the read loop settled the pending AUTH and the
  subscriptions on a close, not the pending publishes. A publish started
  once the socket is closed fails the same way, where it raised websockets'
  `ConnectionClosedError`; and a publish no longer leaves its wait behind
  when it fails or times out.
- `BuzzClient.close` closes the WebSocket when the read loop ended on an
  error, a frame it could not read (a JSON object, a missing field). It
  raised that error before closing, and left the socket open.

## [0.3.1] — 2026-10-01

### Security

- `nostr` 0.44.6 → 0.44.7, fixing RUSTSEC-2026-0225 through -0230 — among
  them resource exhaustion in NIP-98 authorization parsing and in NIP-44 v2
  decryption, both features buzzkit enables. `chacha20` 0.10.1 (yanked) →
  0.10.2.

### Changed

- Upstream `buzz-core`/`buzz-sdk` pin moves from `209536ade` (post-v0.5.3) to
  `5fdb2e536` (post-v0.5.26). Two visible effects:
  - `build_message_event` keeps a `p` tag mentioning the signer itself
    (block/buzz#4975); it was silently dropped before.
  - `verify_auth_tag` rejects uppercase-hex owner keys and signatures, as
    relays do.
- `start_huddle(ttl=...)` is deprecated and ignored (`DeprecationWarning` for
  any value but 3600). Relays now reject a huddle announcement unless its
  backing channel carries the relay's huddle TTL (block/buzz#6056) — 3600 s,
  or an operator override that replaces the client's value — so any other
  `ttl` failed after creating the channel.

### Fixed

- `connect()` raises `RuntimeError` as soon as the relay rejects the NIP-42
  auth (e.g. `restricted: not a relay member`) or closes the socket before
  accepting it, and closes the connection. It used to log the rejection and
  wait out the 20 s timeout. A relay that never answers still raises
  `TimeoutError`.

### Documented

- Owner commands: the README's check now verifies the event itself
  (`verify_event`) before trusting its content and author, as upstream
  `buzz-acp` does for every inbound event (block/buzz#7010).
- Close code **1008** means the community was deleted: do not reconnect
  (block/buzz#4425). 1012 still means a graceful restart.
- The 1 MiB WebSocket frame cap is buzzkit's receive limit; the relay's own
  inbound limit is 512 KiB by default.

## [0.3.0] — 2026-08-02

### Added

- **Owner control commands**: `parse_owner_command(event, agent_pubkey_hex)`
  matches the platform's owner commands (`!shutdown` / `!cancel` / `!rotate`)
  on the wire — kind 9, exact trimmed content, `p`-tag mention of the agent —
  mirroring upstream `buzz-acp`'s `is_owner_control_command` (`!shutdown
  please` is a regular message, ` !rotate ` is a command). Pure function, no
  I/O. `OWNER_COMMANDS` exported.
- **`BuzzClient.verified_owner_hex`**: the NIP-OA auth tag's attester,
  Schnorr-verified against the client's own pubkey at construction; `None`
  when the tag is absent or does not verify. This is the value that must gate
  privileged actions (e.g. honoring `!shutdown`).

### Documented

- `owner_pubkey_hex` is **declared, not proven** — it reads the tag's owner
  field without verifying the signature and must never gate privileged
  actions. The README's NIP-OA section shows both halves of the
  owner-command check.

## [0.2.1] — 2026-07-31

### Fixed

- **HTTP bridge errors are now readable**: a rejected bridge call previously
  raised a bare `400 Bad Request`; the relay's actual reason (e.g.
  `invalid: edit target event not found`) sat unread in the response body.
  `post_event`, `query`, and `claim_invite` now raise a `RuntimeError`
  carrying the status and body.

### Documented (relay contracts, verified live)

- `delete_message(reason=...)` is **moderation-only**: a kind-9005 tombstone
  carrying `public_reason` requires channel owner/admin rights and is
  rejected even for the message's own author. Omit `reason` to delete your
  own message.
- **The bridge acks before indexing**: an edit/delete sent immediately after
  its target can transiently fail with `target event not found`; retrying is
  the caller's call.

## [0.2.0] — 2026-07-31

### Added

- **Message lifecycle**: threaded replies
  (`send_message(..., reply_to=, reply_root=)`), `react` / `remove_reaction`
  (kinds 7/5), `edit_message` (kind 40003), `delete_message` (kind 9005
  tombstone, optional room-facing reason), `set_topic` (kind 9002),
  `leave_channel` (kind 9022).
- **Agent ownership (NIP-OA)**: `verify_auth_tag`, `verify_agent_profile`,
  and `BuzzClient.resolve_agent(name, owner)` — agent-by-name lookup scoped
  to the owner's kind-30177 managed-agent records, verified
  cryptographically (mirrors block/buzz#3178).
- **NIP-38 user status**: `build_user_status_event` / `BuzzClient.set_status`
  (kind 30315; blank text clears it).
- **Reconnect signals**: `BuzzClient.close_code` exposes the WebSocket close
  code; 1012 means the relay is restarting gracefully — back off gently and
  dedupe replayed events by id.

### Changed

- Upstream `buzz-core`/`buzz-sdk` pin moves from v0.4.23 to post-v0.5.3
  (`209536ade`); crate API delta is purely additive and picks up the IPv6
  SSRF hardening (block/buzz#2801) and kinds 30177/30178.
- `__version__` derives from package metadata instead of a hardcoded string.
- Behavior notes when upgrading: channel names are canonicalized upstream
  (leading `#` stripped; a name canonicalizing to empty raises `ValueError`);
  presence contract on buzz v0.5.x relays is a 60 s heartbeat against a
  180 s TTL (30 s stays safe on both relay generations); relay REQ pages cap
  at 1000 events and the advertised limit is now honest.

### Security

- `nostr` 0.44.4 → 0.44.6, fixing RUSTSEC-2026-0216 (remote DoS via a
  malformed NIP-44 payload; buzzkit enables `nip44`).

## [0.1.4] — 2026-07-23

### Changed

- **Huddle audio robustness**: all WebSocket I/O runs on a dedicated thread
  (caller event-loop stalls can no longer distort pacing); the paced sender
  never bursts (late frames are dropped and the clock realigned); silence is
  streamed between utterances so receiver jitter buffers see a continuous
  real-time timeline (Opus DTX keeps those packets tiny); Opus encode/decode
  release the GIL.

### Added

- `paced=False` mode: an external pacer (e.g. RoomKit's
  `OutboundAudioPacer`) owns the clock and the client just relays frames.
- Diagnostics examples: `huddle_wire_recorder.py` (join as a silent peer and
  record exactly what receivers get) and `analyze_audio_tap.py` (stage-by-
  stage timing analysis). These traced choppy huddle audio to a Buzz desktop
  playout bug (block/buzz#2652).
- CI enforces `ruff format` and `ty` type checking.

## [0.1.3] — 2026-07-23

### Added

- **Huddle voice**: `HuddleClient` (challenge → NIP-42 auth → joined
  handshake, real-time paced Opus send, roster tracking, barge-in), Rust
  `HuddleEncoder`/`HuddleDecoder` for the huddle v2 wire protocol (Opus
  48 kHz mono + 8-byte header), `BuzzClient.start_huddle()`, kind 9007/48100
  builders, and `set_profile(auth_tag=)` defaulting to the client's NIP-OA
  attestation.
- Self-contained wheels (static libopus) for Linux x86_64/aarch64
  (manylinux_2_28), macOS x86_64/arm64, and Windows x64.

## [0.1.2] — 2026-07-22

### Added

- **NIP-OA owner attestation**: `compute_auth_tag(owner_secret,
  agent_pubkey_hex, conditions)` (the owner attests the agent;
  self-attestation rejected), `build_auth_event(..., auth_tag=)`, and
  `BuzzClient(auth_tag=)` injecting the tag into AUTH and the profile.
- **Presence**: `build_presence_event` / `BuzzClient.publish_presence`
  (kind 20001, ephemeral, WebSocket-published).

## [0.1.1] — 2026-07-22

### Added

- **Channel self-join**: `join_channel` / `build_join_channel_event`
  (NIP-29 kind 9000, role `bot`). Builders allow self-tagging — `nostr`'s
  `EventBuilder` otherwise strips a `p` tag naming the event author, which
  made relays reject the self-join for a missing `p` tag.

## [0.1.0] — 2026-07-22

### Added

- Initial release. PyO3 bindings over Block's zero-I/O `buzz-core` /
  `buzz-sdk` crates: keypair generation, event building/signing/verification,
  NIP-42 auth events, NIP-98 HTTP auth — all synchronous, no tokio.
- Async `BuzzClient` (all I/O in Python): HTTP bridge (`query`,
  `list_channels`, `send_message`, `set_profile`, `claim_invite`,
  `post_event`) and authenticated WebSocket (`connect`, `subscribe`,
  `subscribe_channel`, `publish`, `close`).
- One abi3 (CPython ≥ 3.12) mixed wheel; MIT-licensed with Apache-2.0
  attribution (NOTICE) for the statically linked buzz crates.
