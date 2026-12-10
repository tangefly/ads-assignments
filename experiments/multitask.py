"""Helpers for the multi-task experiments.

The single-task scenarios in ``failover.py`` and ``stale_submit.py`` are kept
for focused debugging.  The evaluation in the report runs a larger batch of
subtasks, so this module provides the shared orchestration pieces: task naming,
agent processes, board event access after a run, and a board subprocess that can
be killed and restarted for the durability experiment.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Sequence

from agentboard.client import BoardClient
from .common import (
    AgentProcess,
    REPO_ROOT,
    compact_verification,
    count_events,
    duplicate_processing,
    verify_task,
    wait_until,
)

DEFAULT_TASKS = 32
DEFAULT_TOTAL = 50
DEFAULT_TTL_MS = 3000
DEFAULT_WORK_MIN_MS = 80
DEFAULT_WORK_MAX_MS = 200
DEFAULT_CLAIM_POLL_MS = 100


def task_ids(count: int, prefix: str = "task") -> list[str]:
    return [f"{prefix}-{index:02d}" for index in range(count)]


def agent_id_for(index: int) -> str:
    return f"agent-{index:02d}"


def create_jobs(client: BoardClient, ids: Sequence[str], total: int) -> None:
    for task_id in ids:
        client.create_job(task_id, total)


def agent_args(
    address: str,
    task_id: str,
    agent_id: str,
    *,
    ttl_ms: int,
    work_min_ms: int,
    work_max_ms: int,
    seed: int,
    claim_poll_ms: int,
    resume: bool,
) -> list[str]:
    return [
        "--board",
        address,
        "--task-id",
        task_id,
        "--agent-id",
        agent_id,
        "--ttl-ms",
        str(ttl_ms),
        "--work-min-ms",
        str(work_min_ms),
        "--work-max-ms",
        str(work_max_ms),
        "--seed",
        str(seed),
        "--claim-poll-ms",
        str(claim_poll_ms),
        "--resume" if resume else "--no-resume",
    ]


def spawn_agent(
    address: str,
    workdir: Path,
    task_id: str,
    agent_id: str,
    *,
    ttl_ms: int,
    work_min_ms: int,
    work_max_ms: int,
    seed: int,
    claim_poll_ms: int,
    resume: bool = True,
) -> AgentProcess:
    log_path = workdir / f"{agent_id}.log"
    agent = AgentProcess(
        agent_id,
        agent_args(
            address,
            task_id,
            agent_id,
            ttl_ms=ttl_ms,
            work_min_ms=work_min_ms,
            work_max_ms=work_max_ms,
            seed=seed,
            claim_poll_ms=claim_poll_ms,
            resume=resume,
        ),
        log_path,
    )
    return agent.start()


def spawn_agents(
    address: str,
    workdir: Path,
    ids: Sequence[str],
    *,
    ttl_ms: int,
    work_min_ms: int,
    work_max_ms: int,
    seed: int,
    claim_poll_ms: int,
    resume: bool = True,
    stagger_s: float = 0.03,
) -> list[AgentProcess]:
    agents = []
    for index, task_id in enumerate(ids):
        agents.append(
            spawn_agent(
                address,
                workdir,
                task_id,
                agent_id_for(index),
                ttl_ms=ttl_ms,
                work_min_ms=work_min_ms,
                work_max_ms=work_max_ms,
                seed=seed,
                claim_poll_ms=claim_poll_ms,
                resume=resume,
            )
        )
        if stagger_s > 0:
            time.sleep(stagger_s)
    return agents


def wait_agents_exit(agents: Sequence[AgentProcess], timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if all(not agent.is_running() for agent in agents):
            break
        time.sleep(0.1)
    else:
        running = [agent.name for agent in agents if agent.is_running()]
        raise TimeoutError(
            "timed out waiting for agents to exit: " + ", ".join(running)
        )

    for agent in agents:
        try:
            agent.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            agent.cleanup()


def read_events(db_path: str | Path, task_id: str) -> list[dict[str, Any]]:
    """Read the board event log without going through the serving process."""

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT type, epoch, payload, ts_ms FROM events "
            "WHERE task_id = ? ORDER BY event_id",
            (task_id,),
        ).fetchall()
    finally:
        conn.close()
    events = []
    for row in rows:
        payload = json.loads(row["payload"])
        events.append(
            {
                "type": row["type"],
                "epoch": row["epoch"],
                "payload": payload,
                "ts_ms": row["ts_ms"],
            }
        )
    return events


def event_count(db_path: str | Path, ids: Sequence[str], event_type: str) -> int:
    return sum(
        count_events(read_events(db_path, task_id), event_type)
        for task_id in ids
    )


def complete_times(
    db_path: str | Path, ids: Sequence[str]
) -> list[int]:
    times = []
    for task_id in ids:
        events = read_events(db_path, task_id)
        completes = [
            event["ts_ms"]
            for event in events
            if event["type"] == "COMPLETE"
        ]
        if not completes:
            raise RuntimeError(f"task {task_id!r} has no COMPLETE event")
        times.append(max(completes))
    return times


def target_complete_time(db_path: str | Path, task_id: str) -> int:
    events = read_events(db_path, task_id)
    completes = [
        event["ts_ms"]
        for event in events
        if event["type"] == "COMPLETE"
    ]
    if not completes:
        raise RuntimeError(f"task {task_id!r} has no COMPLETE event")
    return max(completes)


def first_claim_after(
    events: Sequence[dict[str, Any]],
    after_ms: int,
    *,
    agent_id: str | None = None,
) -> dict[str, Any] | None:
    for event in events:
        if event["type"] != "CLAIM" or event["ts_ms"] < after_ms:
            continue
        if agent_id is None or event["payload"].get("agent_id") == agent_id:
            return event
    return None


def first_work_started_ts(agent: AgentProcess) -> int | None:
    starts = [
        event["ts_ms"]
        for event in agent.events()
        if event.get("event") == "work_started"
    ]
    return min(starts) if starts else None


def target_redo(agent_a: AgentProcess, agent_b: AgentProcess) -> int:
    return duplicate_processing(agent_a.events() + agent_b.events())


def verify_all(
    client: BoardClient, ids: Sequence[str], total: int
) -> list[dict[str, Any]]:
    results = []
    for task_id in ids:
        verification = verify_task(client, task_id, total)
        results.append(
            {
                "task_id": task_id,
                **compact_verification(verification),
            }
        )
    return results


def verification_ok(results: Sequence[dict[str, Any]]) -> bool:
    return all(item["ok"] for item in results)


def returncodes(agents: Sequence[AgentProcess]) -> dict[str, int | None]:
    return {agent.name: agent.returncode for agent in agents}


def all_agents_done(agents: Sequence[AgentProcess]) -> bool:
    return all(agent.returncode == 0 for agent in agents)


class BoardProcess:
    """A real board process, used by the kill-and-restart experiment."""

    def __init__(self, db_path: str | Path, port: int = 0) -> None:
        self.db_path = str(db_path)
        self.host = "127.0.0.1"
        self.port = port
        self.proc: subprocess.Popen | None = None
        self.log_path = Path(self.db_path).with_suffix(".server.log")
        self._log_file = None

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    def start(self) -> "BoardProcess":
        Path(self.db_path).expanduser().parent.mkdir(
            parents=True, exist_ok=True
        )
        self._log_file = open(self.log_path, "w", encoding="utf-8")
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            str(REPO_ROOT) + (os.pathsep + existing if existing else "")
        )
        cmd = [
            sys.executable,
            "-m",
            "agentboard.server",
            "--db",
            self.db_path,
            "--host",
            self.host,
            "--port",
            str(self.port),
            "--log-level",
            "WARNING",
        ]
        self.proc = subprocess.Popen(
            cmd,
            cwd=REPO_ROOT,
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
            env=env,
        )
        wait_until(
            self._read_address,
            15.0,
            "task board to listen",
            interval_s=0.02,
        )
        return self

    def _read_address(self) -> bool:
        if self.proc is None:
            return False
        if self.proc.poll() is not None:
            raise RuntimeError(
                f"task board exited with {self.proc.returncode}: "
                f"{self.log_path.read_text(encoding='utf-8', errors='replace')}"
            )
        text = self.log_path.read_text(encoding="utf-8", errors="replace")
        for line in text.splitlines():
            marker = "agentboard listening on "
            if marker in line:
                address = line.split(marker, 1)[1].strip()
                host, _, port_text = address.rpartition(":")
                self.host = host
                self.port = int(port_text)
                return True
        return False

    def kill(self) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=10.0)
        self.proc = None
        self._close_log()

    def close(self) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=5.0)
            self.proc = None
        self._close_log()

    def _close_log(self) -> None:
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None
