"""Mock agent process used by the failure-injection experiments.

The process plays the sub-agent role: it claims a task, processes units with a
random delay, checkpoints after each unit, and completes the task.  It prints
one JSON object per event so the orchestrator can count computations and
observe the agent's final outcome.
"""

from __future__ import annotations

import argparse
import json
import random
import time
from typing import Any

from agentboard.client import BoardClient
from agentboard.worker import RunStatus, Worker

from .common import now_ms
from .workload import expected_entry, final_result_from_digests


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run a mock agent against the task board."
    )
    parser.add_argument("--board", required=True, help="task board host:port")
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--agent-id", required=True)
    parser.add_argument("--ttl-ms", type=int, default=3000)
    parser.add_argument("--work-min-ms", type=int, default=80)
    parser.add_argument("--work-max-ms", type=int, default=200)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--claim-poll-ms", type=int, default=100)
    parser.add_argument(
        "--resume",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="resume from last_done (default) or replay from unit 1",
    )
    return parser


def parse_board_address(value: str) -> tuple[str, int]:
    host, sep, port_text = value.rpartition(":")
    if not sep or not host:
        raise ValueError(f"invalid board address: {value!r}")
    return host, int(port_text)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.ttl_ms <= 0:
        parser.error("--ttl-ms must be positive")
    if args.work_min_ms < 0 or args.work_max_ms < args.work_min_ms:
        parser.error("work delay range is invalid")
    if args.claim_poll_ms <= 0:
        parser.error("--claim-poll-ms must be positive")

    host, port = parse_board_address(args.board)
    client_timeout = max(0.5, args.ttl_ms / 2000)

    def client_factory() -> BoardClient:
        return BoardClient(
            host,
            port,
            timeout=client_timeout,
            max_attempts=2,
            backoff=0.05,
            backoff_max=0.2,
        )

    rng = random.Random(f"{args.seed}:{args.agent_id}")

    def on_event(event: str, fields: dict[str, Any]) -> None:
        record = {
            "ts_ms": now_ms(),
            "agent": args.agent_id,
            "event": event,
        }
        record.update(fields)
        print(json.dumps(record, ensure_ascii=False), flush=True)

    def process(context) -> dict[str, Any]:
        # This line is written before the simulated work starts.  The failover
        # experiment uses it to kill the agent while a unit is in flight, after
        # the previous checkpoint but before the checkpoint for this unit.
        on_event("work_started", {"seq": context.seq})
        delay_ms = rng.uniform(args.work_min_ms, args.work_max_ms)
        if delay_ms > 0:
            time.sleep(delay_ms / 1000)
        return expected_entry(context.task_id, context.seq)

    def finalize(entries: list[dict[str, Any]]) -> dict[str, Any]:
        digests = []
        for entry in entries:
            payload = entry.get("payload")
            if not isinstance(payload, dict) or "digest" not in payload:
                raise ValueError("checkpoint payload is missing a digest")
            digests.append(str(payload["digest"]))
        return final_result_from_digests(args.task_id, digests)

    worker = Worker(
        client_factory,
        args.task_id,
        args.agent_id,
        args.ttl_ms,
        process,
        finalize=finalize,
        resume=args.resume,
        claim_poll_ms=args.claim_poll_ms,
        on_event=on_event,
    )
    try:
        outcome = worker.run()
    except KeyboardInterrupt:
        return 130

    print(
        json.dumps(
            {
                "ts_ms": now_ms(),
                "agent": args.agent_id,
                "event": "outcome",
                "status": outcome.status.value,
                "last_done": outcome.last_done,
                "detail": outcome.detail,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    if outcome.status is RunStatus.DONE:
        return 0
    if outcome.status is RunStatus.STALE:
        return 3
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
