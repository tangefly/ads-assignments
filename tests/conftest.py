from __future__ import annotations

import threading

import pytest

from agentboard.board import TaskBoard
from agentboard.client import BoardClient
from agentboard.server import BoardServer
from agentboard.store import Store


class FakeClock:
    def __init__(self, now_ms: int = 1_000_000) -> None:
        self.now_ms = now_ms

    def __call__(self) -> int:
        return self.now_ms

    def advance(self, ms: int) -> None:
        self.now_ms += ms


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def board(tmp_path, clock: FakeClock):
    store = Store(tmp_path / "board.db")
    task_board = TaskBoard(store, clock_ms=clock)
    yield task_board
    task_board.close()


@pytest.fixture
def running_board(tmp_path):
    store = Store(tmp_path / "server.db")
    task_board = TaskBoard(store)
    server = BoardServer(task_board, ("127.0.0.1", 0))
    host, port = server.server_address[:2]
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.02},
        daemon=True,
    )
    thread.start()
    clients: list[BoardClient] = []

    def make_client(**kwargs) -> BoardClient:
        client = BoardClient(host, port, **kwargs)
        clients.append(client)
        return client

    try:
        yield task_board, make_client
    finally:
        for client in clients:
            client.close()
        server.stop(timeout=5.0)
        thread.join(timeout=2.0)
        task_board.close()
