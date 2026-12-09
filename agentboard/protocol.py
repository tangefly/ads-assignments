"""Length-prefixed JSON framing for the task board protocol.

A frame is a 4-byte big-endian payload length followed by a UTF-8 JSON object.
The length prefix avoids delimiter scanning and lets the receiver reject an
oversized frame before allocating memory for its body.
"""

from __future__ import annotations

import json
import socket
import struct
from typing import Any

MAX_FRAME_BYTES = 16 * 1024 * 1024


class ProtocolError(Exception):
    """The byte stream is not a valid frame for this protocol."""


class ConnectionClosed(Exception):
    """The peer closed the connection, either at a frame boundary or mid-frame."""


def encode_frame(message: dict[str, Any]) -> bytes:
    payload = json.dumps(
        message,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(payload) > MAX_FRAME_BYTES:
        raise ProtocolError(
            f"frame payload is {len(payload)} bytes, limit is {MAX_FRAME_BYTES}"
        )
    return struct.pack("!I", len(payload)) + payload


def decode_payload(payload: bytes) -> dict[str, Any]:
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError(f"invalid JSON frame: {exc}") from exc
    if not isinstance(value, dict):
        raise ProtocolError("frame payload must be a JSON object")
    return value


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        chunk = sock.recv(size - len(chunks))
        if not chunk:
            if not chunks:
                raise ConnectionClosed("peer closed the connection")
            raise ConnectionClosed("peer closed in the middle of a frame")
        chunks.extend(chunk)
    return bytes(chunks)


def recv_frame(sock: socket.socket) -> dict[str, Any]:
    header = _recv_exact(sock, 4)
    (length,) = struct.unpack("!I", header)
    if length == 0:
        raise ProtocolError("frame payload is empty")
    if length > MAX_FRAME_BYTES:
        raise ProtocolError(
            f"declared frame length {length} exceeds limit {MAX_FRAME_BYTES}"
        )
    return decode_payload(_recv_exact(sock, length))


def send_frame(sock: socket.socket, message: dict[str, Any]) -> None:
    sock.sendall(encode_frame(message))
