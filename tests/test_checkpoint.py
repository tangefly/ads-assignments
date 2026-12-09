from __future__ import annotations

import pytest

from agentboard.errors import BoardError, ErrorCode


def test_checkpoint_requires_a_contiguous_prefix(board):
    board.create_job("t1", 3)
    claim = board.claim("t1", "agent-a", 1000)

    with pytest.raises(BoardError) as exc:
        board.checkpoint("t1", claim["epoch"], 2, {"value": 2})
    assert exc.value.code is ErrorCode.SEQ_GAP
    assert exc.value.details["expected"] == 1

    assert board.checkpoint("t1", claim["epoch"], 1, {"value": 1})["last_done"] == 1
    assert board.checkpoint("t1", claim["epoch"], 1, {"value": 1})["last_done"] == 1

    with pytest.raises(BoardError) as exc:
        board.checkpoint("t1", claim["epoch"], 1, {"value": 9})
    assert exc.value.code is ErrorCode.CONFLICT

    with pytest.raises(BoardError) as exc:
        board.checkpoint("t1", claim["epoch"], 4, {"value": 4})
    assert exc.value.code is ErrorCode.BAD_REQUEST


def test_stale_checkpoint_does_not_change_the_committed_prefix(board, clock):
    board.create_job("t1", 3)
    first = board.claim("t1", "agent-a", 1000)
    board.checkpoint("t1", first["epoch"], 1, {"value": 1})
    before = board.read("t1")

    clock.advance(1000)
    second = board.claim("t1", "agent-b", 1000)
    assert second["epoch"] != first["epoch"]

    with pytest.raises(BoardError) as exc:
        board.checkpoint("t1", first["epoch"], 2, {"value": 2})
    assert exc.value.code is ErrorCode.STALE

    after = board.read("t1")
    assert after["last_done"] == before["last_done"]
    assert after["entries"] == before["entries"]


def test_complete_requires_all_units_and_is_idempotent(board):
    board.create_job("t1", 2)
    claim = board.claim("t1", "agent-a", 1000)
    board.checkpoint("t1", claim["epoch"], 1, {"value": 1})

    with pytest.raises(BoardError) as exc:
        board.complete("t1", claim["epoch"], {"final": 1})
    assert exc.value.code is ErrorCode.INCOMPLETE
    assert exc.value.details["last_done"] == 1

    board.checkpoint("t1", claim["epoch"], 2, {"value": 2})
    result = board.complete("t1", claim["epoch"], {"final": 1})
    assert result["state"] == "DONE"
    assert result["final_result"] == {"final": 1}

    snapshot = board.read("t1")
    assert snapshot["state"] == "DONE"
    assert snapshot["lease_valid"] is False

    with pytest.raises(BoardError) as exc:
        board.complete("t1", 999, {"final": 2})
    assert exc.value.code is ErrorCode.ALREADY_DONE
    assert exc.value.details["final_result"] == {"final": 1}

    with pytest.raises(BoardError) as exc:
        board.checkpoint("t1", claim["epoch"], 2, {"value": 2})
    assert exc.value.code is ErrorCode.STALE


def test_stale_complete_is_rejected_after_takeover(board, clock):
    board.create_job("t1", 2)
    first = board.claim("t1", "agent-a", 1000)
    board.checkpoint("t1", first["epoch"], 1, {"value": 1})

    clock.advance(1000)
    second = board.claim("t1", "agent-b", 1000)
    with pytest.raises(BoardError) as exc:
        board.complete("t1", first["epoch"], {"source": "agent-a"})
    assert exc.value.code is ErrorCode.STALE

    board.checkpoint("t1", second["epoch"], 2, {"value": 2})
    board.complete("t1", second["epoch"], {"source": "agent-b"})
    assert board.read("t1")["final_result"] == {"source": "agent-b"}


def test_checkpoint_rejects_non_json_payloads(board):
    board.create_job("t1", 1)
    claim = board.claim("t1", "agent-a", 1000)
    with pytest.raises(BoardError) as exc:
        board.checkpoint("t1", claim["epoch"], 1, {"bad": {1, 2, 3}})
    assert exc.value.code is ErrorCode.BAD_REQUEST


def test_read_after_takeover_returns_committed_entries(board, clock):
    board.create_job("t1", 4)
    first = board.claim("t1", "agent-a", 1000)
    board.checkpoint("t1", first["epoch"], 1, {"value": 1})
    board.checkpoint("t1", first["epoch"], 2, {"value": 2})

    clock.advance(1000)
    snapshot = board.read("t1")
    assert snapshot["lease_valid"] is False
    assert snapshot["last_done"] == 2
    assert [entry["payload"]["value"] for entry in snapshot["entries"]] == [1, 2]

    second = board.claim("t1", "agent-b", 1000)
    assert second["entries"] == snapshot["entries"]
