# Changelog

All notable changes to `aiphone-jo` are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[semantic versioning](https://semver.org/).

## [Unreleased]

## [0.4.10] - 2026-12-30

### Fixed

- Pairing no longer keeps the monitor waiting. On a JO-1MDW with firmware
  4.10, pairing failed with `link_closed` before any code was displayed,
  whenever the code request came several seconds after the discovery
  (hass-aiphone-jo issue 94). As the official app does:
  - `PairingFlow.connect()` sends the code request (`01002`, which has no
    body) right after the TLS handshake, without waiting for the fingerprint
    to be approved. The monitor displays its code at once.
  - `discover()` stops repeating `01001` once a monitor accepted, and returns
    0.3 s later (new `settle` argument) instead of waiting for the timeout.
  - `PairingFlow.reconnect()` sends a new `01001` to the monitor before it
    connects, and uses the port of the new reply. Without a reply, the known
    address and port are used.

  This order comes from the code of the official app (3.14). It passes the
  test monitors of this repository and has not been tried on a real monitor
  yet.

### Changed

- `PairingFlow.connect()` leaves the flow at `AWAITING_TRUST` with the code
  already requested, or at `CODE_REQUESTED` when `expected_fingerprint`
  matches. `approve()` is still required before `authenticate()`, which sends
  nothing (and raises a `PairingError` with stage `trust`) until then. A
  certificate that differs from `expected_fingerprint` still gets nothing.
- `PairingFlow.request_code()` does nothing while a code is pending: callers
  that still call it after `approve()` keep working. `PairingStep.CONNECTED`
  is no longer reached.
- `PairingFlow.reconnect()` accepts `expected_fingerprint` and no longer needs
  an approved fingerprint: without one, the certificate is approved again.
- The `pair` command requests the code before asking to trust the certificate.

### Added

- Debug log of the pairing link, without address, fingerprint or code: TLS
  version and cipher suite, who closed the link and how long after the
  handshake and after the last message sent, and whether the link was dropped
  because of an unreadable message.

## [0.4.9] - 2026-12-23

### Fixed

- `regist_client` (and so `PairingFlow.register_cloud`) follows the server of
  another region: when the `/registClient` reply carries both `SRVURL` and
  `SRVROOTCA`, the same OTP is registered on that server, once, as the official
  app does. Such a reply was rejected as incomplete. Only `aiphone-app.net`
  servers are accepted. Based on the app's code, not yet seen on a real
  installation.

## [0.4.8] - 2026-12-14

### Added

- `publisher_factory` (`AiphoneJoClient`): each monitoring session opens a
  real publisher connection with `STA_RELAY_REQ` (30001), applies the relay's
  answer carried by `31001` and completes ICE then DTLS before `MNT_REQ`
  (23021), as the official app does. If it fails within 13 s, `MNT_REQ` is
  not sent, the relay room is left (`LEAVE_USER_REQ`) and `PublisherError`
  is raised. `AiortcRelayPublisher` (`aiphone_jo.publisher`, `media` extra)
  implements it with aiortc; `MonitorSession.publisher_trace` reports what it
  did (answer `a=setup`, ICE and DTLS durations, final state). Without a
  factory nothing changes.

## [0.4.7] - 2026-11-16

### Added

- History of the monitoring sessions opened by the client, with their
  status (`SessionRecord`, `SessionStatus`): starting, active, refused,
  abandoned, closed, ended by the station, cleaned. Each change emits a
  `SessionRecordEvent`; `session_history` returns them.
- `restore_sessions()` gives back the records stored before a restart.
  Unfinished sessions (abandoned, or starting or active when the client
  stopped) are closed again once each after each connection, and when the
  station answers busy, so that a session left open on the station no
  longer keeps it busy after a restart.
- The history is bounded: the last 20 ordinary sessions, the others up to 15
  days and at most 50.

## [0.4.6] - 2026-11-16

### Fixed

- `MNT_REQ` now waits up to 30 s for the station's answer
  (`monitor_reply_timeout`), instead of the usual 13 s. A busy monitor may
  answer late, and a request given up too early may still start a session
  that nobody closes, which keeps the station busy (486).
- When the station answers 486, the sessions this client gave up earlier
  (timeout, cancellation) are closed again (`LEAVE_USER_REQ`, `DISCNCT_REQ`),
  once each: one of them may be what keeps it busy. Only the sessions known
  since the client started are concerned.

## [0.4.5] - 2026-11-15

### Fixed

- The station's end of a monitoring session (`23003`) is now answered for
  every session this client opened, including one that already ended
  locally or whose `MNT_REQ` was given up (timeout, cancellation) but that
  the station started anyway. Unanswered, the station refused every new
  session with 486 (`StationBusyError`), for much longer than a minute.
- A `MNT_REQ` reply (`24021` `RSLT 200`) arriving after the caller gave up
  now closes the session it started (`LEAVE_USER_REQ` then `DISCNCT_REQ`).
- Sessions of other clients are still left alone.

### Changed

- The README is shorter: what the library does, its status, features,
  installation and a quick start. The details moved to guides in `docs/`
  (pairing, cloud client, video, calls). The roadmap is removed.

## [0.4.4] - 2026-11-14

### Fixed

- A monitoring session whose `MNT_REQ` is cancelled while waiting for the
  station (for example a caller that gives up after a timeout) is now fully
  closed (`LEAVE_USER_REQ` then `DISCNCT_REQ`). The station answered 486
  (`StationBusyError`) to every new `MNT_REQ` for about a minute.

## [0.4.3] - 2026-11-11

### Fixed

- A lost MQTT connection is logged as `MQTT connection lost: <reason>`
  instead of repeating the prefix (`MQTT connection lost: MQTT connection
  lost: ...`). `ConnectionStateEvent.error` holds the reason only.

## [0.4.2] - 2026-11-11

### Fixed

- `discover()` waits for its receive socket to be closed before returning, so
  that a new discovery started right away (for example `aiphone-jo pair --wait`
  while the monitor is not yet in *add smartphone* mode) no longer fails with
  "Address already in use" on UDP 51712.

## [0.4.1] - 2026-10-26

### Added

- `CallSession.withdraw()`: leave the relay of a ringing call (30031 only)
  without answering or declining it, for example after grabbing a picture of
  the visitor.

### Deprecated

- `CallSession._withdraw()`, replaced by `withdraw()`.

### Fixed

- A ringing call whose ring timeout elapsed while it was engaged now expires
  when the client leaves it.

## [0.4.0] - 2026-10-26

### Added

- `AiphoneJoClient.answer_call(call, negotiate, *, talk=None)` (experimental):
  full pick-up sequence (30011/30012, 24001, optional 30021/31021 through
  `talk(send_offer)`, 24002 → 25001, 23008 → 24008), usable as an async
  context manager that hangs up on exit, with a guaranteed teardown on error.
- `CallEndReason`, `IncomingCall.end_reason` and `CallUpdatedEvent.reason`:
  answered elsewhere, ended or cancelled by the station, expired, rejected,
  ended by this client.
- `CallStatus.ANSWERED_ELSEWHERE`, `CallSession.first_answer`,
  `CallEndedError` and `CallAnsweredElsewhereError`.
- `aiphone_jo.sdp.extract_section()`: reduce an offer to one media section and
  rebuild the complete answer with the other sections rejected;
  `media_sections()` and `MediaSection` describe the sections of an SDP.

### Changed

- `answer_call()` returns an `AnswerCall` object; `await client.answer_call()`
  still returns the `CallSession` as before.
- A ringing call now ends with `answered_elsewhere` when another phone
  answers it, instead of staying `ringing` until it is cancelled.
- Requests still waiting on a call fail at once with `CallEndedError` when the
  call ends.

## [0.3.0] - 2026-10-26

### Added

- Optional video support, `media` extra (aiortc and Pillow, experimental):
  `AiphoneJoClient.snapshot()` (JPEG) and `AiphoneJoClient.video_stream()`
  (`frames()`, `latest_jpeg()`, automatic session renewal), with
  `MediaUnavailableError` and `MediaTimeoutError`.
- `AiphoneJoClient.live_monitor()` / `LiveMonitor`: monitoring session renewed
  automatically, with an `async (offer_sdp) -> answer_sdp` negotiation callback
  and no media dependency.
- `aiphone_jo.sdp.normalize_mids()`: numeric mids for WebRTC servers that need
  them, with a `restore()` function for the answer.
- `AiphoneJoClient(camera_terminal=...)` and `start_camera_session()`: default
  camera station, or the first non-busy one from `/getRoomInfo`.

## [0.2.2] - 2026-10-26

### Added

- `Output` enum (`Output.UNLOCK` = lock output 1, `Output.OPTION` = lock
  output 2) with `Output.number`, `Output.from_number()` and `Output.coerce()`;
  `open_door()` and `RelaySession.open()` also accept `1` and `2`.
- CLI: `aiphone-jo open --output 1|2`.
- Both lock outputs and the session teardown are verified on a JO-1MDW.

### Changed

- Lock outputs are described as output 1 (unlock) and output 2 (option
  output); their effect depends on the installation. The documentation no
  longer refers to "large" or "small" openings.
- `open_door()` and `RelaySession.open()` take `output` as first argument.

### Deprecated

- `Gate` (alias of `Output`; `Gate.MAIN` is `Output.UNLOCK`), the `gate=`
  keyword of `open_door()` / `RelaySession.open()`, and the CLI options
  `open --big` / `open --small` (hidden; use `--output 1` / `--output 2`).

## [0.2.1] - 2026-10-26

### Added

- Protocol reference in `docs/PROTOCOL.md`, `ROADMAP.md` and `CONTRIBUTING.md`.

### Changed

- The default terminal display name sent with `monitor_req` (when no terminal
  name is known) is now `aiphone-jo`.
- `Terminal.ent_key_type_label` returns `lockable` / `unlockable`.
- Documentation and docstrings rewritten to describe the protocol behaviour.

### Removed

- The undocumented `aiphone_jo.mid` module (it was not part of the public API).

## [0.2.0] - 2026-10-26

### Added

- `unregister()` (`/deleteClientInfo`, idempotent) and `PairingFlow.cancel()`
  (experimental).
- Typed pairing failures: `PairingStage`, stable `PairingFailureReason`
  values, `mid`, `rslt`, `hint` and `retry_same_connection` on every
  `PairingError`; `IncompatibleVersionError` (70002), `PairingLinkClosedError`,
  `PairingTimeoutError`, `PairingCloudError` (71001); public tables
  `PAIRING_RSLT_REASONS`, `PAIRING_HINTS`, `RETRY_ON_SAME_CONNECTION`.
- `PairingFlow.reconnect()`, retry of a wrong code or rejected name on the same
  connection, `register_terminal(name, auto_rename=...)`, `approved_fingerprint`.
- Discovery reports 11001 refusals (`DiscoveredMonitor.rslt`,
  `include_refused=True`, or `PairingRejectedError`).
- `CloudCredentials.to_storage()` / `from_storage()` (`schema`, migration of
  0.1.0 data, unknown keys ignored), `is_expired()`, `monitor_id`, and
  `CredentialsExpiredError`.
- `CloudAuthError` when the cloud refuses the identity; automatic reconnection
  stops and `ConnectionStateEvent.auth_failed` is set.
- `aiphone-jo unregister` command.

### Changed

- `CloudCredentials.expires` is always set; `CloudApiError` has a `kind`.
- `/getRoomInfo` HTTP 401/403 raise `CloudAuthError`.
- `DiscoveryError` is now a `PairingError`.

### Deprecated

- `CloudCredentials.as_dict()`: use `to_storage()`.

## [0.1.0] - 2026-10-26

### Added

- LAN discovery, pinned-TLS local pairing (`PairingFlow`), `/registClient`,
  `/getRoomInfo`.
- `CloudCredentials` validation and serialization, non-blocking SSL context.
- MQTT client with automatic reconnection and monitor-wide topic subscription.
- Door release (`open_door`, lock outputs 1 and 2), lock status,
  monitoring sessions with Janus SDP signaling, automatic answer to the
  station-side end of session.
- Doorbell tracking and call answering (experimental).
- Log redaction and the `aiphone-jo` command line tool.
