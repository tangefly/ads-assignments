"""Run the five evaluation experiments described in the report.

E1  no-fault baseline
E2  crash and takeover with checkpoint/restart recovery
E3  lease-length sweep
E4  pause and stale-epoch submissions
E5  task-board process restart

Each run uses 32 subtasks and 32 agents by default.  The target subtask has
100 units and the other 31 subtasks act as background load.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Sequence

from agentboard.client import BoardClient
from agentboard.errors import BoardError

from .common import (
    AgentProcess,
    BoardHarness,
    make_temp_dir,
    now_ms,
    wait_for_agent_event,
    wait_for_last_done,
    wait_for_lease_invalid,
)
from .multitask import (
    DEFAULT_CLAIM_POLL_MS,
    DEFAULT_TASKS,
    DEFAULT_TOTAL,
    DEFAULT_TTL_MS,
    DEFAULT_WORK_MAX_MS,
    DEFAULT_WORK_MIN_MS,
    BoardProcess,
    all_agents_done,
    complete_times,
    create_jobs,
    event_count,
    first_claim_after,
    first_work_started_ts,
    read_events,
    returncodes,
    spawn_agent,
    spawn_agents,
    target_complete_time,
    target_redo,
    task_ids,
    verification_ok,
    verify_all,
    wait_agents_exit,
)
from .workload import expected_final_result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the multi-task agentboard evaluation suite."
    )
    parser.add_argument(
        "--experiments",
        default="e1,e2,e3,e4,e5",
        help="comma-separated subset of e1,e2,e3,e4,e5",
    )
    parser.add_argument("--tasks", type=int, default=DEFAULT_TASKS)
    parser.add_argument("--total", type=int, default=DEFAULT_TOTAL)
    parser.add_argument("--ttl-ms", type=int, default=DEFAULT_TTL_MS)
    parser.add_argument("--work-min-ms", type=int, default=DEFAULT_WORK_MIN_MS)
    parser.add_argument("--work-max-ms", type=int, default=DEFAULT_WORK_MAX_MS)
    parser.add_argument(
        "--claim-poll-ms", type=int, default=DEFAULT_CLAIM_POLL_MS
    )
    parser.add_argument("--reps", type=int, default=5)
    parser.add_argument("--fault-reps", type=int, default=5)
    parser.add_argument(
        "--kill-points", default="1,15,30,60,90"
    )
    parser.add_argument(
        "--ttls", default="1000,2000,3000,5000"
    )
    parser.add_argument("--pause-after", type=int, default=30)
    parser.add_argument("--board-kill-after", type=int, default=30)
    parser.add_argument("--seed-base", type=int, default=1000)
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--out-dir", default="results")
    parser.add_argument(
        "--keep-db",
        action="store_true",
        help="keep temporary databases and agent logs",
    )
    return parser


def _master(harness: BoardHarness) -> BoardClient:
    return harness.client(
        timeout=3.0,
        max_attempts=4,
        backoff=0.05,
        backoff_max=0.5,
    )


def _external_client(board: BoardProcess) -> BoardClient:
    return BoardClient(
        board.host,
        board.port,
        timeout=3.0,
        max_attempts=4,
        backoff=0.05,
        backoff_max=0.5,
    )


def _spawn_all(
    address: str,
    workdir: Path,
    ids: Sequence[str],
    args: argparse.Namespace,
    *,
    ttl_ms: int | None = None,
) -> list[AgentProcess]:
    return spawn_agents(
        address,
        workdir,
        ids,
        ttl_ms=args.ttl_ms if ttl_ms is None else ttl_ms,
        work_min_ms=args.work_min_ms,
        work_max_ms=args.work_max_ms,
        seed=args.seed_base,
        claim_poll_ms=args.claim_poll_ms,
    )


def _spawn_b(
    address: str,
    workdir: Path,
    task_id: str,
    agent_id: str,
    args: argparse.Namespace,
    *,
    ttl_ms: int,
    resume: bool,
    seed_offset: int,
) -> AgentProcess:
    return spawn_agent(
        address,
        workdir,
        task_id,
        agent_id,
        ttl_ms=ttl_ms,
        work_min_ms=args.work_min_ms,
        work_max_ms=args.work_max_ms,
        seed=args.seed_base + seed_offset,
        claim_poll_ms=args.claim_poll_ms,
        resume=resume,
    )


def _batch_summary(
    db_path: str | Path,
    ids: Sequence[str],
    total: int,
    create_ms: int,
    verification: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    completes = complete_times(db_path, ids)
    makespan = max(completes) - create_ms
    return {
        "makespan_ms": makespan,
        "throughput_units_s": round(
            (len(ids) * total) / (makespan / 1000.0), 2
        ),
        "checkpoints": event_count(db_path, ids, "CHECKPOINT"),
        "complete_events": event_count(db_path, ids, "COMPLETE"),
        "verified": verification_ok(verification),
        "verification": verification,
    }


def _target_metrics(
    db_path: str | Path,
    target_id: str,
    fault_ms: int,
    create_ms: int,
    takeover_agent: str,
    agent_a: AgentProcess,
    agent_b: AgentProcess,
) -> dict[str, Any]:
    events = read_events(db_path, target_id)
    takeover = first_claim_after(
        events, fault_ms, agent_id=takeover_agent
    )
    complete = [
        event["ts_ms"]
        for event in events
        if event["type"] == "COMPLETE"
    ]
    target_complete_ms = max(complete) - create_ms if complete else None
    post_fault_ms = max(complete) - fault_ms if complete else None
    resume_ts = first_work_started_ts(agent_b)
    return {
        "takeover_epoch": takeover["epoch"] if takeover else None,
        "last_done_at_takeover": (
            takeover["payload"].get("last_done") if takeover else None
        ),
        "T_takeover_ms": (
            takeover["ts_ms"] - fault_ms if takeover else None
        ),
        "T_resume_ms": (
            resume_ts - fault_ms if resume_ts is not None else None
        ),
        "T_target_complete_ms": target_complete_ms,
        "T_post_fault_ms": post_fault_ms,
        "redo_units": target_redo(agent_a, agent_b),
        "checkpoints": event_count(db_path, [target_id], "CHECKPOINT"),
        "complete_events": len(complete),
        "stale_rejects": event_count(db_path, [target_id], "REJECT_STALE"),
    }


def _cleanup(
    agents: Sequence[AgentProcess],
    clients: Sequence[BoardClient],
    harness: BoardHarness | None,
    board: BoardProcess | None,
    workdir: Path,
    keep: bool,
) -> None:
    for agent in agents:
        agent.cleanup()
    for client in clients:
        client.close()
    if board is not None:
        board.close()
    if harness is not None:
        harness.close()
    if not keep:
        shutil.rmtree(workdir, ignore_errors=True)


def run_baseline(
    args: argparse.Namespace, rep: int
) -> dict[str, Any]:
    workdir = make_temp_dir("agentboard-e1-")
    harness = BoardHarness(workdir / "board.db")
    master = _master(harness)
    agents: list[AgentProcess] = []
    try:
        ids = task_ids(args.tasks)
        create_ms = now_ms()
        create_jobs(master, ids, args.total)
        agents = _spawn_all(harness.address, workdir, ids, args)
        wait_agents_exit(agents, args.timeout)
        verification = verify_all(master, ids, args.total)
        batch = _batch_summary(
            harness.store.path, ids, args.total, create_ms, verification
        )
        ok = batch["verified"] and all_agents_done(agents)
        return {
            "experiment": "e1",
            "rep": rep,
            "ok": ok,
            "parameters": _parameters(args),
            "create_ms": create_ms,
            "batch": batch,
            "nonzero_agents": {
                name: code
                for name, code in returncodes(agents).items()
                if code != 0
            },
        }
    finally:
        _cleanup(agents, [master], harness, None, workdir, args.keep_db)


def run_crash(
    args: argparse.Namespace,
    rep: int,
    mode: str,
    kill_after: int,
) -> dict[str, Any]:
    workdir = make_temp_dir(f"agentboard-e2-{mode}-{kill_after}-")
    harness = BoardHarness(workdir / "board.db")
    master = _master(harness)
    agents: list[AgentProcess] = []
    b: AgentProcess | None = None
    try:
        ids = task_ids(args.tasks)
        target_id = ids[0]
        create_ms = now_ms()
        create_jobs(master, ids, args.total)
        agents = _spawn_all(harness.address, workdir, ids, args)
        a = agents[0]
        background = agents[1:]

        wait_for_last_done(master, target_id, kill_after, args.timeout)
        wait_for_agent_event(
            a,
            "work_started",
            seq=kill_after + 1,
            timeout_s=args.timeout,
        )
        fault_ms = now_ms()
        a.kill()
        try:
            a.wait(timeout=5.0)
        except Exception:
            a.cleanup()

        b = _spawn_b(
            harness.address,
            workdir,
            target_id,
            "agent-takeover",
            args,
            ttl_ms=args.ttl_ms,
            resume=(mode == "checkpoint"),
            seed_offset=100,
        )
        wait_agents_exit([*background, b], args.timeout)

        verification = verify_all(master, ids, args.total)
        batch = _batch_summary(
            harness.store.path, ids, args.total, create_ms, verification
        )
        target = _target_metrics(
            harness.store.path,
            target_id,
            fault_ms,
            create_ms,
            "agent-takeover",
            a,
            b,
        )
        nonzero = {
            name: code
            for name, code in returncodes([*agents, b]).items()
            if code != 0 and name != a.name
        }
        ok = (
            batch["verified"]
            and target["complete_events"] == 1
            and target["takeover_epoch"] is not None
            and b.returncode == 0
            and all(agent.returncode == 0 for agent in background)
        )
        if mode == "checkpoint":
            ok = ok and target["redo_units"] <= 1
        else:
            ok = ok and target["redo_units"] >= kill_after
        return {
            "experiment": "e2",
            "rep": rep,
            "ok": ok,
            "parameters": {
                **_parameters(args),
                "mode": mode,
                "kill_after": kill_after,
            },
            "create_ms": create_ms,
            "fault_ms": fault_ms,
            "target_id": target_id,
            "target": target,
            "batch": batch,
            "nonzero_agents": nonzero,
        }
    finally:
        _cleanup(agents, [master], harness, None, workdir, args.keep_db)


def run_ttl(
    args: argparse.Namespace, rep: int, ttl_ms: int
) -> dict[str, Any]:
    workdir = make_temp_dir(f"agentboard-e3-{ttl_ms}-")
    harness = BoardHarness(workdir / "board.db")
    master = _master(harness)
    agents: list[AgentProcess] = []
    b: AgentProcess | None = None
    try:
        ids = task_ids(args.tasks)
        target_id = ids[0]
        create_ms = now_ms()
        create_jobs(master, ids, args.total)
        agents = _spawn_all(
            harness.address, workdir, ids, args, ttl_ms=ttl_ms
        )
        a = agents[0]
        background = agents[1:]

        wait_for_last_done(master, target_id, args.pause_after, args.timeout)
        b = _spawn_b(
            harness.address,
            workdir,
            target_id,
            "agent-takeover",
            args,
            ttl_ms=ttl_ms,
            resume=True,
            seed_offset=200,
        )
        wait_for_agent_event(
            b, "claim_wait", timeout_s=min(10.0, args.timeout)
        )
        wait_for_agent_event(
            a,
            "work_started",
            seq=args.pause_after + 1,
            timeout_s=args.timeout,
        )
        fault_ms = now_ms()
        a.kill()
        try:
            a.wait(timeout=5.0)
        except Exception:
            a.cleanup()

        wait_agents_exit([*background, b], args.timeout)
        verification = verify_all(master, ids, args.total)
        batch = _batch_summary(
            harness.store.path, ids, args.total, create_ms, verification
        )
        target = _target_metrics(
            harness.store.path,
            target_id,
            fault_ms,
            create_ms,
            "agent-takeover",
            a,
            b,
        )
        ok = (
            batch["verified"]
            and target["complete_events"] == 1
            and target["takeover_epoch"] is not None
            and target["redo_units"] <= 1
            and b.returncode == 0
            and all(agent.returncode == 0 for agent in background)
        )
        return {
            "experiment": "e3",
            "rep": rep,
            "ok": ok,
            "parameters": {
                **_parameters(args),
                "ttl_ms": ttl_ms,
                "kill_after": args.pause_after,
            },
            "create_ms": create_ms,
            "fault_ms": fault_ms,
            "target_id": target_id,
            "target": target,
            "batch": batch,
            "nonzero_agents": {
                name: code
                for name, code in returncodes([*agents, b]).items()
                if code != 0 and name != a.name
            },
        }
    finally:
        _cleanup(agents, [master], harness, None, workdir, args.keep_db)


def run_pause(args: argparse.Namespace, rep: int) -> dict[str, Any]:
    workdir = make_temp_dir("agentboard-e4-")
    harness = BoardHarness(workdir / "board.db")
    master = _master(harness)
    agents: list[AgentProcess] = []
    b: AgentProcess | None = None
    try:
        ids = task_ids(args.tasks)
        target_id = ids[0]
        create_ms = now_ms()
        create_jobs(master, ids, args.total)
        agents = _spawn_all(harness.address, workdir, ids, args)
        a = agents[0]
        background = agents[1:]

        wait_for_last_done(
            master, target_id, args.pause_after, args.timeout
        )
        pause_ms = now_ms()
        a.pause()
        wait_for_lease_invalid(master, target_id, args.timeout)

        probe = master.claim(target_id, "probe", args.ttl_ms)
        new_epoch = probe["epoch"]
        last_done_at_takeover = probe["last_done"]
        before_stale = master.read(target_id)

        stale_codes: dict[str, str] = {}

        def record(name: str, call) -> None:
            try:
                call()
            except BoardError as exc:
                stale_codes[name] = exc.code.value
            else:
                stale_codes[name] = "UNEXPECTED_OK"

        stale_seq = last_done_at_takeover + 1
        record("renew", lambda: master.renew(target_id, new_epoch - 1))
        record(
            "checkpoint",
            lambda: master.checkpoint(
                target_id,
                new_epoch - 1,
                stale_seq,
                {"seq": stale_seq, "doc": "stale", "digest": "stale"},
            ),
        )
        record(
            "complete",
            lambda: master.complete(
                target_id,
                new_epoch - 1,
                {"source": "stale", "digest": "invalid"},
            ),
        )
        after_stale = master.read(target_id)
        state_unchanged = all(
            before_stale.get(key) == after_stale.get(key)
            for key in ("state", "epoch", "last_done", "final_result")
        ) and before_stale.get("entries") == after_stale.get("entries")

        b = _spawn_b(
            harness.address,
            workdir,
            target_id,
            "probe",
            args,
            ttl_ms=args.ttl_ms,
            resume=True,
            seed_offset=300,
        )
        wait_agents_exit([*background, b], args.timeout)

        final = master.read(target_id)
        try:
            master.complete(
                target_id,
                new_epoch - 1,
                {"source": "stale", "digest": "invalid"},
            )
        except BoardError as exc:
            after_done_code = exc.code.value
        else:
            after_done_code = "UNEXPECTED_OK"

        a.resume()
        try:
            a_returncode = a.wait(timeout=15.0)
            a_status = "exited"
        except Exception:
            a_status = "timeout"
            a.cleanup()
            a_returncode = a.returncode

        verification = verify_all(master, ids, args.total)
        batch = _batch_summary(
            harness.store.path, ids, args.total, create_ms, verification
        )
        events = read_events(harness.store.path, target_id)
        complete_events = [
            event for event in events if event["type"] == "COMPLETE"
        ]
        stale_rejects = [
            event for event in events if event["type"] == "REJECT_STALE"
        ]
        expected_final = expected_final_result(target_id, args.total)
        ok = (
            batch["verified"]
            and stale_codes
            == {
                "renew": "STALE",
                "checkpoint": "STALE",
                "complete": "STALE",
            }
            and after_done_code == "ALREADY_DONE"
            and state_unchanged
            and len(complete_events) == 1
            and final.get("final_result") == expected_final
            and a_status == "exited"
            and a_returncode == 3
            and b.returncode == 0
            and all(agent.returncode == 0 for agent in background)
        )
        return {
            "experiment": "e4",
            "rep": rep,
            "ok": ok,
            "parameters": _parameters(args),
            "create_ms": create_ms,
            "fault_ms": pause_ms,
            "target_id": target_id,
            "target": {
                "old_epoch": new_epoch - 1,
                "new_epoch": new_epoch,
                "final_epoch": final.get("epoch"),
                "last_done_at_takeover": last_done_at_takeover,
                "takeover_delay_ms": (
                    first_claim_after(
                        events, pause_ms, agent_id="probe"
                    )["ts_ms"]
                    - pause_ms
                    if first_claim_after(
                        events, pause_ms, agent_id="probe"
                    )
                    else None
                ),
                "T_resume_ms": (
                    first_work_started_ts(b) - pause_ms
                    if first_work_started_ts(b) is not None
                    else None
                ),
                "stale_write_codes": stale_codes,
                "after_done_code": after_done_code,
                "state_unchanged": state_unchanged,
                "redo_units": target_redo(a, b),
                "stale_rejects": len(stale_rejects),
                "complete_events": len(complete_events),
                "final_result_is_taker": (
                    final.get("final_result") == expected_final
                ),
                "agent_a_after_resume": {
                    "status": a_status,
                    "returncode": a_returncode,
                    "outcome": a.outcome(),
                },
            },
            "batch": batch,
            "nonzero_agents": {
                name: code
                for name, code in returncodes([*agents, b]).items()
                if code != 0 and name != a.name
            },
        }
    finally:
        _cleanup(agents, [master], harness, None, workdir, args.keep_db)


def run_board_restart(
    args: argparse.Namespace, rep: int
) -> dict[str, Any]:
    workdir = make_temp_dir("agentboard-e5-")
    db_path = workdir / "board.db"
    board = BoardProcess(db_path, 0).start()
    master = _external_client(board)
    agents: list[AgentProcess] = []
    b: AgentProcess | None = None
    try:
        ids = task_ids(args.tasks)
        target_id = ids[0]
        create_ms = now_ms()
        create_jobs(master, ids, args.total)
        agents = _spawn_all(board.address, workdir, ids, args)
        a = agents[0]
        background = agents[1:]

        wait_for_last_done(
            master, target_id, args.board_kill_after, args.timeout
        )
        wait_for_agent_event(
            a,
            "work_started",
            seq=args.board_kill_after + 1,
            timeout_s=args.timeout,
        )
        before = master.read(target_id)
        fault_ms = now_ms()
        a.kill()
        try:
            a.wait(timeout=5.0)
        except Exception:
            a.cleanup()
        board.kill()
        board.start()
        restart_ms = now_ms()
        master.close()
        master = _external_client(board)
        after = master.read(target_id)
        prefix_ok = (
            after.get("state") == "RUNNING"
            and after.get("last_done") == before.get("last_done")
            and after.get("entries") == before.get("entries")
        )

        b = _spawn_b(
            board.address,
            workdir,
            target_id,
            "agent-takeover",
            args,
            ttl_ms=args.ttl_ms,
            resume=True,
            seed_offset=400,
        )
        wait_agents_exit([*background, b], args.timeout)
        verification = verify_all(master, ids, args.total)
        batch = _batch_summary(
            db_path, ids, args.total, create_ms, verification
        )
        target = _target_metrics(
            db_path,
            target_id,
            fault_ms,
            create_ms,
            "agent-takeover",
            a,
            b,
        )
        ok = (
            batch["verified"]
            and prefix_ok
            and target["complete_events"] == 1
            and target["redo_units"] <= 1
            and b.returncode == 0
            and all(agent.returncode == 0 for agent in background)
        )
        return {
            "experiment": "e5",
            "rep": rep,
            "ok": ok,
            "parameters": _parameters(args),
            "create_ms": create_ms,
            "fault_ms": fault_ms,
            "target_id": target_id,
            "target": {
                **target,
                "last_done_before": before.get("last_done"),
                "last_done_after": after.get("last_done"),
                "prefix_ok": prefix_ok,
                "downtime_ms": restart_ms - fault_ms,
            },
            "batch": batch,
            "nonzero_agents": {
                name: code
                for name, code in returncodes([*agents, b]).items()
                if code != 0 and name != a.name
            },
        }
    finally:
        _cleanup(agents, [master], None, board, workdir, args.keep_db)


def _parameters(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "tasks": args.tasks,
        "total": args.total,
        "ttl_ms": args.ttl_ms,
        "work_min_ms": args.work_min_ms,
        "work_max_ms": args.work_max_ms,
        "claim_poll_ms": args.claim_poll_ms,
        "seed_base": args.seed_base,
    }


def _percentile(values: Sequence[float], fraction: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(ordered[lower])
    weight = position - lower
    return float(ordered[lower] * (1 - weight) + ordered[upper] * weight)


def stats(values: Sequence[float | int]) -> dict[str, Any]:
    cleaned = [float(value) for value in values if value is not None]
    if not cleaned:
        return {"n": 0}
    return {
        "n": len(cleaned),
        "median": statistics.median(cleaned),
        "q1": _percentile(cleaned, 0.25),
        "q3": _percentile(cleaned, 0.75),
        "min": min(cleaned),
        "max": max(cleaned),
    }


def _group_runs(
    runs: Sequence[dict[str, Any]], key_fn
) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for run in runs:
        if "error" in run:
            continue
        groups.setdefault(key_fn(run), []).append(run)
    return groups


def summarize(runs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    e1 = [run for run in runs if run.get("experiment") == "e1"]
    if e1:
        summary["e1"] = {
            "runs": len(e1),
            "passed": sum(1 for run in e1 if run.get("ok")),
            "makespan_ms": stats([run["batch"]["makespan_ms"] for run in e1]),
            "throughput_units_s": stats(
                [run["batch"]["throughput_units_s"] for run in e1]
            ),
            "checkpoints": stats(
                [run["batch"]["checkpoints"] for run in e1]
            ),
        }

    e2 = [run for run in runs if run.get("experiment") == "e2"]
    if e2:
        groups = _group_runs(
            e2,
            lambda run: f"{run['parameters']['mode']}:{run['parameters']['kill_after']}",
        )
        summary["e2"] = {}
        for key, group in sorted(groups.items()):
            summary["e2"][key] = {
                "runs": len(group),
                "passed": sum(1 for run in group if run.get("ok")),
                "redo_units": stats(
                    [run["target"]["redo_units"] for run in group]
                ),
                "T_takeover_ms": stats(
                    [run["target"]["T_takeover_ms"] for run in group]
                ),
                "T_target_complete_ms": stats(
                    [run["target"]["T_target_complete_ms"] for run in group]
                ),
                "T_post_fault_ms": stats(
                    [run["target"]["T_post_fault_ms"] for run in group]
                ),
                "makespan_ms": stats(
                    [run["batch"]["makespan_ms"] for run in group]
                ),
            }

    e3 = [run for run in runs if run.get("experiment") == "e3"]
    if e3:
        groups = _group_runs(
            e3, lambda run: str(run["parameters"]["ttl_ms"])
        )
        summary["e3"] = {}
        for key, group in sorted(groups.items(), key=lambda item: int(item[0])):
            summary["e3"][key] = {
                "runs": len(group),
                "passed": sum(1 for run in group if run.get("ok")),
                "T_takeover_ms": stats(
                    [run["target"]["T_takeover_ms"] for run in group]
                ),
                "T_resume_ms": stats(
                    [run["target"]["T_resume_ms"] for run in group]
                ),
                "redo_units": stats(
                    [run["target"]["redo_units"] for run in group]
                ),
            }

    e4 = [run for run in runs if run.get("experiment") == "e4"]
    if e4:
        summary["e4"] = {
            "runs": len(e4),
            "passed": sum(1 for run in e4 if run.get("ok")),
            "takeover_delay_ms": stats(
                [run["target"]["takeover_delay_ms"] for run in e4]
            ),
            "T_resume_ms": stats(
                [run["target"]["T_resume_ms"] for run in e4]
            ),
            "redo_units": stats(
                [run["target"]["redo_units"] for run in e4]
            ),
            "stale_rejects": stats(
                [run["target"]["stale_rejects"] for run in e4]
            ),
            "complete_events": stats(
                [run["target"]["complete_events"] for run in e4]
            ),
            "state_unchanged": sum(
                1 for run in e4 if run["target"]["state_unchanged"]
            ),
            "agent_a_exit_3": sum(
                1
                for run in e4
                if run["target"]["agent_a_after_resume"]["returncode"] == 3
            ),
            "stale_codes": sorted(
                {
                    json.dumps(
                        run["target"]["stale_write_codes"], sort_keys=True
                    )
                    for run in e4
                }
            ),
        }

    e5 = [run for run in runs if run.get("experiment") == "e5"]
    if e5:
        summary["e5"] = {
            "runs": len(e5),
            "passed": sum(1 for run in e5 if run.get("ok")),
            "prefix_ok": sum(1 for run in e5 if run["target"]["prefix_ok"]),
            "redo_units": stats(
                [run["target"]["redo_units"] for run in e5]
            ),
            "T_takeover_ms": stats(
                [run["target"]["T_takeover_ms"] for run in e5]
            ),
            "T_target_complete_ms": stats(
                [run["target"]["T_target_complete_ms"] for run in e5]
            ),
            "downtime_ms": stats(
                [run["target"]["downtime_ms"] for run in e5]
            ),
            "makespan_ms": stats(
                [run["batch"]["makespan_ms"] for run in e5]
            ),
        }
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.tasks <= 1:
        parser.error("--tasks must be at least 2")
    if args.total <= 1:
        parser.error("--total must be at least 2")
    if args.reps <= 0 or args.fault_reps <= 0:
        parser.error("repetitions must be positive")

    experiments = [
        item.strip().lower()
        for item in args.experiments.split(",")
        if item.strip()
    ]
    unknown = sorted(set(experiments) - {"e1", "e2", "e3", "e4", "e5"})
    if unknown:
        parser.error("unknown experiments: " + ", ".join(unknown))
    kill_points = [int(item) for item in args.kill_points.split(",")]
    ttls = [int(item) for item in args.ttls.split(",")]
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_path = out_dir / "raw.jsonl"
    summary_path = out_dir / "summary.json"

    runs: list[dict[str, Any]] = []

    def execute(label: str, fn) -> None:
        started = time.monotonic()
        print(f"{label} ...", file=sys.stderr, flush=True)
        try:
            run = fn()
        except Exception as exc:  # keep the suite going and record the failure
            run = {
                "experiment": label.split(" ")[0].lower(),
                "ok": False,
                "error": repr(exc),
            }
            print(f"{label} FAILED: {exc!r}", file=sys.stderr, flush=True)
        else:
            print(
                f"{label} {'ok' if run.get('ok') else 'FAILED'} "
                f"({time.monotonic() - started:.1f}s)",
                file=sys.stderr,
                flush=True,
            )
        runs.append(run)
        with raw_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(run, ensure_ascii=False) + "\n")

    if raw_path.exists():
        raw_path.unlink()

    if "e1" in experiments:
        for rep in range(args.reps):
            execute(f"e1 rep {rep + 1}/{args.reps}", lambda rep=rep: run_baseline(args, rep))

    if "e2" in experiments:
        for mode in ("checkpoint", "restart"):
            for kill_after in kill_points:
                for rep in range(args.reps):
                    execute(
                        f"e2 {mode} kill={kill_after} rep {rep + 1}/{args.reps}",
                        lambda mode=mode, kill_after=kill_after, rep=rep: run_crash(
                            args, rep, mode, kill_after
                        ),
                    )

    if "e3" in experiments:
        for ttl_ms in ttls:
            for rep in range(args.reps):
                execute(
                    f"e3 ttl={ttl_ms} rep {rep + 1}/{args.reps}",
                    lambda ttl_ms=ttl_ms, rep=rep: run_ttl(
                        args, rep, ttl_ms
                    ),
                )

    if "e4" in experiments:
        for rep in range(args.fault_reps):
            execute(
                f"e4 rep {rep + 1}/{args.fault_reps}",
                lambda rep=rep: run_pause(args, rep),
            )

    if "e5" in experiments:
        for rep in range(args.fault_reps):
            execute(
                f"e5 rep {rep + 1}/{args.fault_reps}",
                lambda rep=rep: run_board_restart(args, rep),
            )

    summary = summarize(runs)
    summary_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"raw: {raw_path}", file=sys.stderr)
    print(f"summary: {summary_path}", file=sys.stderr)
    return 0 if all(run.get("ok") for run in runs) else 1


if __name__ == "__main__":
    raise SystemExit(main())
