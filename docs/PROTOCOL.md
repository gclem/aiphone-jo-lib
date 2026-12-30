# JO-1MDW protocol reference

Technical reference of the messages used by `aiphone-jo`. It describes the
JO-1MDW (`HEADER.SYS 4`, `VER 1.2`) only.

## Overview

| Channel | Transport | Used for |
|---|---|---|
| LAN discovery | UDP broadcast, request to port 51711, replies on 51712 | finding a monitor in "add smartphone" mode |
| Local pairing | TLS 1.2 to the port announced by the monitor, JSON lines | pairing code, terminal registration |
| Cloud API | HTTPS `POST` with a JSON body, `https://<api origin>/<path>` | identity issuance, room info, unregistration |
| Cloud messaging | MQTT 3.1.1 over mutual TLS (AWS IoT), QoS 0 | control, monitoring, relay, ring |

All messages are JSON objects with a `HEADER` (always carrying `MID`, a
5-digit string) and, depending on the message, a `BODY`. Numbers sent in
`HEADER.SYS` and most identifiers are strings. `SID` is a timestamp
`YYYYMMDDhhmmss` followed by 6 digits of microseconds.

## LAN discovery

| Direction | MID | Body |
|---|---|---|
| terminal → broadcast | `01001` | none (`{"HEADER":{"MID":"01001","VER":"1.0"}}`) |
| monitor → terminal | `11001` | `RSLT`, `PORT` (TLS port), `SYS`, `SYSVER`, `IPADDR` |

`RSLT` 0 = accepted, 1 = retry, 2 = registration already in progress, 3 =
terminal limit reached. A monitor that accepted a first request answers
`RSLT 2` to repeated ones.

The official app (3.14, read statically) sends one `01001` at a time, every
500 ms and at most 6 times, stops at the first reply, then opens the TLS
connection and sends `01002` at once. `discover()` therefore stops repeating
`01001` once a monitor accepted and returns 0.3 s later.

## Local pairing (TLS, JSON lines)

The monitor presents a self-signed certificate; the official app does not
verify it. This library pins its SHA-256 fingerprint: a certificate that
differs from a pinned fingerprint gets nothing, and a fingerprint that is not
known yet must be approved by the user before `01003`. Frames are UTF-8 JSON
objects terminated by `\n` with `HEADER.VER` `"1.0"`.

`01002` has no body and is sent right after the TLS handshake, before that
approval. A monitor that accepted the discovery does not wait. Reported on a
JO-1MDW with firmware 4.10: every attempt in which `01002` came after a
broadcast discovery (3.5 s) and a fingerprint approved in a dialog ended with
a closed connection and no code, while the code was displayed when `01002`
was sent about 2.6 s after the start. The monitor's exact limit is not known.
The app has no way to resume a connection: every TLS connection follows a new
`01001`, which `PairingFlow.reconnect()` does too.

| Step | Request | Reply | Notes |
|---|---|---|---|
| Code request | `01002` | `11002` `{RSLT, OTPASS}` | the monitor displays a code; `OTPASS` is used for `/registClient` |
| Authentication | `01003` `{OTPASS: <displayed code>}` | `11003` `{RSLT}` | `RSLT` 1-2 wrong code, 3 expired |
| Terminal registration | `01005` `{CLIID, TERMNM, TERMTPC}` | `11005` `{RSLT}` | after `/registClient`; `TERMNM` ≤ 12 characters, `TERMTPC` = receive topic; `RSLT` 1 retry, 2 name too long, 3 name already used, 4 EULA not accepted |

After `11003 RSLT 2` and `11005 RSLT 2/3` the same connection can be reused to
retry the step; other errors require a new connection.

## Cloud API (HTTPS)

| Path | Request `BODY` | Reply `BODY` |
|---|---|---|
| `/registClient` | `OTPASS`, `OSKIND` (`"1"`), `SID`, `SYS`, `SYSVER` | `CLIID`, `URL` (MQTT endpoint), `CERT`, `SECKEY`, `RCVTPC`, `SNDTPC`, `SRVURL` (API origin), optional `SRVROOTCA`, `SYSVER` |
| `/getRoomInfo` | `CLIID`, `SYS`, `SID` | `MGMT` with parallel arrays `ID`, `KIND`, `NAME`, `CAMERA`, `KEY`, `PROP`, `PROCFLG` |
| `/deleteClientInfo` | `CLIID`, `SID`, `SYS` | `CLIID` |

A `/registClient` reply carrying both `SRVURL` and `SRVROOTCA` names the server
of another region: the official app (3.14, read statically) always starts with
`api-r1.jo.aiphone-app.net`, then registers again on that server with the same
`OTPASS`. `SRVURL` alone is the server in use. No such reply has been captured
yet.

Only HTTP 200 carries a usable reply. A camera entrance station has
`KIND` 5 and `CAMERA` 1.

## Cloud messaging (MQTT)

