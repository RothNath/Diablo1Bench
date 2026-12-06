"""Authentic SFML sf::Packet TCP & UDP wire framing for DAPI Protobuf messages.

In DevilutionX's DAPIProtoClient (`Source/dapi/Backend/DAPIBackendCore/DAPIProtoClient.cpp`):
- TCP packets use SFML's `sf::Packet` framing: a 4-byte big-endian unsigned integer
  (`!I`) giving the byte length of the serialized `dapi.message.Message` payload,
  followed immediately by those raw protobuf bytes.
- Each tick's batch consists of zero or more `Message` frames terminated by a
  `Message` with `endOfQueue` set (`WhichOneof("msg") == "endOfQueue"`).
- UDP discovery packets on port 1024 send raw serialized `Message` bytes without
  a length prefix (using `sf::Packet` over UDP datagrams actually prepends 4-byte
  size? Wait: let's check SFML `UdpSocket::send(Packet&)` vs raw! Actually SFML
  `UdpSocket::send(Packet&)` sends raw packet payload WITHOUT 4-byte size prefix;
  only `TcpSocket::send(Packet&)` prepends the 4-byte network-byte-order size).
"""

from __future__ import annotations

import asyncio
import struct

from dait.proto import message_pb2

MAX_FRAME_BYTES = 16 * 1024 * 1024  # 16 MiB safety cap against memory DoS
_LEN_STRUCT = struct.Struct("!I")


class FrameTooLargeError(ValueError):
    """Raised when an incoming SFML TCP frame exceeds MAX_FRAME_BYTES."""


def pack_tcp_message(msg: message_pb2.Message) -> bytes:
    """Serialize a `dapi.message.Message` into an SFML TCP `sf::Packet` frame."""
    payload = msg.SerializeToString()
    if len(payload) > MAX_FRAME_BYTES:
        raise FrameTooLargeError(f"Outgoing frame size {len(payload)} exceeds {MAX_FRAME_BYTES}")
    return _LEN_STRUCT.pack(len(payload)) + payload


def unpack_tcp_message(frame_bytes: bytes) -> tuple[message_pb2.Message, bytes]:
    """Decode one SFML TCP `sf::Packet` frame from a buffer, returning `(msg, remainder)`."""
    if len(frame_bytes) < _LEN_STRUCT.size:
        raise ValueError("Incomplete SFML length prefix")
    (length,) = _LEN_STRUCT.unpack_from(frame_bytes, 0)
    if length > MAX_FRAME_BYTES:
        raise FrameTooLargeError(f"Frame length {length} exceeds {MAX_FRAME_BYTES}")
    end = _LEN_STRUCT.size + length
    if len(frame_bytes) < end:
        raise ValueError(f"Incomplete SFML payload: expected {length} bytes, got {len(frame_bytes) - 4}")
    msg = message_pb2.Message()
    msg.ParseFromString(frame_bytes[_LEN_STRUCT.size : end])
    return msg, frame_bytes[end:]


async def read_tcp_message(reader: asyncio.StreamReader) -> message_pb2.Message | None:
    """Read a single SFML-framed `dapi.message.Message` from an async stream.

    Returns `None` on clean EOF before the 4-byte length header.
    Raises `asyncio.IncompleteReadError` on truncated mid-frame EOF and
    `FrameTooLargeError` if the declared size exceeds `MAX_FRAME_BYTES`.
    """
    try:
        header = await reader.readexactly(_LEN_STRUCT.size)
    except asyncio.IncompleteReadError as exc:
        if len(exc.partial) == 0:
            return None
        raise
    (length,) = _LEN_STRUCT.unpack(header)
    if length > MAX_FRAME_BYTES:
        raise FrameTooLargeError(f"Incoming frame size {length} exceeds MAX_FRAME_BYTES={MAX_FRAME_BYTES}")
    payload = await reader.readexactly(length) if length > 0 else b""
    msg = message_pb2.Message()
    msg.ParseFromString(payload)
    return msg


async def write_tcp_message(writer: asyncio.StreamWriter, msg: message_pb2.Message) -> None:
    """Write a single SFML-framed `dapi.message.Message` and flush."""
    writer.write(pack_tcp_message(msg))
    await writer.drain()


async def read_message_batch(reader: asyncio.StreamReader) -> list[message_pb2.Message] | None:
    """Read `Message` items until an `EndofQueue` sentinel is received.

    Returns `None` if the stream reached clean EOF before receiving any message
    in the batch.
    """
    batch: list[message_pb2.Message] = []
    while True:
        msg = await read_tcp_message(reader)
        if msg is None:
            if not batch:
                return None
            raise EOFError("Stream closed mid-batch before EndofQueue")
        if msg.WhichOneof("msg") == "endOfQueue":
            return batch
        batch.append(msg)


async def write_message_batch(
    writer: asyncio.StreamWriter,
    messages: list[message_pb2.Message],
) -> None:
    """Write a sequence of `Message` frames followed by an `EndofQueue` sentinel."""
    buf = bytearray()
    for msg in messages:
        buf.extend(pack_tcp_message(msg))
    eoq = message_pb2.Message()
    eoq.endOfQueue.SetInParent()
    buf.extend(pack_tcp_message(eoq))
    writer.write(bytes(buf))
    if writer.transport.get_write_buffer_size() > 65536:
        await writer.drain()


def pack_udp_broadcast() -> bytes:
    """Encode a DAPI UDP discovery `ClientBroadcast` datagram."""
    msg = message_pb2.Message()
    msg.initBroadcast.SetInParent()
    return msg.SerializeToString()


def parse_udp_broadcast(datagram: bytes) -> bool:
    """Return True if datagram is a valid DAPI `ClientBroadcast`."""
    msg = message_pb2.Message()
    msg.ParseFromString(datagram)
    return msg.WhichOneof("msg") == "initBroadcast"


def pack_udp_response(tcp_port: int) -> bytes:
    """Encode a DAPI UDP discovery `ServerResponse` datagram advertising `tcp_port`."""
    msg = message_pb2.Message()
    msg.initResponse.port = tcp_port
    return msg.SerializeToString()


def parse_udp_response(datagram: bytes) -> int | None:
    """Parse a `ServerResponse` UDP datagram and return the advertised TCP port, or None."""
    msg = message_pb2.Message()
    msg.ParseFromString(datagram)
    if msg.WhichOneof("msg") != "initResponse":
        return None
    return int(msg.initResponse.port)
