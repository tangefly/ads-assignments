from __future__ import annotations

import pytest

from agentboard.errors import BoardError, ErrorCode


def test_client_roundtrip_over_tcp(running_board):
    board, make_client = running_board
    client = make_client()

    created = client.create_job("t1", 3)
    assert created["state"] == "PENDING"

    claim = client.claim("t1", "agent-a", 1000)
    assert claim["epoch"] == 1
    assert claim["total"] == 3

    client.checkpoint("t1", claim["epoch"], 1, {"value": 1})
    client.checkpoint("t1", claim["epoch"], 2, {"value": 2})
    client.checkpoint("t1", claim["epoch"], 3, {"value": 3})
    result = client.complete("t1", claim["epoch"], {"final": True})
    assert result["state"] == "DONE"

    snapshot = client.read("t1")
    assert snapshot["state"] == "DONE"
    assert snapshot["last_done"] == 3
    assert snapshot["final_result"] == {"final": True}
    assert [entry["payload"]["value"] for entry in snapshot["entries"]] == [
        1,
        2,
        3,
    ]


def test_client_raises_board_error_for_semantic_rejection(running_board):
    board, make_client = running_board
    board.create_job("t1", 1)
    client = make_client()
    client.claim("t1", "agent-a", 1000)

    with pytest.raises(BoardError) as exc:
        client.claim("t1", "agent-b", 1000)
    assert exc.value.code is ErrorCode.LEASE_HELD


def test_server_rejects_unknown_operation(running_board):
    board, make_client = running_board
    client = make_client()
    with pytest.raises(BoardError) as exc:
        client.call("no_such_operation")
    assert exc.value.code is ErrorCode.BAD_REQUEST


def test_server_rejects_unknown_arguments(running_board):
    board, make_client = running_board
    client = make_client()
    with pytest.raises(BoardError) as exc:
        client.call("read", task_id="t1", extra=1)
    assert exc.value.code is ErrorCode.BAD_REQUEST


def test_closed_client_rejects_further_calls(running_board):
    board, make_client = running_board
    client = make_client()
    client.close()
    with pytest.raises(RuntimeError):
        client.read("t1")
