"""Tests for authentic SFML TCP & UDP DAPI wire framing."""

from __future__ import annotations

import asyncio
import struct

import pytest

from dait.proto import message_pb2
from dait.protocol.framing import (
    MAX_FRAME_BYTES,
    FrameTooLargeError,
    pack_tcp_message,
    pack_udp_broadcast,
    pack_udp_response,
    parse_udp_broadcast,
    parse_udp_response,
    read_message_batch,
    read_tcp_message,
    unpack_tcp_message,
    write_message_batch,
)


def test_pack_unpack_tcp_roundtrip() -> None:
    msg = message_pb2.Message()
    msg.frameUpdate.currlevel = 7
    msg.frameUpdate.gameMode = 1
    msg.frameUpdate.qtext = "Stay awhile and listen."

    framed = pack_tcp_message(msg)
    (declared_len,) = struct.unpack("!I", framed[:4])
    assert declared_len == len(framed) - 4

    decoded, rest = unpack_tcp_message(framed)
    assert rest == b""
    assert decoded.WhichOneof("msg") == "frameUpdate"
    assert decoded.frameUpdate.currlevel == 7
    assert decoded.frameUpdate.qtext == "Stay awhile and listen."


@pytest.mark.asyncio
async def test_batch_stream_until_endofqueue() -> None:
    m1 = message_pb2.Message()
    m1.command.move.targetX = 12
    m1.command.move.targetY = 34

    m2 = message_pb2.Message()
    m2.command.attackMonster.index = 5

    received: list[list[message_pb2.Message]] = []

    async def server_cb(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        batch = await read_message_batch(reader)
        assert batch is not None
        received.append(batch)
        eof_batch = await read_message_batch(reader)
        assert eof_batch is None
        writer.close()
        await writer.wait_closed()

    srv = await asyncio.start_server(server_cb, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await write_message_batch(writer, [m1, m2])
        writer.close()
        await writer.wait_closed()
        await asyncio.sleep(0.05)
    finally:
        srv.close()
        await srv.wait_closed()

    assert len(received) == 1
    assert len(received[0]) == 2
    assert received[0][0].command.move.targetX == 12
    assert received[0][1].command.attackMonster.index == 5


@pytest.mark.asyncio
async def test_rejects_oversized_frame_header() -> None:
    reader = asyncio.StreamReader()
    reader.feed_data(struct.pack("!I", MAX_FRAME_BYTES + 1))
    reader.feed_eof()

    with pytest.raises(FrameTooLargeError):
        await read_tcp_message(reader)


def test_udp_discovery_roundtrip() -> None:
    bcast = pack_udp_broadcast()
    assert parse_udp_broadcast(bcast) is True
    assert parse_udp_response(bcast) is None

    resp = pack_udp_response(1029)
    assert parse_udp_broadcast(resp) is False
    assert parse_udp_response(resp) == 1029
