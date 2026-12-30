"""Local TLS pairing against a loopback TLS server."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import socket
import ssl
import tempfile
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from aiphone_jo import (
    DiscoveredMonitor,
    IncompatibleVersionError,
    PairingCloudError,
    PairingError,
    PairingFailureReason,
    PairingFlow,
    PairingLinkClosedError,
    PairingRejectedError,
    PairingStage,
    PairingStep,
    ResponseTimeoutError,
    UntrustedPeerError,
    inspect_peer,
)
from aiphone_jo import pairing as pairing_module
from aiphone_jo._util import format_fingerprint
from aiphone_jo.exceptions import DiscoveryError, PairingTimeoutError, ProtocolError
from aiphone_jo.frames import JsonLinesDecoder, Message, frame
from aiphone_jo.pairing import LocalLink

from .conftest import CLIENT_ID, RECV_TOPIC, Pki
from .test_cloud_api import FakeSession, regist_payload

Handler = Callable[[Message], list[bytes]]
REPLIES = {"01002": "11002", "01003": "11003", "01005": "11005"}
CLOSE = b"__close__"


def flow_step(flow: PairingFlow) -> PairingStep:
    return flow.step


@pytest.fixture(autouse=True)
def rediscoveries(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace the UDP discovery of reconnect(): same monitor, addresses recorded."""
    addresses: list[str] = []

    async def same_monitor(monitor: DiscoveredMonitor) -> DiscoveredMonitor:
        addresses.append(monitor.address)
        return monitor

    monkeypatch.setattr(pairing_module, "_rediscover", same_monitor)
    return addresses


def default_handler(message: Message) -> list[bytes]:
    mid = REPLIES.get(message["HEADER"]["MID"])
    if mid is None:
        return []
    body: dict[str, Any] = {"RSLT": 0}
    if mid == "11002":
        body["OTPASS"] = "temporary-otp"
    return [frame(mid, body)]


class TlsMonitor:
    def __init__(self, pki: Pki, handler: Handler) -> None:
        self.pki = pki
        self.handler = handler
        self.seen: list[Message] = []
        self.received_bytes = 0
        self.port = 0
        self._server: asyncio.Server | None = None
        self._writers: list[asyncio.StreamWriter] = []

    @property
    def fingerprint(self) -> str:
        return format_fingerprint(hashlib.sha256(self.pki.der).digest())

    def context(self) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        with tempfile.TemporaryDirectory() as directory:
            cert, key = Path(directory, "c.pem"), Path(directory, "k.pem")
            cert.write_text(self.pki.cert_pem)
            key.write_text(self.pki.key_pem)
            context.load_cert_chain(cert, key)
        return context

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.append(writer)
        decoder = JsonLinesDecoder()
        with contextlib.suppress(Exception):
            while chunk := await reader.read(4096):
                self.received_bytes += len(chunk)
                for message in decoder.push(chunk):
                    self.seen.append(message)
                    for reply in self.handler(message):
                        if reply == CLOSE:
                            writer.close()
                            return
                        # Fragmented write.
                        writer.write(reply[:11])
                        await writer.drain()
                        await asyncio.sleep(0.005)
                        writer.write(reply[11:])
                        await writer.drain()
        writer.close()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0, ssl=self.context())
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for writer in self._writers:
            writer.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()


@contextlib.asynccontextmanager
async def tls_monitor(pki: Pki, handler: Handler = default_handler) -> AsyncIterator[TlsMonitor]:
    monitor = TlsMonitor(pki, handler)
    await monitor.start()
    try:
        yield monitor
    finally:
        await monitor.stop()


async def test_inspection_sends_no_application_data(pki: Pki) -> None:
    async with tls_monitor(pki) as monitor:
        peer = await inspect_peer("127.0.0.1", monitor.port)
        await asyncio.sleep(0.05)
    assert peer.fingerprint == monitor.fingerprint
    assert peer.protocol == "TLSv1.2"
    assert peer.subject == {"CN": "localhost"}
    assert monitor.seen == []


