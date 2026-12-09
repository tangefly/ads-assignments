from __future__ import annotations

import time

from agentboard.worker import RunStatus, Worker


def test_worker_completes_a_task(running_board):
    board, make_client = running_board
    board.create_job("t1", 5)
    seen: list[int] = []

    def process(context):
        seen.append(context.seq)
        return {"seq": context.seq}

    worker = Worker(
        make_client,
        "t1",
        "agent-a",
        ttl_ms=1000,
        process=process,
    )
    outcome = worker.run()

    assert outcome.status is RunStatus.DONE
    assert outcome.last_done == 5
    assert seen == [1, 2, 3, 4, 5]
    snapshot = board.read("t1")
    assert snapshot["state"] == "DONE"
    assert snapshot["last_done"] == 5
    assert snapshot["final_result"] == {"count": 5}


def test_worker_renews_lease_during_long_units(running_board):
    board, make_client = running_board
    board.create_job("t1", 3)

    def process(context):
        time.sleep(0.2)
        return {"seq": context.seq}

    worker = Worker(
        make_client,
        "t1",
        "agent-a",
        ttl_ms=600,
        process=process,
    )
    outcome = worker.run()

    assert outcome.status is RunStatus.DONE
    assert outcome.last_done == 3
    assert board.read("t1")["state"] == "DONE"


def test_worker_restart_mode_replays_the_committed_prefix(running_board):
    board, make_client = running_board
    board.create_job("t1", 4)
    seed = board.claim("t1", "seed", 300)
    board.checkpoint("t1", seed["epoch"], 1, {"seq": 1})
    board.checkpoint("t1", seed["epoch"], 2, {"seq": 2})
    time.sleep(0.4)

    seen: list[int] = []

    def process(context):
        seen.append(context.seq)
        return {"seq": context.seq}

    worker = Worker(
        make_client,
        "t1",
        "agent-b",
        ttl_ms=1000,
        process=process,
        resume=False,
    )
    outcome = worker.run()

    assert outcome.status is RunStatus.DONE
    assert seen == [1, 2, 3, 4]
    snapshot = board.read("t1")
    assert snapshot["last_done"] == 4
    assert snapshot["final_result"] == {"count": 4}


def test_worker_returns_done_when_task_is_already_complete(running_board):
    board, make_client = running_board
    board.create_job("t1", 1)
    seed = board.claim("t1", "seed", 1000)
    board.checkpoint("t1", seed["epoch"], 1, {"seq": 1})
    board.complete("t1", seed["epoch"], {"final": True})

    called: list[int] = []

    def process(context):
        called.append(context.seq)
        return {"seq": context.seq}

    worker = Worker(
        make_client,
        "t1",
        "agent-a",
        ttl_ms=1000,
        process=process,
    )
    outcome = worker.run()

    assert outcome.status is RunStatus.DONE
    assert outcome.last_done == 1
    assert called == []
