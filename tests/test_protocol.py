from __future__ import annotations

import socket
import struct
import threading

import pytest

from agentboard.protocol import (
    MAX_FRAME_BYTES,
    ConnectionClosed,
    ProtocolError,
    encode_frame,
    recv_frame,
    send_frame,
)


def test_frame_roundtrip_preserves_unicode_and_newlines() -> None:
    left, right = socket.socketpair()
    try:
        message = {
            "id": 1,
            "op": "checkpoint",
            "args": {"payload": {"text": "第一行\n第二行"}},
        }

        def writer() -> None:
            send_frame(left, message)

        thread = threading.Thread(target=writer)
        thread.start()
        assert recv_frame(right) == message
        thread.join(timeout=2)
    finally:
        left.close()
        right.close()


def test_partial_reads_are_reassembled() -> None:
    left, right = socket.socketpair()
    try:
        frame = encode_frame({"id": 7, "ok": True, "result": {}})

        def writer() -> None:
            for byte in frame:
                left.sendall(bytes([byte]))

        thread = threading.Thread(target=writer)
        thread.start()
        assert recv_frame(right)["id"] == 7
        thread.join(timeout=2)
    finally:
        left.close()
        right.close()


def test_oversized_declared_frame_is_rejected_before_body() -> None:
    left, right = socket.socketpair()
    try:
        left.sendall(struct.pack("!I", MAX_FRAME_BYTES + 1))
        with pytest.raises(ProtocolError):
            recv_frame(right)
    finally:
        left.close()
        right.close()


def test_invalid_json_is_rejected() -> None:
    left, right = socket.socketpair()
    try:
        body = b"not-json"
        left.sendall(struct.pack("!I", len(body)) + body)
        with pytest.raises(ProtocolError):
            recv_frame(right)
    finally:
        left.close()
        right.close()


def test_non_object_json_is_rejected() -> None:
    left, right = socket.socketpair()
    try:
        body = b"[]"
        left.sendall(struct.pack("!I", len(body)) + body)
        with pytest.raises(ProtocolError):
            recv_frame(right)
    finally:
        left.close()
        right.close()


def test_empty_frame_is_rejected() -> None:
    left, right = socket.socketpair()
    try:
        left.sendall(struct.pack("!I", 0))
        with pytest.raises(ProtocolError):
            recv_frame(right)
    finally:
        left.close()
        right.close()


def test_closed_connection_is_reported() -> None:
    left, right = socket.socketpair()
    try:
        left.close()
        with pytest.raises(ConnectionClosed):
            recv_frame(right)
    finally:
        right.close()
