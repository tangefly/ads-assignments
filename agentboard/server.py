"""TCP front end for the task board.

Each connection is handled by its own thread so that a slow client cannot block
other connections.  The task board's own lock still serializes every state
transition, which is what provides the board's single-writer semantics.  The
server validates request shape and serializes errors; it does not duplicate the
board's semantic checks.
"""

from __future__ import annotations

import argparse
import logging
import socketserver
import sys
import threading
from typing import Any

from .board import TaskBoard
from .errors import BoardError, ErrorCode
from .protocol import (
    ConnectionClosed,
    ProtocolError,
    recv_frame,
    send_frame,
)
from .store import Store

logger = logging.getLogger(__name__)

# Required and optional argument names for each RPC.  The board validates the
# values; the server rejects missing or unknown names before calling it.
RPC_ARGS: dict[str, tuple[set[str], set[str]]] = {
    "create_job": ({"task_id", "total"}, set()),
    "claim": ({"task_id", "agent_id", "ttl_ms"}, set()),
    "renew": ({"task_id", "epoch"}, set()),
    "checkpoint": ({"task_id", "epoch", "seq", "payload"}, set()),
    "complete": ({"task_id", "epoch", "result"}, set()),
    "read": ({"task_id"}, set()),
}


class RequestHandler(socketserver.BaseRequestHandler):
    def setup(self) -> None:
        super().setup()
        self.request.settimeout(120.0)

    def handle(self) -> None:
        while True:
            try:
                request = recv_frame(self.request)
            except ConnectionClosed:
                return
            except ProtocolError as exc:
                logger.warning("closing connection after protocol error: %s", exc)
                return
            except OSError:
                return

            response = self._process(request)
            try:
                send_frame(self.request, response)
            except (OSError, ProtocolError) as exc:
                logger.warning("failed to send response: %s", exc)
                return

    def _process(self, request: dict[str, Any]) -> dict[str, Any]:
        request_id = request.get("id")
        try:
            op = request.get("op")
            if not isinstance(op, str):
                raise BoardError(
                    ErrorCode.BAD_REQUEST, "request op must be a string"
                )
            if op not in RPC_ARGS:
                raise BoardError(
                    ErrorCode.BAD_REQUEST, f"unknown operation: {op}"
                )
            args = request.get("args", {})
            if not isinstance(args, dict):
                raise BoardError(
                    ErrorCode.BAD_REQUEST, "request args must be an object"
                )
            required, optional = RPC_ARGS[op]
            keys = set(args)
            missing = sorted(required - keys)
            extra = sorted(keys - required - optional)
            if missing:
                raise BoardError(
                    ErrorCode.BAD_REQUEST,
                    f"missing arguments: {', '.join(missing)}",
                )
            if extra:
                raise BoardError(
                    ErrorCode.BAD_REQUEST,
                    f"unknown arguments: {', '.join(extra)}",
                )
            method = getattr(self.server.board, op)  # type: ignore[attr-defined]
            result = method(**args)
            if not isinstance(result, dict):
                raise BoardError(
                    ErrorCode.INTERNAL, "board returned a non-object result"
                )
            return {"id": request_id, "ok": True, "result": result}
        except BoardError as exc:
            return {"id": request_id, "ok": False, "error": exc.to_wire()}
        except Exception:
            logger.exception("unhandled error while processing %r", request)
            error = BoardError(ErrorCode.INTERNAL, "internal server error")
            return {"id": request_id, "ok": False, "error": error.to_wire()}


class BoardServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    # A worker pool connects and reconnects concurrently.  The default
    # listen backlog of 5 drops connections during a burst of joins.
    request_queue_size = 128

    def __init__(
        self,
        board: TaskBoard,
        server_address: tuple[str, int],
    ) -> None:
        self.board = board
        self._active_lock = threading.Lock()
        self._active = 0
        self._idle = threading.Event()
        self._idle.set()
        super().__init__(server_address, RequestHandler)

    def process_request_thread(self, request, client_address) -> None:
        with self._active_lock:
            self._active += 1
            self._idle.clear()
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._active_lock:
                self._active -= 1
                if self._active == 0:
                    self._idle.set()

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """Wait for all in-flight request handlers to finish."""

        return self._idle.wait(timeout)

    def stop(self, timeout: float = 5.0) -> bool:
        """Stop accepting requests and wait for handlers to drain.

        This must be called from a thread other than the one running
        ``serve_forever``; otherwise ``shutdown`` waits for a loop that cannot
        make progress.
        """

        self.shutdown()
        self.server_close()
        return self.wait_idle(timeout)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the agentboard task board server."
    )
    parser.add_argument("--db", default="build/board.db", help="SQLite database path")
    parser.add_argument("--host", default="127.0.0.1", help="listen address")
    parser.add_argument("--port", type=int, default=7100, help="listen port")
    parser.add_argument("--log-level", default="INFO", help="logging level")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    store = Store(args.db)
    board = TaskBoard(store)
    try:
        server = BoardServer(board, (args.host, args.port))
    except Exception:
        board.close()
        raise
    host, port = server.server_address[:2]
    print(f"agentboard listening on {host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("shutting down", file=sys.stderr)
    finally:
        server.server_close()
        board.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