async def test_pinned_link_handles_fragmented_frames(pki: Pki) -> None:
    async with tls_monitor(pki) as monitor:
        link = LocalLink()
        try:
            await link.connect("127.0.0.1", monitor.port, fingerprint=monitor.fingerprint.lower())
            assert link.connected
            reply = await link.request("01002", None, "11002")
            assert reply["BODY"]["OTPASS"] == "temporary-otp"
            await link.request("01003", {"OTPASS": "user-code"}, "11003")
            await link.request(
                "01005", {"CLIID": "client", "TERMNM": "Web", "TERMTPC": "own/topic"}, "11005"
            )
        finally:
            await link.close()
    assert monitor.seen[1]["BODY"]["OTPASS"] == "user-code"
    assert monitor.seen[2]["BODY"]["TERMTPC"] == "own/topic"
    assert not link.connected


async def test_wrong_pin_fails_before_sending_anything(pki: Pki) -> None:
    async with tls_monitor(pki) as monitor:
        link = LocalLink()
        with pytest.raises(UntrustedPeerError, match="No message was sent") as err:
            await link.connect("127.0.0.1", monitor.port, fingerprint="00" * 32)
        await asyncio.sleep(0.05)
    assert err.value.peer.fingerprint == monitor.fingerprint
    assert monitor.received_bytes == 0
    assert not link.connected


async def test_rejected_result_and_timeout(pki: Pki) -> None:
    def handler(message: Message) -> list[bytes]:
        if message["HEADER"]["MID"] == "01003":
            return [frame("11003", {"RSLT": 2})]
        return []

    async with tls_monitor(pki, handler) as monitor:
        link = LocalLink()
        await link.connect("127.0.0.1", monitor.port, fingerprint=monitor.fingerprint)
        with pytest.raises(PairingRejectedError, match="RSLT=2") as err:
            await link.request("01003", {"OTPASS": "wrong"}, "11003")
        assert err.value.hint == "authentication failed: wrong code"
        assert err.value.reason is PairingFailureReason.WRONG_CODE
        with pytest.raises(ResponseTimeoutError, match="No 11002"):
            await link.request("01002", None, "11002", timeout=0.05)
        assert not link.connected
        with pytest.raises(PairingLinkClosedError, match="Connect"):
            await link.request("01002", None, "11002")