The terminal subscribes to its receive topic (`<monitor>/…/<client id>`) and to
the monitor-wide topic (the same without `/<client id>`), and publishes on its
send topic. Requests carry `CLIID`, `RCVTPC` (receive topic), `VER` `"1.2"`,
`SYS` `"4"` and `SID`.

### Control

| Request | Reply | Notes |
|---|---|---|
| `26031` get lock status (no `BODY`) | `27031` `{ENTNR, KEYINF[{KEYTP, KEYSTS}]}` | works at any time |
| `26021` unlock, output 1 (`AVID 0`, empty `BODY`) | `27021` `{REASON}` | only during a monitoring session (`RSLT 0`); outside one, ignored |
| `26121` option output, output 2 | `27121` | only during a monitoring session |
| `26032` lock | `27032` | untested |

The output commands carry no session `CID`: the message is the same inside
and outside a monitoring session, but a session is required. Checked on a
JO-1MDW:

- during a session, `26021` gets `RSLT 0` and operates the output;
- outside a session, with the stations accepting sessions, `26021` got no
  reply within 8 seconds and the output did not operate (twice);
- outside a session while the stations were refusing every `MNT_REQ` (486),
  `26021` got `27021` `RSLT 1` (`REASON 0`) and the output did not operate.

### Monitoring and door release

1. `30001` STA_RELAY_REQ with a fresh `CID` (client id + timestamp) and an SDP
   → `31001` (`RSLT 200`).
   The official app (3.14, read from its native libraries) sends a real offer
   here: its own certificate fingerprint, ICE credentials and local
   candidates, session-level `a=setup:actpass`, PCMU `sendonly`. `31001`
   carries the relay's answer in `BODY.SDP`; the app completes ICE then the
   DTLS handshake with it (as DTLS server: it only listens) within 13 s,
   **before** `23021`. On failure it clears its request queue: `23021` is
   never sent. The library does the same when given a `publisher_factory`
   (`aiphone_jo.publisher.AiortcRelayPublisher`); otherwise it sends a
   placeholder offer, which the relay accepts too.
2. `23021` MNT_REQ (`CKIND 1`, `TMID`/`TMKIND` of the camera station, same
   `CID`) → `24021` (`RSLT 200`; `486` = busy).
3. Door command (`26021` or `26121`), and/or media signaling:
   `30011` ADD_RCV_USER → `31011` with the relay's SDP offer, then `30012`
   UPDATE_RCV_USER with the terminal's SDP answer → `31012`.
4. Teardown: `30031` LEAVE_USER → `31031`, then `23003` DISCNCT_REQ
   (`REASON 16`) → `24003`.

About 60 s after `23021`, the station sends `23003` on the session `CID`; the
terminal answers `30031` then `24003` (`RSLT 200`). Without this answer the
next `23021` gets `486`, from every client, for much longer than a minute
(observed for over 20 minutes), while the indoor monitor itself still works.
This includes a session whose `MNT_REQ` reply never reached the terminal: the
station may have started it anyway.

Observed on a JO-1MDW after many sessions in a row: `480` first, then
`MNT_REQ` without any reply, then `486` to every client, including a newly
paired one, while the indoor monitor itself still showed the camera. A
`DISCNCT_REQ` sent right after giving up an `MNT_REQ` may get `481` (no such
session) if the station starts the session only afterwards. The result codes
match SIP's (200, 480, 481, 486, 603): the monitor handles a monitoring
session like a call. The block lasted from over an hour to several hours,
with no `23003` from the station, then cleared by itself. Restarting the
monitor has not been tried.

The relay is a Janus gateway: its offer is ICE-lite with PCMU audio and H264
video. All relay requests reuse the session `CID`; `PCLIID` is the `CLIID` of
the last successful reply.

### Incoming call (experimental)

| Event | Message |
|---|---|
| Ring | `23001` on the monitor-wide topic (`CID`, `CLIID` of the station, `DSP1`/`DSP2`, `CKIND`, `TMKIND`, `TMID`) |
| Cancelled by the station | `23004` (answer `24004 RSLT 200 REASON 16`, then `30031`, when the call was taken) |
| Ended | `23003` |
| Take the call | `30011`/`30012` (video), `24001` READY_NFY, `30021` ADD_SND_USER (microphone) → `31021`, `24002` REPLY → `25001`, `23008` CALL_STA_REQ `RSLT 200` → `24008` |
| Answered by another phone | `25001` whose `PCLIID` is another client, or `24002` `RSLT 200` from another client on the call `CID` |
| Decline | `23008` `RSLT 603`, then `30031` |
| Leave without answering | `30031` only (the call keeps ringing) |

`25001` (REP_RCV_NFY) answers a `24002` REPLY and names, in `PCLIID`, the
first client that answered the call. A client that was not first leaves the
relay (`30031`) without sending `23003`. The maximum ring and conversation
durations enforced by the station are unknown.
