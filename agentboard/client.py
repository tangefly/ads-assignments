"""Client SDK transport for the task board.

The client keeps one connection per instance and serializes requests on it.
Transport failures are retried; semantic ``BoardError`` responses are not,
because they represent a decision that a retry cannot change.  Retrying a
mutating operation after a lost response is safe because every operation has
idempotent retry semantics on the board side.
"""

from __future__ import annotations

import socket
import threading
import time
from typing import Any

from .errors import BoardError, TransportError
from .protocol import (
    ConnectionClosed,
    ProtocolError,
    encode_frame,
    recv_frame,
)


class BoardClient:
    def __init__(
        self,
        host: str,
        port: int,
        *,
        timeout: float = 3.0,
        max_attempts: int = 4,
        backoff: float = 0.1,
        backoff_max: float = 1.0,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.max_attempts = max(1, max_attempts)
        self.backoff = max(0.0, backoff)
        self.backoff_max = max(self.backoff, backoff_max)
        self._sock: socket.socket | None = None
        self._lock = threading.Lock()
        self._next_id = 1
        self._closed = False

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------

    def call(self, op: str, **args: Any) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                raise RuntimeError("client is closed")
            request_id = self._next_id
            self._next_id += 1
            request = {"id": request_id, "op": op, "args": args}
            try:
                frame = encode_frame(request)
            except ProtocolError as exc:
                raise TransportError(
                    f"request {op!r} cannot be encoded: {exc}"
                ) from exc

            last_error: Exception | None = None
            for attempt in range(self.max_attempts):
                try:
                    self._connect()
                    assert self._sock is not None
                    self._sock.sendall(frame)
                    response = recv_frame(self._sock)
                    if response.get("id") != request_id:
                        raise ProtocolError(
                            "response id does not match the request"
                        )
                    if response.get("ok") is True:
                        result = response.get("result")
                        if not isinstance(result, dict):
                            raise ProtocolError(
                                "successful response has no result object"
                            )
                        return result
                    error = response.get("error")
                    if not isinstance(error, dict):
                        raise ProtocolError(
                            "error response has no error object"
                        )
                    raise BoardError.from_wire(error)
                except BoardError:
                    # The connection is healthy and the request was judged.
                    raise
                except (OSError, ProtocolError, ConnectionClosed) as exc:
                    last_error = exc
                    self._close_socket()
                    if attempt + 1 < self.max_attempts:
                        delay = min(
                            self.backoff_max, self.backoff * (2**attempt)
                        )
                        if delay > 0:
                            time.sleep(delay)
            raise TransportError(
                f"request {op!r} failed after {self.max_attempts} attempts: "
                f"{last_error}"
            ) from last_error

    def _connect(self) -> None:
        if self._sock is not None:
            return
        sock = socket.create_connection(
            (self.host, self.port), timeout=self.timeout
        )
        sock.settimeout(self.timeout)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        self._sock = sock

    def _close_socket(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._close_socket()

    def __enter__(self) -> "BoardClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Operation wrappers
    # ------------------------------------------------------------------

    def create_job(self, task_id: str, total: int) -> dict[str, Any]:
        return self.call("create_job", task_id=task_id, total=total)

    def claim(
        self, task_id: str, agent_id: str, ttl_ms: int
    ) -> dict[str, Any]:
        return self.call(
            "claim", task_id=task_id, agent_id=agent_id, ttl_ms=ttl_ms
        )

    def renew(self, task_id: str, epoch: int) -> dict[str, Any]:
        return self.call("renew", task_id=task_id, epoch=epoch)

    def checkpoint(
        self, task_id: str, epoch: int, seq: int, payload: Any
    ) -> dict[str, Any]:
        return self.call(
            "checkpoint",
            task_id=task_id,
            epoch=epoch,
            seq=seq,
            payload=payload,
        )

    def complete(
        self, task_id: str, epoch: int, result: Any
    ) -> dict[str, Any]:
        return self.call(
            "complete", task_id=task_id, epoch=epoch, result=result
        )

    def read(self, task_id: str) -> dict[str, Any]:
        return self.call("read", task_id=task_id)
