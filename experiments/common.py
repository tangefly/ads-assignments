"""Shared orchestration helpers for the experiment scenarios."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from agentboard.board import TaskBoard
from agentboard.client import BoardClient
from agentboard.server import BoardServer
from agentboard.store import Store

from .workload import doc_id, expected_digest, expected_final_result

REPO_ROOT = Path(__file__).resolve().parents[1]


def now_ms() -> int:
    return int(time.time() * 1000)


def make_temp_dir(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


class BoardHarness:
    """Run a task board in-process and expose its event table to the harness."""

    def __init__(self, db_path: str | Path) -> None:
        self.store = Store(str(db_path))
        self.board = TaskBoard(self.store)
        try:
            self.server = BoardServer(self.board, ("127.0.0.1", 0))
        except Exception:
            self.board.close()
            raise
        self.host, self.port = self.server.server_address[:2]
        self._thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.02},
            name="agentboard-harness",
            daemon=True,
        )
        self._thread.start()
        self._clients: list[BoardClient] = []
        self._closed = False

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    def client(self, **kwargs: Any) -> BoardClient:
        client = BoardClient(self.host, self.port, **kwargs)
        self._clients.append(client)
        return client

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for client in self._clients:
            client.close()
        self.server.stop(timeout=5.0)
        self._thread.join(timeout=2.0)
        self.board.close()


class AgentProcess:
    """A mock agent process with log capture and pause/resume controls."""

    def __init__(self, name: str, args: list[str], log_path: str | Path) -> None:
        self.name = name
        self.args = list(args)
        self.log_path = Path(log_path)
        self.proc: subprocess.Popen | None = None
        self._log_file = None

    def start(self) -> "AgentProcess":
        self._log_file = open(self.log_path, "w", encoding="utf-8")
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            str(REPO_ROOT) + (os.pathsep + existing if existing else "")
        )
        cmd = [sys.executable, "-m", "experiments.mock_agent", *self.args]
        try:
            self.proc = subprocess.Popen(
                cmd,
                cwd=REPO_ROOT,
                stdout=self._log_file,
                stderr=subprocess.STDOUT,
                env=env,
            )
        except Exception:
            self._close_log()
            raise
        return self

    @property
    def pid(self) -> int | None:
        return self.proc.pid if self.proc is not None else None

    @property
    def returncode(self) -> int | None:
        return self.proc.returncode if self.proc is not None else None

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def pause(self) -> None:
        if not self.is_running():
            raise RuntimeError(f"agent {self.name} is not running")
        assert self.proc is not None
        os.kill(self.proc.pid, signal.SIGSTOP)

    def resume(self) -> None:
        if self.proc is None:
            raise RuntimeError(f"agent {self.name} was never started")
        os.kill(self.proc.pid, signal.SIGCONT)

    def kill(self) -> None:
        if self.is_running():
            assert self.proc is not None
            self.proc.kill()

    def terminate(self) -> None:
        if self.is_running():
            assert self.proc is not None
            self.proc.terminate()

    def wait(self, timeout: float | None = None) -> int:
        if self.proc is None:
            raise RuntimeError(f"agent {self.name} was never started")
        try:
            return self.proc.wait(timeout=timeout)
        finally:
            self._close_log()

    def cleanup(self) -> None:
        if self.is_running():
            assert self.proc is not None
            self.proc.kill()
            try:
                self.proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                pass
        self._close_log()

    def events(self) -> list[dict[str, Any]]:
        return read_json_lines(self.log_path)

    def outcome(self) -> dict[str, Any] | None:
        for event in reversed(self.events()):
            if event.get("event") == "outcome":
                return event
        return None

    def _close_log(self) -> None:
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None


def read_json_lines(path: str | Path) -> list[dict[str, Any]]:
    path = Path(path)
    if not path.exists():
        return []
    events = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                # A process killed mid-write can leave a partial line.
                continue
            if isinstance(value, dict):
                events.append(value)
    return events


def wait_until(
    predicate: Callable[[], Any],
    timeout_s: float,
    description: str,
    interval_s: float = 0.02,
) -> Any:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval_s)
    raise TimeoutError(
        f"timed out after {timeout_s:.1f}s waiting for {description}"
    )


def wait_for_last_done(
    client: BoardClient, task_id: str, target: int, timeout_s: float
) -> dict[str, Any]:
    def check() -> dict[str, Any] | None:
        snapshot = client.read(task_id)
        return snapshot if snapshot["last_done"] >= target else None

    return wait_until(
        check, timeout_s, f"last_done >= {target}"
    )


def wait_for_state(
    client: BoardClient, task_id: str, state: str, timeout_s: float
) -> dict[str, Any]:
    def check() -> dict[str, Any] | None:
        snapshot = client.read(task_id)
        return snapshot if snapshot["state"] == state else None

    return wait_until(check, timeout_s, f"task state {state}")


def wait_for_lease_invalid(
    client: BoardClient, task_id: str, timeout_s: float
) -> dict[str, Any]:
    def check() -> dict[str, Any] | None:
        snapshot = client.read(task_id)
        return snapshot if not snapshot["lease_valid"] else None

    return wait_until(check, timeout_s, "lease expiry")


def count_events(events: list[dict[str, Any]], event_type: str) -> int:
    return sum(1 for event in events if event.get("type") == event_type)


def processed_counts(events: list[dict[str, Any]]) -> dict[int, int]:
    counts: dict[int, int] = {}
    for event in events:
        if event.get("event") != "processed":
            continue
        seq = event.get("seq")
        if isinstance(seq, int):
            counts[seq] = counts.get(seq, 0) + 1
    return counts


def work_started_counts(events: list[dict[str, Any]]) -> dict[int, int]:
    """Count units whose computation was started, including lost work.

    A killed agent may never emit the ``processed`` event for the unit it was
    working on, so redo measurement uses ``work_started`` events instead.
    """

    counts: dict[int, int] = {}
    for event in events:
        if event.get("event") != "work_started":
            continue
        seq = event.get("seq")
        if isinstance(seq, int):
            counts[seq] = counts.get(seq, 0) + 1
    return counts


def duplicate_processing(events: list[dict[str, Any]]) -> int:
    return sum(count - 1 for count in work_started_counts(events).values())


def wait_for_agent_event(
    agent: "AgentProcess",
    event_type: str,
    *,
    seq: int | None = None,
    timeout_s: float,
    interval_s: float = 0.01,
) -> None:
    def check() -> bool:
        for event in agent.events():
            if event.get("event") != event_type:
                continue
            if seq is None or event.get("seq") == seq:
                return True
        return False

    wait_until(
        check,
        timeout_s,
        f"{agent.name} event {event_type!r} seq={seq}",
        interval_s=interval_s,
    )


def verify_task(
    client: BoardClient, task_id: str, total: int
) -> dict[str, Any]:
    snapshot = client.read(task_id)
    problems: list[str] = []
    if snapshot["state"] != "DONE":
        problems.append(f"state is {snapshot['state']}, expected DONE")
    if snapshot["last_done"] != total:
        problems.append(
            f"last_done is {snapshot['last_done']}, expected {total}"
        )
    entries = snapshot.get("entries", [])
    if len(entries) != total:
        problems.append(
            f"entry count is {len(entries)}, expected {total}"
        )
    for expected_seq, entry in enumerate(entries, start=1):
        if entry.get("seq") != expected_seq:
            problems.append(
                f"entry {expected_seq} has seq {entry.get('seq')!r}"
            )
            continue
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            problems.append(f"entry {expected_seq} payload is not an object")
            continue
        if payload.get("seq") != expected_seq:
            problems.append(
                f"entry {expected_seq} payload seq is {payload.get('seq')!r}"
            )
        if payload.get("doc") != doc_id(expected_seq):
            problems.append(
                f"entry {expected_seq} doc is {payload.get('doc')!r}"
            )
        if payload.get("digest") != expected_digest(task_id, expected_seq):
            problems.append(f"entry {expected_seq} digest mismatch")

    expected_final = expected_final_result(task_id, total)
    if snapshot.get("final_result") != expected_final:
        problems.append("final result does not match the deterministic summary")

    return {
        "ok": not problems,
        "problems": problems,
        "snapshot": snapshot,
    }


def compact_verification(verification: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": verification["ok"],
        "problems": verification["problems"],
    }


def mock_agent_args(
    harness: BoardHarness,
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
        harness.address,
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


def print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
