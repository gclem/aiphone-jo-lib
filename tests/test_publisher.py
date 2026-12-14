"""Publisher connection of STA_RELAY_REQ (30001), completed before MNT_REQ as the app does."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from aiphone_jo import (
    AiphoneJoClient,
    CloudCredentials,
    Output,
    PublisherError,
    SessionStatus,
    Terminal,
)

from .conftest import FakeBroker, default_responder, reply_to

STATION = Terminal(id=102, term_kind=5, name="Entrance", camera=True, ent_key_type=2)
RELAY_ANSWER = "v=0\r\na=setup:active\r\nm=audio 9 UDP/TLS/RTP/SAVPF 0\r\na=mid:audio\r\n"


class FakePublisher:
    def __init__(self, broker: FakeBroker, *, error: BaseException | None = None) -> None:
        self._broker = broker
        self._error = error
        self.answers: list[str] = []
        self.sent_before_connect: list[str] = []
        self.closed = 0
        self.trace: dict[str, Any] = {}

    async def offer(self) -> str:
        return "v=0\r\na=setup:actpass\r\nm=audio 5000 UDP/TLS/RTP/SAVP 0\r\na=sendonly\r\n"

    async def connect(self, answer: str) -> None:
        self.answers.append(answer)
        self.sent_before_connect = list(self._broker.connection.mids)
        self.trace["answer_setup"] = "active"
        if self._error is not None:
            raise self._error

    async def close(self) -> None:
        self.closed += 1


def relay_answering(message: dict[str, Any]) -> list[dict[str, Any]]:
    if message["HEADER"]["MID"] == "30001":
        return [reply_to(message, "31001", header={"CLIID": "relay-1"}, SDP=RELAY_ANSWER)]
    return default_responder(message)


@pytest.fixture
async def client(
    credentials: CloudCredentials, broker: FakeBroker
) -> AsyncIterator[AiphoneJoClient]:
    broker.responder = relay_answering
    instance = AiphoneJoClient(credentials, transport_factory=broker, reply_timeout=0.5)
    await instance.connect()
    yield instance
    await instance.disconnect()


async def test_publisher_completes_before_the_monitor_request(
    client: AiphoneJoClient, broker: FakeBroker
) -> None:
    publishers: list[FakePublisher] = []

    def factory() -> FakePublisher:
        publishers.append(FakePublisher(broker))
        return publishers[-1]

    client.publisher_factory = factory
    async with client.monitor(STATION) as session:
        assert session.publisher_trace == {"answer_setup": "active"}
        await session.open(Output.UNLOCK)
    publisher = publishers[0]
    connection = broker.connection
    assert connection.mids == ["30001", "23021", "26021", "30031", "23003"]
    # The real offer is sent, and the relay's answer applied before MNT_REQ.
    assert "a=setup:actpass" in connection.published[0][1]["BODY"]["SDP"]
    assert publisher.answers == [RELAY_ANSWER]
    assert publisher.sent_before_connect == ["30001"]
    await client.disconnect()
    assert publisher.closed == 1
    assert client.session_history[-1].status is SessionStatus.CLOSED


@pytest.mark.parametrize(
    "error", [PublisherError("DTLS not completed within 13.0 s."), RuntimeError("boom")]
)
async def test_failed_publisher_never_sends_the_monitor_request(
    client: AiphoneJoClient, broker: FakeBroker, error: BaseException
) -> None:
    publisher = FakePublisher(broker, error=error)
    client.publisher_factory = lambda: publisher
    with pytest.raises(PublisherError):
        await client.open_door(Output.UNLOCK, STATION)
    # Only the relay room is left: the station never heard of the session.
    assert broker.connection.mids == ["30001", "30031"]
    assert client.active_session is None
    record = client.session_history[-1]
    assert record.status is SessionStatus.REFUSED
    assert "publisher" in record.detail
    await client.disconnect()
    assert publisher.closed == 1


async def test_relay_reply_without_answer(client: AiphoneJoClient, broker: FakeBroker) -> None:
    publisher = FakePublisher(broker)
    client.publisher_factory = lambda: publisher
    broker.responder = default_responder  # 31001 without SDP
    with pytest.raises(PublisherError, match="without SDP"):
        await client.open_door(Output.UNLOCK, STATION)
    assert publisher.answers == []
    assert broker.connection.mids == ["30001", "30031"]
    # The session lock is released: the next session starts normally.
    client.publisher_factory = None
    await client.open_door(Output.UNLOCK, STATION)
    assert broker.connection.mids[-5:] == ["30001", "23021", "26021", "30031", "23003"]


async def test_failed_offer_sends_nothing(client: AiphoneJoClient, broker: FakeBroker) -> None:
    class BrokenOffer(FakePublisher):
        async def offer(self) -> str:
            raise OSError("no interface")

    publisher = BrokenOffer(broker)
    client.publisher_factory = lambda: publisher
    with pytest.raises(PublisherError, match="offer"):
        await client.open_door(Output.UNLOCK, STATION)
    assert broker.connection.mids == []
    assert publisher.closed == 1
    assert client.active_session is None


async def test_without_factory_the_synthetic_offer_is_kept(
    client: AiphoneJoClient, broker: FakeBroker
) -> None:
    await client.open_door(Output.UNLOCK, STATION)
    assert broker.connection.mids == ["30001", "23021", "26021", "30031", "23003"]
    assert "192.0.2.10" in broker.connection.published[0][1]["BODY"]["SDP"]