async def test_connection_errors_are_classified() -> None:
    link = LocalLink()
    with pytest.raises(PairingLinkClosedError) as refused:
        await link.connect("127.0.0.1", _closed_port(), fingerprint="00" * 32, timeout=1)
    assert refused.value.reason is PairingFailureReason.LINK_CLOSED

    async def not_tls(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"HTTP/1.0 400 Bad Request\r\n\r\n" * 20)
        await writer.drain()
        await asyncio.sleep(0.2)
        writer.close()

    server = await asyncio.start_server(not_tls, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        with pytest.raises(PairingError) as handshake:
            await link.connect("127.0.0.1", port, fingerprint="00" * 32, timeout=2)
    finally:
        server.close()
    assert handshake.value.reason is PairingFailureReason.TLS_FAILED
    assert handshake.value.stage is PairingStage.TLS
    with pytest.raises(PairingError, match="fingerprint or a trust decision"):
        await link.connect("127.0.0.1", 1)


async def test_pairing_flow_end_to_end(pki: Pki) -> None:
    taken = {"count": 1}

    def handler(message: Message) -> list[bytes]:
        if message["HEADER"]["MID"] == "01005" and taken["count"]:
            taken["count"] -= 1
            return [frame("11005", {"RSLT": 3})]
        return default_handler(message)

    session = FakeSession(payload=regist_payload(pki))
    async with tls_monitor(pki, handler) as monitor:
        target = DiscoveredMonitor("127.0.0.1", monitor.port, 4, "00:00")
        async with PairingFlow(session) as flow:  # type: ignore[arg-type]
            peer = await flow.connect(target)
            # The code is requested with the handshake, before the approval.
            assert flow.step is PairingStep.AWAITING_TRUST
            assert [m["HEADER"] for m in monitor.seen] == [{"MID": "01002", "VER": "1.0"}]
            assert "BODY" not in monitor.seen[0]
            with pytest.raises(PairingError, match="Approve the monitor certificate") as early:
                await flow.authenticate("4321")
            assert (early.value.stage, early.value.reason) == (
                PairingStage.TRUST,
                PairingFailureReason.INVALID_STATE,
            )
            with pytest.raises(UntrustedPeerError):
                flow.approve("00" * 32)
            with pytest.raises(PairingError, match="Approve the monitor certificate"):
                await flow.authenticate("4321")
            await asyncio.sleep(0.05)
            assert len(monitor.seen) == 1  # no 01003 without an approved certificate
            flow.approve(peer.fingerprint)
            assert flow_step(flow) is PairingStep.CODE_REQUESTED
            await flow.request_code()  # no second 01002 while a code is pending
            await flow.authenticate("4321")
            cloud = await flow.register_cloud()
            credentials = await flow.register_terminal("HomeAssist")
    assert cloud.client_id == CLIENT_ID
    assert session.calls[0]["json"]["BODY"]["OTPASS"] == "temporary-otp"
    assert session.calls[0]["json"]["BODY"]["SYSVER"] == "00:00"
    registrations = [m["BODY"] for m in monitor.seen if m["HEADER"]["MID"] == "01005"]
    assert registrations[0] == {"CLIID": CLIENT_ID, "TERMNM": "HomeAssist", "TERMTPC": RECV_TOPIC}
    assert registrations[1]["TERMNM"].startswith("HomeAssis-")
    assert len(registrations[1]["TERMNM"]) <= 12
    assert credentials.term_name == registrations[1]["TERMNM"]
    assert flow_step(flow) is PairingStep.COMPLETED
    assert [m["HEADER"]["MID"] for m in monitor.seen] == ["01002", "01003", "01005", "01005"]


async def test_pairing_flow_with_known_fingerprint(pki: Pki) -> None:
    async with tls_monitor(pki) as monitor:
        target = DiscoveredMonitor("127.0.0.1", monitor.port)
        async with PairingFlow(FakeSession()) as flow:  # type: ignore[arg-type]
            await flow.connect(target, expected_fingerprint=monitor.fingerprint)
            assert flow.step is PairingStep.CODE_REQUESTED
            assert [m["HEADER"]["MID"] for m in monitor.seen] == ["01002"]
            await flow.authenticate("1234")
        received = monitor.received_bytes
        async with PairingFlow(FakeSession()) as flow:  # type: ignore[arg-type]
            with pytest.raises(UntrustedPeerError):
                await flow.connect(target, expected_fingerprint="11" * 32)
            await asyncio.sleep(0.05)
        # A certificate that differs from the pinned one gets nothing, not even 01002.
        assert monitor.received_bytes == received


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
    return port


def scripted(results: dict[str, list[int]]) -> Callable[[Message], list[bytes]]:
    """Handler answering each MID with the next RSLT of ``results`` (then 0)."""

    def handler(message: Message) -> list[bytes]:
        mid = message["HEADER"]["MID"]
        queue = results.get(mid, [])
        rslt = queue.pop(0) if queue else 0
        if rslt == -1:
            return [CLOSE]
        if mid == "01002" and rslt == 0:
            return [frame("11002", {"RSLT": 0, "OTPASS": "temporary-otp"})]
        return [frame(REPLIES[mid], {"RSLT": rslt})]

    return handler


async def _flow_until(flow: PairingFlow, monitor: TlsMonitor, step: PairingStep) -> None:
    await flow.connect(
        DiscoveredMonitor("127.0.0.1", monitor.port, 4, "00:00"),
        expected_fingerprint=monitor.fingerprint,
    )
    if step is PairingStep.CODE_REQUESTED:
        return
    await flow.authenticate("1234")
    if step is PairingStep.AUTHENTICATED:
        return
    await flow.register_cloud()


async def test_wrong_code_can_be_retried_on_the_same_connection(pki: Pki) -> None:
    async with tls_monitor(pki, scripted({"01003": [2]})) as monitor:
        async with PairingFlow(FakeSession()) as flow:  # type: ignore[arg-type]
            await _flow_until(flow, monitor, PairingStep.CODE_REQUESTED)
            with pytest.raises(PairingRejectedError) as err:
                await flow.authenticate("0000")
            assert (err.value.stage, err.value.mid, err.value.rslt, err.value.reason) == (
                PairingStage.AUTHENTICATION,
                "11003",
                2,
                PairingFailureReason.WRONG_CODE,
            )
            assert err.value.retry_same_connection
            assert "wrong code" in str(err.value)
            assert flow.connected
            assert flow_step(flow) is PairingStep.CODE_REQUESTED
            await flow.authenticate("1234")
            assert flow_step(flow) is PairingStep.AUTHENTICATED


async def test_expired_code_closes_and_reconnect_resumes(
    pki: Pki, rediscoveries: list[str]
) -> None:
    async with tls_monitor(pki, scripted({"01003": [3]})) as monitor:
        async with PairingFlow(FakeSession()) as flow:  # type: ignore[arg-type]
            with pytest.raises(PairingError, match="Nothing to reconnect"):
                await flow.reconnect()
            assert rediscoveries == []
            with pytest.raises(PairingError) as wrong_step:
                await flow.authenticate("1234")
            assert wrong_step.value.reason is PairingFailureReason.INVALID_STATE
            await _flow_until(flow, monitor, PairingStep.CODE_REQUESTED)
            with pytest.raises(PairingRejectedError) as err:
                await flow.authenticate("1234")
            assert err.value.reason is PairingFailureReason.CODE_EXPIRED
            assert not err.value.retry_same_connection
            assert not flow.connected
            assert flow_step(flow) is PairingStep.IDLE
            with pytest.raises(PairingLinkClosedError, match="reconnect"):
                await flow.authenticate("1234")
            await flow.reconnect()
            assert rediscoveries == ["127.0.0.1"]
            assert flow_step(flow) is PairingStep.CODE_REQUESTED
            assert flow.approved_fingerprint == monitor.fingerprint
            await flow.authenticate("1234")
    assert [m["HEADER"]["MID"] for m in monitor.seen] == ["01002", "01003", "01002", "01003"]


@pytest.mark.parametrize(
    ("rslt", "reason", "retry"),
    [
        (2, PairingFailureReason.NAME_TOO_LONG, True),
        (3, PairingFailureReason.NAME_ALREADY_USED, True),
        (4, PairingFailureReason.EULA_NOT_ACCEPTED, False),
        (1, PairingFailureReason.RETRY, False),
    ],
)
async def test_terminal_registration_failures(
    pki: Pki, rslt: int, reason: PairingFailureReason, retry: bool
) -> None:
    session = FakeSession(payload=regist_payload(pki))
    async with tls_monitor(pki, scripted({"01005": [rslt]})) as monitor:
        async with PairingFlow(session) as flow:  # type: ignore[arg-type]
            await _flow_until(flow, monitor, PairingStep.CLOUD_REGISTERED)
            with pytest.raises(PairingRejectedError) as err:
                await flow.register_terminal("Home", auto_rename=False)
            assert (err.value.stage, err.value.mid, err.value.rslt, err.value.reason) == (
                PairingStage.TERMINAL_REGISTRATION,
                "11005",
                rslt,
                reason,
            )
            assert err.value.retry_same_connection is retry
            assert flow.connected is retry
            if retry:
                credentials = await flow.register_terminal("Hall", auto_rename=False)
                assert credentials.term_name == "Hall"


async def test_monitor_closing_the_link_is_reported(pki: Pki) -> None:
    async with tls_monitor(pki, scripted({"01002": [-1]})) as monitor:
        async with PairingFlow(FakeSession()) as flow:  # type: ignore[arg-type]
            with pytest.raises(PairingLinkClosedError) as err:
                await _flow_until(flow, monitor, PairingStep.CODE_REQUESTED)
            assert (err.value.stage, err.value.reason) == (
                PairingStage.CODE_REQUEST,
                PairingFailureReason.LINK_CLOSED,
            )
            assert flow_step(flow) is PairingStep.IDLE
            with pytest.raises(PairingLinkClosedError):
                await flow.request_code()
            await flow.reconnect(expected_fingerprint=monitor.fingerprint)
            assert flow_step(flow) is PairingStep.CODE_REQUESTED


async def test_timeout_is_typed(pki: Pki) -> None:
    async with tls_monitor(pki, lambda message: []) as monitor:
        link = LocalLink()
        await link.connect("127.0.0.1", monitor.port, fingerprint=monitor.fingerprint)
        with pytest.raises(PairingTimeoutError) as err:
            await link.request(
                "01002", None, "11002", timeout=0.05, stage=PairingStage.CODE_REQUEST
            )
        assert (err.value.reason, err.value.mid, err.value.stage) == (
            PairingFailureReason.TIMEOUT,
            "11002",
            PairingStage.CODE_REQUEST,
        )


async def test_incompatible_or_refused_monitor_is_rejected_before_tls() -> None:
    async with PairingFlow(FakeSession()) as flow:  # type: ignore[arg-type]
        with pytest.raises(IncompatibleVersionError) as err:
            await flow.connect(DiscoveredMonitor("127.0.0.1", 1, 2, "00:00"))
        assert (err.value.mid, err.value.rslt, err.value.reason) == (
            "70002",
            1,
            PairingFailureReason.INCOMPATIBLE_VERSION,
        )
        with pytest.raises(PairingRejectedError) as refused:
            await flow.connect(DiscoveredMonitor("127.0.0.1", 0, 4, None, rslt=3))
        assert refused.value.reason is PairingFailureReason.TERMINAL_LIMIT_REACHED


@pytest.mark.parametrize(
    ("status", "error", "reason", "retry"),
    [
        (451, None, PairingFailureReason.EULA_NOT_ACCEPTED, False),
        (400, None, PairingFailureReason.CLOUD_HTTP_ERROR, False),
        (503, None, PairingFailureReason.CLOUD_HTTP_ERROR, True),
        (
            200,
            aiohttp.ClientConnectionError("down"),
            PairingFailureReason.CLOUD_NETWORK_ERROR,
            True,
        ),
        (200, None, PairingFailureReason.CLOUD_INVALID_RESPONSE, False),
    ],
)
async def test_cloud_registration_failures(
    pki: Pki,
    status: int,
    error: Exception | None,
    reason: PairingFailureReason,
    retry: bool,
) -> None:
    session = FakeSession(status, {"BODY": {"CLIID": "x"}})
    session.error = error
    async with tls_monitor(pki) as monitor:
        async with PairingFlow(session) as flow:  # type: ignore[arg-type]
            await _flow_until(flow, monitor, PairingStep.AUTHENTICATED)
            with pytest.raises(PairingCloudError) as err:
                await flow.register_cloud()
            assert (err.value.stage, err.value.reason) == (PairingStage.CLOUD_REGISTRATION, reason)
            assert err.value.retry_same_connection is retry
            if status != 200:
                assert (err.value.mid, err.value.rslt, err.value.status) == (
                    "71001",
                    status,
                    status,
                )
            if retry:
                session.status, session.error = 200, None
                session.payload = regist_payload(pki)
                assert flow_step(flow) is PairingStep.AUTHENTICATED
                assert (await flow.register_cloud()).client_id == CLIENT_ID
            else:
                assert not flow.connected


async def test_cancel_deletes_an_unfinished_registration(pki: Pki) -> None:
    session = FakeSession(payload=regist_payload(pki))
    session.routes["/deleteClientInfo"] = (200, {"BODY": {"CLIID": CLIENT_ID}})
    async with tls_monitor(pki) as monitor:
        flow = PairingFlow(session)  # type: ignore[arg-type]
        await _flow_until(flow, monitor, PairingStep.CLOUD_REGISTERED)
        assert flow.monitor_id is not None
        assert flow.monitor_id.startswith("jo-")
        assert await flow.cancel() is True
        assert session.paths == ["registClient", "deleteClientInfo"]
        assert session.calls[1]["json"]["BODY"]["CLIID"] == CLIENT_ID
        assert not flow.connected
        assert await flow.cancel() is False


async def test_reconnect_drops_an_unfinished_registration(pki: Pki) -> None:
    session = FakeSession(payload=regist_payload(pki))
    session.routes["/deleteClientInfo"] = (500, None)
    async with tls_monitor(pki) as monitor:
        async with PairingFlow(session) as flow:  # type: ignore[arg-type]
            await _flow_until(flow, monitor, PairingStep.CLOUD_REGISTERED)
            await flow.reconnect()
            assert session.paths == ["registClient", "deleteClientInfo"]
            assert flow.monitor_id is None
            assert flow_step(flow) is PairingStep.CODE_REQUESTED


async def test_redirected_registration_is_deleted_on_its_own_server(pki: Pki) -> None:
    other = "api-r4.jo.aiphone-app.net"
    final = regist_payload(pki)
    final["BODY"]["SRVURL"] = other
    redirect = {"BODY": {"SRVURL": other, "SRVROOTCA": pki.cert_pem}}
    session = FakeSession(payload=final)
    session.routes["https://api-r1.jo.aiphone-app.net/registClient"] = (200, redirect)
    session.routes["/deleteClientInfo"] = (200, {"BODY": {"CLIID": CLIENT_ID}})
    async with tls_monitor(pki) as monitor:
        flow = PairingFlow(session)  # type: ignore[arg-type]
        await _flow_until(flow, monitor, PairingStep.CLOUD_REGISTERED)
        assert await flow.cancel() is True
    assert [call["url"].split("/", 3)[2] for call in session.calls] == [
        "api-r1.jo.aiphone-app.net",
        other,
        other,
    ]


async def test_completed_registration_is_never_deleted(pki: Pki) -> None:
    session = FakeSession(payload=regist_payload(pki))
    async with tls_monitor(pki) as monitor:
        flow = PairingFlow(session)  # type: ignore[arg-type]
        await _flow_until(flow, monitor, PairingStep.CLOUD_REGISTERED)
        await flow.register_terminal("Home")
        assert await flow.cancel() is False
    assert session.paths == ["registClient"]


async def _wait_closed(flow: PairingFlow) -> None:
    for _ in range(200):
        if not flow.connected:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the link stayed open")


async def test_reconnect_discovers_the_monitor_again_before_connecting(pki: Pki) -> None:
    order: list[str] = []
    answer = scripted({"01003": [3]})

    def handler(message: Message) -> list[bytes]:
        order.append(message["HEADER"]["MID"])
        return answer(message)

    async with tls_monitor(pki, handler) as monitor:
        known = DiscoveredMonitor("127.0.0.1", 1, 4, "00:00")

        async def rediscover(previous: DiscoveredMonitor) -> DiscoveredMonitor:
            assert previous.address == "127.0.0.1"
            assert not flow.connected  # the old connection is closed before the new 01001
            order.append("01001")
            return DiscoveredMonitor("127.0.0.1", monitor.port, 4, "00:01")

        flow = PairingFlow(FakeSession(), rediscover=rediscover)  # type: ignore[arg-type]
        async with flow:
            # The port of the first discovery is stale: only the new reply can work.
            await flow.connect(DiscoveredMonitor("127.0.0.1", monitor.port, 4, "00:00"))
            flow._monitor = known
            flow.approve(monitor.fingerprint)
            with pytest.raises(PairingRejectedError):
                await flow.authenticate("1234")
            await flow.reconnect()
            assert flow_step(flow) is PairingStep.CODE_REQUESTED
            await flow.authenticate("1234")
    assert order == ["01002", "01003", "01001", "01002", "01003"]


async def test_reconnect_before_any_approval_awaits_trust_again(pki: Pki) -> None:
    async with tls_monitor(pki, scripted({"01002": [1]})) as monitor:
        async with PairingFlow(FakeSession()) as flow:  # type: ignore[arg-type]
            with pytest.raises(PairingRejectedError) as err:
                await flow.connect(DiscoveredMonitor("127.0.0.1", monitor.port, 4, "00:00"))
            assert (err.value.stage, err.value.mid, err.value.rslt, err.value.reason) == (
                PairingStage.CODE_REQUEST,
                "11002",
                1,
                PairingFailureReason.RETRY,
            )
            assert flow.approved_fingerprint is None
            peer = await flow.reconnect()
            assert flow_step(flow) is PairingStep.AWAITING_TRUST
            flow.approve(peer.fingerprint)
            await flow.authenticate("1234")


async def test_reconnect_stops_when_the_monitor_refuses_the_new_discovery(pki: Pki) -> None:
    async def refused(previous: DiscoveredMonitor) -> DiscoveredMonitor:
        return DiscoveredMonitor(previous.address, 0, 4, None, rslt=2)

    async with tls_monitor(pki, scripted({"01003": [3]})) as monitor:
        flow = PairingFlow(FakeSession(), rediscover=refused)  # type: ignore[arg-type]
        async with flow:
            await _flow_until(flow, monitor, PairingStep.CODE_REQUESTED)
            with pytest.raises(PairingRejectedError):
                await flow.authenticate("1234")
            with pytest.raises(PairingRejectedError) as err:
                await flow.reconnect()
            assert (err.value.stage, err.value.mid, err.value.reason) == (
                PairingStage.DISCOVERY,
                "11001",
                PairingFailureReason.REGISTRATION_IN_PROGRESS,
            )
    assert [m["HEADER"]["MID"] for m in monitor.seen] == ["01002", "01003"]


async def test_default_rediscovery_sends_a_unicast_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.undo()  # the real _rediscover, with a fake discover()
    known = DiscoveredMonitor("192.0.2.10", 50000, 4, "00:00")
    fresh = DiscoveredMonitor("192.0.2.10", 50001, 4, "00:01")
    calls: list[tuple[Any, dict[str, Any]]] = []
    outcome: list[Any] = [[fresh]]

    async def fake_discover(targets: Any, **kwargs: Any) -> list[DiscoveredMonitor]:
        calls.append((targets, kwargs))
        if isinstance(outcome[0], Exception):
            raise outcome[0]
        return list(outcome[0])

    monkeypatch.setattr(pairing_module, "discover", fake_discover)
    assert await pairing_module._rediscover(known) == fresh
    assert calls == [("192.0.2.10", {"include_refused": True})]
    # No reply or a socket error: the known address and port are used.
    outcome[0] = []
    assert await pairing_module._rediscover(known) == known
    outcome[0] = DiscoveryError("UDP discovery: cannot listen")
    assert await pairing_module._rediscover(known) == known


async def test_unreadable_code_reply_ends_the_flow(pki: Pki) -> None:
    def handler(message: Message) -> list[bytes]:
        return [b"hello\n"]

    async with tls_monitor(pki, handler) as monitor:
        async with PairingFlow(FakeSession()) as flow:  # type: ignore[arg-type]
            with pytest.raises(ProtocolError):
                await flow.connect(DiscoveredMonitor("127.0.0.1", monitor.port, 4, "00:00"))
            assert flow_step(flow) is PairingStep.IDLE
            assert not flow.connected


async def test_close_before_approval_is_logged_with_timing(
    pki: Pki, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger="aiphone_jo.pairing")
    async with tls_monitor(pki) as monitor:
        async with PairingFlow(FakeSession()) as flow:  # type: ignore[arg-type]
            peer = await flow.connect(DiscoveredMonitor("127.0.0.1", monitor.port, 4, "00:00"))
            for writer in monitor._writers:  # the monitor drops the link
                writer.close()
            await _wait_closed(flow)
            with pytest.raises(PairingLinkClosedError):
                flow.approve(peer.fingerprint)
    text = caplog.text
    assert "Pairing TLS session open in" in text
    assert "Pairing certificate awaiting approval" in text
    assert "Pairing link closed by the monitor" in text
    assert "s after sending 01002, 1 message(s) received (end of stream)" in text
    assert "Pairing certificate approval received, link already closed" in text
    assert monitor.fingerprint.replace(":", "") not in text.replace(":", "")
    assert "temporary-otp" not in text
    assert "127.0.0.1" not in text


async def test_close_after_code_request_is_logged_with_timing(
    pki: Pki, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger="aiphone_jo.pairing")
    async with tls_monitor(pki, scripted({"01002": [-1]})) as monitor:
        async with PairingFlow(FakeSession()) as flow:  # type: ignore[arg-type]
            with pytest.raises(PairingLinkClosedError):
                await flow.connect(
                    DiscoveredMonitor("127.0.0.1", monitor.port, 4, "00:00"),
                    expected_fingerprint=monitor.fingerprint,
                )
            await flow.reconnect(expected_fingerprint=monitor.fingerprint)
    text = caplog.text
    assert "Pairing certificate matches the approved fingerprint" in text
    assert "s after sending 01002, 0 message(s) received (end of stream)" in text
    assert "Pairing link closed by Home Assistant" in text
    assert "temporary-otp" not in text


async def test_unreadable_message_is_not_logged_as_a_close_by_the_monitor(
    pki: Pki, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger="aiphone_jo.pairing")
    async with tls_monitor(pki) as monitor:
        link = LocalLink()
        await link.connect("127.0.0.1", monitor.port, fingerprint=monitor.fingerprint)
        for writer in monitor._writers:  # the monitor speaks first, not in JSON lines
            writer.write(b"hello\n")
        for _ in range(200):
            if not link.connected:
                break
            await asyncio.sleep(0.01)
        assert not link.connected
    assert "dropped after an unreadable message from the monitor" in caplog.text
    assert "Last chunk: 6 bytes" in caplog.text
    assert "closed by the monitor" not in caplog.text
