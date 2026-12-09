"""Scenario: pause an agent, take over its task, and test stale submissions.

The paused agent cannot renew its lease.  A probe claims the task and advances
the epoch.  While the new owner is still running, the scenario submits a renew,
a checkpoint and a complete using the old epoch; all three must be rejected as
stale.  After the new owner finishes, the old epoch's complete must return
ALREADY_DONE without replacing the accepted result.  Finally the paused process
is resumed and must stop instead of continuing to write.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import time
from typing import Any

from agentboard.errors import BoardError

from .common import (
    AgentProcess,
    BoardHarness,
    compact_verification,
    count_events,
    make_temp_dir,
    mock_agent_args,
    now_ms,
    print_json,
    verify_task,
    wait_for_last_done,
    wait_for_lease_invalid,
    wait_for_state,
)
from .workload import expected_final_result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Pause an agent and verify that its late writes are fenced."
    )
    parser.add_argument("--total", type=int, default=12)
    parser.add_argument("--pause-after", type=int, default=4)
    parser.add_argument("--ttl-ms", type=int, default=1200)
    parser.add_argument("--work-min-ms", type=int, default=80)
    parser.add_argument("--work-max-ms", type=int, default=180)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--claim-poll-ms", type=int, default=100)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--resume-timeout", type=float, default=8.0)
    parser.add_argument("--task-id", default="stale-submit")
    parser.add_argument(
        "--keep-db",
        action="store_true",
        help="keep the temporary database and agent logs",
    )
    return parser


def run(args: argparse.Namespace) -> dict[str, Any]:
    workdir = make_temp_dir("agentboard-stale-")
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

        snapshot = wait_for_last_done(
            master, args.task_id, args.pause_after, args.timeout
        )
        old_epoch = snapshot["epoch"]
        pause_ms = now_ms()
        agent_a.pause()

        wait_for_lease_invalid(master, args.task_id, args.timeout)

        probe = master.claim(args.task_id, "taker", args.ttl_ms)
        new_epoch = probe["epoch"]
        last_done_at_takeover = probe["last_done"]
        if last_done_at_takeover >= args.total:
            raise RuntimeError(
                "the paused agent committed every unit before takeover; "
                "lower --pause-after or increase the work delay"
            )

        events = harness.board.events(args.task_id)
        claims = [event for event in events if event["type"] == "CLAIM"]
        takeover = claims[-1]
        takeover_ms = takeover["ts_ms"]
        takeover_delay_ms = takeover_ms - pause_ms

        stale_codes: dict[str, str] = {}

        def record(name: str, call) -> None:
            try:
                call()
            except BoardError as exc:
                stale_codes[name] = exc.code.value
            else:
                stale_codes[name] = "UNEXPECTED_OK"

        stale_seq = last_done_at_takeover + 1
        stale_result = {"source": "stale", "digest": "invalid"}
        record("renew", lambda: master.renew(args.task_id, old_epoch))
        record(
            "checkpoint",
            lambda: master.checkpoint(
                args.task_id,
                old_epoch,
                stale_seq,
                {"seq": stale_seq, "doc": "stale", "digest": "stale"},
            ),
        )
        record(
            "complete",
            lambda: master.complete(
                args.task_id, old_epoch, stale_result
            ),
        )

        agent_b = AgentProcess(
            "agent-b",
            mock_agent_args(
                harness,
                args.task_id,
                "taker",
                ttl_ms=args.ttl_ms,
                work_min_ms=args.work_min_ms,
                work_max_ms=args.work_max_ms,
                seed=args.seed,
                claim_poll_ms=args.claim_poll_ms,
                resume=True,
            ),
            workdir / "agent-b.log",
        ).start()
        agents.append(agent_b)

        wait_for_state(master, args.task_id, "DONE", args.timeout)
        try:
            agent_b.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            agent_b.cleanup()

        final_snapshot = master.read(args.task_id)

        try:
            master.complete(args.task_id, old_epoch, stale_result)
        except BoardError as exc:
            after_done_code = exc.code.value
        else:
            after_done_code = "UNEXPECTED_OK"

        agent_a.resume()
        try:
            a_returncode = agent_a.wait(timeout=args.resume_timeout)
            a_status = "exited"
        except subprocess.TimeoutExpired:
            a_status = "timeout"
            agent_a.terminate()
            try:
                a_returncode = agent_a.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                agent_a.cleanup()
                a_returncode = None

        events = harness.board.events(args.task_id)
        complete_events = [
            event for event in events if event["type"] == "COMPLETE"
        ]
        verification = verify_task(master, args.task_id, args.total)
        expected_final = expected_final_result(args.task_id, args.total)

        summary = {
            "scenario": "stale_submit",
            "parameters": {
                "total": args.total,
                "pause_after": args.pause_after,
                "ttl_ms": args.ttl_ms,
                "work_min_ms": args.work_min_ms,
                "work_max_ms": args.work_max_ms,
                "seed": args.seed,
            },
            "task_id": args.task_id,
            "start_ms": start_ms,
            "pause_ms": pause_ms,
            "takeover_ms": takeover_ms,
            "takeover_delay_ms": takeover_delay_ms,
            "old_epoch": old_epoch,
            "new_epoch": new_epoch,
            "final_epoch": final_snapshot["epoch"],
            "last_done_at_takeover": last_done_at_takeover,
            "stale_write_codes": stale_codes,
            "after_done_code": after_done_code,
            "stale_rejects": count_events(events, "REJECT_STALE"),
            "complete_events": len(complete_events),
            "final_result_is_taker": (
                final_snapshot.get("final_result") == expected_final
            ),
            "final_result": final_snapshot.get("final_result"),
            "agent_a_after_resume": {
                "status": a_status,
                "returncode": a_returncode,
                "outcome": agent_a.outcome(),
            },
            "agent_b": {
                "returncode": agent_b.returncode,
                "outcome": agent_b.outcome(),
            },
            "verification": compact_verification(verification),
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
    if not (1 <= args.pause_after < args.total):
        parser.error("--pause-after must satisfy 1 <= pause_after < total")
    if args.ttl_ms <= 0:
        parser.error("--ttl-ms must be positive")
    if args.work_min_ms < 0 or args.work_max_ms < args.work_min_ms:
        parser.error("work delay range is invalid")

    started = time.monotonic()
    summary = run(args)
    summary["wall_time_ms"] = int(
        (time.monotonic() - started) * 1000
    )
    print_json(summary)
    print("")
    print(
        "old_epoch  new_epoch  takeover_delay_ms  stale_codes  "
        "after_done  stale_rejects  complete_events  verified"
    )
    print(
        f"{summary['old_epoch']:>9}  {summary['new_epoch']:>9}  "
        f"{summary['takeover_delay_ms']:>17}  "
        f"{str(summary['stale_write_codes']):>11}  "
        f"{summary['after_done_code']:>10}  "
        f"{summary['stale_rejects']:>13}  "
        f"{summary['complete_events']:>15}  "
        f"{str(summary['verification']['ok']):>8}"
    )

    expected_codes = {
        "renew": "STALE",
        "checkpoint": "STALE",
        "complete": "STALE",
    }
    ok = True
    ok = ok and summary["verification"]["ok"]
    ok = ok and summary["stale_write_codes"] == expected_codes
    ok = ok and summary["after_done_code"] == "ALREADY_DONE"
    ok = ok and summary["complete_events"] == 1
    ok = ok and summary["final_result_is_taker"]
    ok = ok and summary["stale_rejects"] >= 3
    ok = ok and summary["agent_a_after_resume"]["status"] == "exited"
    ok = ok and summary["agent_a_after_resume"]["returncode"] == 3
    ok = ok and summary["agent_b"]["returncode"] == 0
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
