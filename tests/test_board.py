from __future__ import annotations

import threading

import pytest

from agentboard.board import TaskBoard
from agentboard.errors import BoardError, ErrorCode
from agentboard.store import Store


def test_create_job_is_idempotent_and_rejects_different_total(board):
    first = board.create_job("t1", 3)
    assert first["state"] == "PENDING"
    assert first["epoch"] == 0
    assert first["last_done"] == 0

    second = board.create_job("t1", 3)
    assert second["state"] == "PENDING"
    assert second["epoch"] == 0

    with pytest.raises(BoardError) as exc:
        board.create_job("t1", 4)
    assert exc.value.code is ErrorCode.CONFLICT
    assert exc.value.details["existing_total"] == 3


def test_claim_is_idempotent_for_the_same_agent(board):
    board.create_job("t1", 5)
    first = board.claim("t1", "agent-a", 1000)
    assert first["epoch"] == 1
    assert first["last_done"] == 0
    assert first["entries"] == []
    assert first["total"] == 5

    second = board.claim("t1", "agent-a", 1000)
    assert second["epoch"] == first["epoch"]
    assert second["lease_until_ms"] == first["lease_until_ms"]


def test_claim_rejects_another_agent_while_lease_is_valid(board):
    board.create_job("t1", 5)
    board.claim("t1", "agent-a", 1000)

    with pytest.raises(BoardError) as exc:
        board.claim("t1", "agent-b", 1000)
    assert exc.value.code is ErrorCode.LEASE_HELD
    assert exc.value.details["owner"] == "agent-a"


def test_expiry_allows_takeover_and_fences_the_old_epoch(board, clock):
    board.create_job("t1", 5)
    first = board.claim("t1", "agent-a", 1000)
    board.checkpoint("t1", first["epoch"], 1, {"value": 1})

    clock.advance(1000)
    second = board.claim("t1", "agent-b", 1000)
    assert second["epoch"] == first["epoch"] + 1
    assert second["last_done"] == 1
    assert second["entries"] == [{"seq": 1, "payload": {"value": 1}}]

    with pytest.raises(BoardError) as exc:
        board.checkpoint("t1", first["epoch"], 2, {"value": 2})
    assert exc.value.code is ErrorCode.STALE

    with pytest.raises(BoardError) as exc:
        board.renew("t1", first["epoch"])
    assert exc.value.code is ErrorCode.STALE

    board.checkpoint("t1", second["epoch"], 2, {"value": 2})
    assert board.read("t1")["last_done"] == 2


def test_renew_extends_lease_and_expiry_boundary_is_exclusive(board, clock):
    board.create_job("t1", 2)
    claim = board.claim("t1", "agent-a", 1000)

    clock.advance(500)
    renewed = board.renew("t1", claim["epoch"])
    assert renewed["lease_until_ms"] == clock.now_ms + 1000

    clock.advance(999)
    board.renew("t1", claim["epoch"])

    clock.advance(1000)
    with pytest.raises(BoardError) as exc:
        board.renew("t1", claim["epoch"])
    assert exc.value.code is ErrorCode.STALE


def test_completed_task_cannot_be_claimed_or_modified(board):
    board.create_job("t1", 1)
    claim = board.claim("t1", "agent-a", 1000)
    board.checkpoint("t1", claim["epoch"], 1, {"value": 1})
    board.complete("t1", claim["epoch"], {"final": True})

    with pytest.raises(BoardError) as exc:
        board.claim("t1", "agent-b", 1000)
    assert exc.value.code is ErrorCode.ALREADY_DONE

    with pytest.raises(BoardError) as exc:
        board.renew("t1", claim["epoch"])
    assert exc.value.code is ErrorCode.STALE


def test_concurrent_claim_has_exactly_one_winner(board):
    board.create_job("t1", 1)
    barrier = threading.Barrier(8)
    results: list[tuple[str, object]] = []

    def try_claim(index: int) -> None:
        barrier.wait()
        try:
            result = board.claim("t1", f"agent-{index}", 1000)
            results.append(("ok", result["epoch"]))
        except BoardError as exc:
            results.append((exc.code.value, None))

    threads = [
        threading.Thread(target=try_claim, args=(index,))
        for index in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    winners = [result for result in results if result[0] == "ok"]
    holders = [
        result for result in results if result[0] == ErrorCode.LEASE_HELD.value
    ]
    assert len(winners) == 1
    assert len(holders) == 7
    assert board.read("t1")["epoch"] == 1


def test_persistence_across_reopen(tmp_path, clock):
    db_path = tmp_path / "board.db"
    store = Store(db_path)
    first_board = TaskBoard(store, clock_ms=clock)
    first_board.create_job("t1", 3)
    claim = first_board.claim("t1", "agent-a", 1000)
    first_board.checkpoint("t1", claim["epoch"], 1, {"value": 1})
    first_board.close()

    second_store = Store(db_path)
    second_board = TaskBoard(second_store, clock_ms=clock)
    try:
        snapshot = second_board.read("t1")
        assert snapshot["state"] == "RUNNING"
        assert snapshot["last_done"] == 1
        assert snapshot["entries"] == [{"seq": 1, "payload": {"value": 1}}]

        clock.advance(1000)
        new_claim = second_board.claim("t1", "agent-b", 1000)
        assert new_claim["epoch"] == claim["epoch"] + 1
        assert new_claim["last_done"] == 1
    finally:
        second_board.close()


def test_read_missing_task_returns_not_found(board):
    with pytest.raises(BoardError) as exc:
        board.read("missing")
    assert exc.value.code is ErrorCode.NOT_FOUND


def test_invalid_arguments_are_rejected(board):
    with pytest.raises(BoardError) as exc:
        board.create_job("", 1)
    assert exc.value.code is ErrorCode.BAD_REQUEST

    with pytest.raises(BoardError) as exc:
        board.create_job("t1", 0)
    assert exc.value.code is ErrorCode.BAD_REQUEST

    board.create_job("t1", 1)
    with pytest.raises(BoardError) as exc:
        board.claim("t1", "", 1000)
    assert exc.value.code is ErrorCode.BAD_REQUEST

    with pytest.raises(BoardError) as exc:
        board.claim("t1", "agent-a", 0)
    assert exc.value.code is ErrorCode.BAD_REQUEST
