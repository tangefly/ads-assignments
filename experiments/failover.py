"""Scenario: kill an executing agent and let another agent take over.

The first agent is killed after a chosen number of checkpoints.  The second
agent starts immediately, but its claim is rejected until the first agent's
lease expires.  The scenario compares resuming from the committed prefix with
the naive baseline that replays the task from unit 1.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import time
from typing import Any

from .common import (
    AgentProcess,
    BoardHarness,
    compact_verification,
    count_events,
    duplicate_processing,
    make_temp_dir,
    mock_agent_args,
    now_ms,
    print_json,
    processed_counts,
    verify_task,
    wait_for_agent_event,
    wait_for_last_done,
    wait_for_state,
    work_started_counts,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Kill an agent and measure checkpoint-based takeover."
    )
    parser.add_argument(
        "--mode",
        choices=["checkpoint", "restart", "both"],
        default="both",
        help="recovery mode for the second agent",
    )
    parser.add_argument("--total", type=int, default=20)
    parser.add_argument("--kill-after", type=int, default=6)
    parser.add_argument("--ttl-ms", type=int, default=1500)
    parser.add_argument("--work-min-ms", type=int, default=80)
    parser.add_argument("--work-max-ms", type=int, default=200)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--claim-poll-ms", type=int, default=100)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--task-id", default="failover")
    parser.add_argument(
        "--keep-db",
        action="store_true",
        help="keep the temporary database and agent logs",
    )
    return parser


def run_mode(mode: str, args: argparse.Namespace) -> dict[str, Any]:
    workdir = make_temp_dir(f"agentboard-failover-{mode}-")
    harness = BoardHarness(workdir / "board.db")
    master = harness.client(timeout=2.0, max_attempts=3)
    agents: list[AgentProcess] = []
    try:
        master.create_job(args.task_id, args.total)
        start_ms = now_ms()

        agent_a = AgentProcess(
            "agent-a",
            mock_agent_args(
                harness,
                args.task_id,
                "agent-a",
                ttl_ms=args.ttl_ms,
                work_min_ms=args.work_min_ms,
                work_max_ms=args.work_max_ms,
                seed=args.seed,
                claim_poll_ms=args.claim_poll_ms,
                resume=True,
            ),
            workdir / "agent-a.log",
        ).start()
        agents.append(agent_a)

        wait_for_last_done(
            master, args.task_id, args.kill_after, args.timeout
        )
        # Kill while the next unit is being computed, after the previous
        # checkpoint and before the checkpoint for this unit.  This makes the
        # "lost in-flight work" case reproducible.
        wait_for_agent_event(
            agent_a,
            "work_started",
            seq=args.kill_after + 1,
            timeout_s=args.timeout,
        )
        kill_ms = now_ms()
        agent_a.kill()
        try:
            agent_a.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            agent_a.cleanup()

        agent_b = AgentProcess(
            "agent-b",
            mock_agent_args(
                harness,
                args.task_id,
                "agent-b",
                ttl_ms=args.ttl_ms,
                work_min_ms=args.work_min_ms,
                work_max_ms=args.work_max_ms,
                seed=args.seed,
                claim_poll_ms=args.claim_poll_ms,
                resume=(mode == "checkpoint"),
            ),
            workdir / "agent-b.log",
        ).start()
        agents.append(agent_b)

        wait_for_state(master, args.task_id, "DONE", args.timeout)
        try:
            agent_b.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            agent_b.cleanup()

        events = harness.board.events(args.task_id)
        claim_events = [
            event for event in events if event["type"] == "CLAIM"
        ]
        takeover = next(
            (
                event
                for event in claim_events
                if event["payload"].get("previous_owner") == "agent-a"
            ),
            None,
        )
        complete_events = [
            event for event in events if event["type"] == "COMPLETE"
        ]
        verification = verify_task(master, args.task_id, args.total)

        agent_events = agent_a.events() + agent_b.events()
        counts = processed_counts(agent_events)
        started_counts = work_started_counts(agent_events)
        redo_docs = duplicate_processing(agent_events)

        summary = {
            "mode": mode,
            "parameters": {
                "total": args.total,
                "kill_after": args.kill_after,
                "ttl_ms": args.ttl_ms,
                "work_min_ms": args.work_min_ms,
                "work_max_ms": args.work_max_ms,
                "seed": args.seed,
            },
            "task_id": args.task_id,
            "start_ms": start_ms,
            "kill_ms": kill_ms,
            "takeover_epoch": takeover["epoch"] if takeover else None,
            "last_done_at_takeover": (
                takeover["payload"]["last_done"] if takeover else None
            ),
            "recovery_ms": (
                takeover["ts_ms"] - kill_ms if takeover else None
            ),
            "completion_ms": (
                complete_events[0]["ts_ms"] - start_ms
                if complete_events
                else None
            ),
            "redo_docs": redo_docs,
            "processed_counts": {
                str(seq): count for seq, count in sorted(counts.items())
            },
            "work_started_counts": {
                str(seq): count
                for seq, count in sorted(started_counts.items())
            },
            "stale_rejects": count_events(events, "REJECT_STALE"),
            "complete_events": len(complete_events),
            "agent_returncodes": {
                "agent-a": agent_a.returncode,
                "agent-b": agent_b.returncode,
            },
            "agent_outcomes": {
                "agent-a": agent_a.outcome(),
                "agent-b": agent_b.outcome(),
            },
            "verification": compact_verification(verification),
            "final_result": verification["snapshot"].get("final_result"),
        }
        if args.keep_db:
            summary["workdir"] = str(workdir)
        return summary
    finally:
        for agent in agents:
            agent.cleanup()
        master.close()
        harness.close()
        if not args.keep_db:
            shutil.rmtree(workdir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.total <= 0:
        parser.error("--total must be positive")
    if not (1 <= args.kill_after < args.total):
        parser.error("--kill-after must satisfy 1 <= kill_after < total")
    if args.ttl_ms <= 0:
        parser.error("--ttl-ms must be positive")
    if args.work_min_ms < 0 or args.work_max_ms < args.work_min_ms:
        parser.error("work delay range is invalid")

    modes = ["checkpoint", "restart"] if args.mode == "both" else [args.mode]
    started = time.monotonic()
    runs = [run_mode(mode, args) for mode in modes]
    payload = {
        "scenario": "failover",
        "runs": runs,
        "wall_time_ms": int((time.monotonic() - started) * 1000),
    }
    print_json(payload)
    print("")
    print(
        "mode        recovery_ms  redo_docs  completion_ms  complete_events  verified"
    )
    for run in runs:
        print(
            f"{run['mode']:<11} {str(run['recovery_ms']):>11} "
            f"{run['redo_docs']:>10} {str(run['completion_ms']):>14} "
            f"{run['complete_events']:>16} "
            f"{str(run['verification']['ok']):>9}"
        )

    ok = True
    for run in runs:
        mode = run["mode"]
        ok = ok and run["verification"]["ok"]
        ok = ok and run["complete_events"] == 1
        ok = ok and run["agent_returncodes"]["agent-b"] == 0
        ok = ok and run["last_done_at_takeover"] is not None
        ok = ok and run["last_done_at_takeover"] >= args.kill_after
        if mode == "checkpoint":
            ok = ok and run["redo_docs"] <= 1
        else:
            ok = ok and run["redo_docs"] >= args.kill_after
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
