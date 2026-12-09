"""Task board state machine.

The board answers three questions for every task: who currently owns it, how
far the committed prefix has progressed, and whether a submitted result is the
one that counts.  All public operations take the board lock and run inside one
SQLite write transaction, so the read-check-write sequence cannot interleave
with another operation.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from enum import Enum
from typing import Any, Callable

from .errors import BoardError, ErrorCode
from .store import Store

MAX_ID_LEN = 128
MAX_PAYLOAD_BYTES = 1024 * 1024


class TaskState(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    DONE = "DONE"


class TaskBoard:
    def __init__(
        self,
        store: Store,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self._store = store
        self._clock = clock_ms or (lambda: int(time.time() * 1000))
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Public operations
    # ------------------------------------------------------------------

    def create_job(self, task_id: str, total: int) -> dict[str, Any]:
        self._validate_task_id(task_id)
        self._validate_total(total)
        with self._lock, self._store.transaction() as conn:
            now = self._clock()
            row = self._find_task(conn, task_id)
            if row is not None:
                if row["total"] != total:
                    self._event(
                        conn,
                        task_id,
                        "REJECT_CONFLICT",
                        row["epoch"],
                        {
                            "op": "create_job",
                            "existing_total": row["total"],
                            "requested_total": total,
                        },
                        now,
                    )
                    raise BoardError(
                        ErrorCode.CONFLICT,
                        "task already exists with a different total",
                        {"existing_total": row["total"], "requested_total": total},
                    )
                return self._task_summary(row)

            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, total, state, epoch, owner, lease_until_ms,
                    lease_ttl_ms, last_done, final_result, created_at_ms,
                    updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    total,
                    TaskState.PENDING.value,
                    0,
                    None,
                    None,
                    None,
                    0,
                    None,
                    now,
                    now,
                ),
            )
            self._event(
                conn, task_id, "CREATED", 0, {"total": total}, now
            )
            return self._task_summary(self._require_task(conn, task_id))

    def claim(
        self, task_id: str, agent_id: str, ttl_ms: int
    ) -> dict[str, Any]:
        self._validate_task_id(task_id)
        self._validate_agent_id(agent_id)
        self._validate_ttl(ttl_ms)
        with self._lock, self._store.transaction() as conn:
            now = self._clock()
            row = self._require_task(conn, task_id)
            if row["state"] == TaskState.DONE.value:
                raise BoardError(
                    ErrorCode.ALREADY_DONE,
                    "task is already done",
                    {
                        "final_result": self._parse_final_result(row),
                        "last_done": row["last_done"],
                    },
                )

            if self._lease_valid(row, now):
                if row["owner"] == agent_id:
                    entries = self._entries(conn, task_id, row["last_done"])
                    return self._claim_result(row, entries, now)
                raise BoardError(
                    ErrorCode.LEASE_HELD,
                    "task is held by another agent",
                    {
                        "owner": row["owner"],
                        "lease_until_ms": row["lease_until_ms"],
                        "server_now_ms": now,
                    },
                )

            new_epoch = row["epoch"] + 1
            lease_until = now + ttl_ms
            cur = conn.execute(
                """
                UPDATE tasks
                   SET state = ?, epoch = ?, owner = ?, lease_until_ms = ?,
                       lease_ttl_ms = ?, updated_at_ms = ?
                 WHERE task_id = ? AND epoch = ? AND state != ?
                """,
                (
                    TaskState.RUNNING.value,
                    new_epoch,
                    agent_id,
                    lease_until,
                    ttl_ms,
                    now,
                    task_id,
                    row["epoch"],
                    TaskState.DONE.value,
                ),
            )
            if cur.rowcount != 1:
                raise BoardError(
                    ErrorCode.INTERNAL,
                    "claim compare-and-swap failed",
                    {"task_id": task_id, "epoch": row["epoch"]},
                )
            self._event(
                conn,
                task_id,
                "CLAIM",
                new_epoch,
                {
                    "agent_id": agent_id,
                    "previous_owner": row["owner"],
                    "previous_epoch": row["epoch"],
                    "last_done": row["last_done"],
                    "lease_until_ms": lease_until,
                },
                now,
            )
            updated = self._require_task(conn, task_id)
            entries = self._entries(conn, task_id, updated["last_done"])
            return self._claim_result(updated, entries, now)

    def renew(self, task_id: str, epoch: int) -> dict[str, Any]:
        self._validate_task_id(task_id)
        self._validate_epoch(epoch)
        with self._lock, self._store.transaction() as conn:
            now = self._clock()
            row = self._require_task(conn, task_id)
            self._check_active_lease(conn, row, epoch, now, op="renew")
            ttl_ms = row["lease_ttl_ms"]
            if ttl_ms is None:
                raise BoardError(
                    ErrorCode.INTERNAL,
                    "running task has no lease ttl",
                    {"task_id": task_id},
                )
            lease_until = now + ttl_ms
            cur = conn.execute(
                """
                UPDATE tasks
                   SET lease_until_ms = ?, updated_at_ms = ?
                 WHERE task_id = ? AND epoch = ? AND state = ?
                       AND lease_until_ms > ?
                """,
                (
                    lease_until,
                    now,
                    task_id,
                    epoch,
                    TaskState.RUNNING.value,
                    now,
                ),
            )
            if cur.rowcount != 1:
                raise BoardError(
                    ErrorCode.INTERNAL,
                    "renew compare-and-swap failed",
                    {"task_id": task_id, "epoch": epoch},
                )
            return {
                "task_id": task_id,
                "epoch": epoch,
                "lease_until_ms": lease_until,
                "server_now_ms": now,
            }

    def checkpoint(
        self, task_id: str, epoch: int, seq: int, payload: Any
    ) -> dict[str, Any]:
        self._validate_task_id(task_id)
        self._validate_epoch(epoch)
        self._validate_seq(seq)
        canonical = self._canonical(payload)
        digest = self._checksum(canonical)

        with self._lock, self._store.transaction() as conn:
            now = self._clock()
            row = self._require_task(conn, task_id)
            self._check_active_lease(
                conn, row, epoch, now, op="checkpoint", seq=seq
            )
            if seq > row["total"]:
                raise BoardError(
                    ErrorCode.BAD_REQUEST,
                    "checkpoint seq exceeds the task total",
                    {"seq": seq, "total": row["total"]},
                )

            if seq <= row["last_done"]:
                existing = conn.execute(
                    "SELECT checksum FROM checkpoints "
                    "WHERE task_id = ? AND seq = ?",
                    (task_id, seq),
                ).fetchone()
                if existing is None:
                    raise BoardError(
                        ErrorCode.INTERNAL,
                        "last_done points past the stored checkpoints",
                        {"task_id": task_id, "seq": seq},
                    )
                if existing["checksum"] == digest:
                    return {"task_id": task_id, "last_done": row["last_done"]}
                self._event(
                    conn,
                    task_id,
                    "REJECT_CONFLICT",
                    epoch,
                    {
                        "op": "checkpoint",
                        "seq": seq,
                        "reason": "payload mismatch for an already committed seq",
                    },
                    now,
                )
                raise BoardError(
                    ErrorCode.CONFLICT,
                    "a different payload is already committed for this seq",
                    {"seq": seq, "last_done": row["last_done"]},
                )

            expected = row["last_done"] + 1
            if seq != expected:
                raise BoardError(
                    ErrorCode.SEQ_GAP,
                    "checkpoint seq must extend the committed prefix",
                    {
                        "seq": seq,
                        "expected": expected,
                        "last_done": row["last_done"],
                    },
                )

            conn.execute(
                """
                INSERT INTO checkpoints (
                    task_id, seq, payload, checksum, created_at_ms
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (task_id, seq, canonical, digest, now),
            )
            cur = conn.execute(
                """
                UPDATE tasks
                   SET last_done = ?, updated_at_ms = ?
                 WHERE task_id = ? AND epoch = ? AND state = ?
                       AND last_done = ?
                """,
                (
                    seq,
                    now,
                    task_id,
                    epoch,
                    TaskState.RUNNING.value,
                    row["last_done"],
                ),
            )
            if cur.rowcount != 1:
                raise BoardError(
                    ErrorCode.INTERNAL,
                    "checkpoint compare-and-swap failed",
                    {"task_id": task_id, "seq": seq, "epoch": epoch},
                )
            self._event(
                conn,
                task_id,
                "CHECKPOINT",
                epoch,
                {"seq": seq, "checksum": digest, "last_done": seq},
                now,
            )
            return {"task_id": task_id, "last_done": seq}

    def complete(
        self, task_id: str, epoch: int, result: Any
    ) -> dict[str, Any]:
        self._validate_task_id(task_id)
        self._validate_epoch(epoch)
        canonical = self._canonical(result)

        with self._lock, self._store.transaction() as conn:
            now = self._clock()
            row = self._require_task(conn, task_id)
            if row["state"] == TaskState.DONE.value:
                raise BoardError(
                    ErrorCode.ALREADY_DONE,
                    "task is already done",
                    {
                        "final_result": self._parse_final_result(row),
                        "last_done": row["last_done"],
                    },
                )
            self._check_active_lease(
                conn, row, epoch, now, op="complete"
            )
            if row["last_done"] != row["total"]:
                raise BoardError(
                    ErrorCode.INCOMPLETE,
                    "all units must be checkpointed before completion",
                    {"last_done": row["last_done"], "total": row["total"]},
                )

            cur = conn.execute(
                """
                UPDATE tasks
                   SET state = ?, final_result = ?, lease_until_ms = NULL,
                       updated_at_ms = ?
                 WHERE task_id = ? AND epoch = ? AND state = ?
                       AND last_done = ?
                """,
                (
                    TaskState.DONE.value,
                    canonical,
                    now,
                    task_id,
                    epoch,
                    TaskState.RUNNING.value,
                    row["last_done"],
                ),
            )
            if cur.rowcount != 1:
                raise BoardError(
                    ErrorCode.INTERNAL,
                    "complete compare-and-swap failed",
                    {"task_id": task_id, "epoch": epoch},
                )
            self._event(
                conn,
                task_id,
                "COMPLETE",
                epoch,
                {
                    "last_done": row["last_done"],
                    "result_checksum": self._checksum(canonical),
                },
                now,
            )
            return {
                "task_id": task_id,
                "state": TaskState.DONE.value,
                "last_done": row["last_done"],
                "final_result": json.loads(canonical),
            }

    def read(self, task_id: str) -> dict[str, Any]:
        self._validate_task_id(task_id)
        with self._lock, self._store.transaction() as conn:
            now = self._clock()
            row = self._require_task(conn, task_id)
            entries = self._entries(conn, task_id, row["last_done"])
            return {
                "task_id": task_id,
                "state": row["state"],
                "epoch": row["epoch"],
                "owner": row["owner"],
                "lease_until_ms": row["lease_until_ms"],
                "lease_ttl_ms": row["lease_ttl_ms"],
                "lease_valid": self._lease_valid(row, now),
                "server_now_ms": now,
                "total": row["total"],
                "last_done": row["last_done"],
                "entries": entries,
                "final_result": self._parse_final_result(row)
                if row["state"] == TaskState.DONE.value
                else None,
            }

    def events(self, task_id: str) -> list[dict[str, Any]]:
        """Return the audit events for a task.

        This is not part of the agent-facing protocol.  The experiment harness
        shares the board object and uses this method to compute metrics.
        """

        self._validate_task_id(task_id)
        with self._lock, self._store.transaction() as conn:
            self._require_task(conn, task_id)
            rows = conn.execute(
                "SELECT event_id, type, epoch, payload, ts_ms "
                "FROM events WHERE task_id = ? ORDER BY event_id",
                (task_id,),
            ).fetchall()
            result = []
            for row in rows:
                try:
                    payload = json.loads(row["payload"])
                except json.JSONDecodeError as exc:
                    raise BoardError(
                        ErrorCode.INTERNAL,
                        "stored event payload is not valid JSON",
                        {"event_id": row["event_id"]},
                    ) from exc
                result.append(
                    {
                        "event_id": row["event_id"],
                        "type": row["type"],
                        "epoch": row["epoch"],
                        "payload": payload,
                        "ts_ms": row["ts_ms"],
                    }
                )
            return result

    def close(self) -> None:
        with self._lock:
            self._store.close()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _find_task(self, conn, task_id: str):
        return conn.execute(
            "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()

    def _require_task(self, conn, task_id: str):
        row = self._find_task(conn, task_id)
        if row is None:
            raise BoardError(
                ErrorCode.NOT_FOUND, "task not found", {"task_id": task_id}
            )
        return row

    def _lease_valid(self, row, now: int) -> bool:
        return (
            row["state"] == TaskState.RUNNING.value
            and row["lease_until_ms"] is not None
            and row["lease_until_ms"] > now
        )

    def _check_active_lease(
        self,
        conn,
        row,
        epoch: int,
        now: int,
        *,
        op: str,
        seq: int | None = None,
    ) -> None:
        if row["state"] != TaskState.RUNNING.value:
            raise BoardError(
                ErrorCode.STALE,
                f"{op} requires a running task",
                {
                    "state": row["state"],
                    "epoch": epoch,
                    "current_epoch": row["epoch"],
                    "last_done": row["last_done"],
                },
            )
        if row["epoch"] != epoch or not self._lease_valid(row, now):
            self._event(
                conn,
                row["task_id"],
                "REJECT_STALE",
                row["epoch"],
                {
                    "op": op,
                    "epoch": epoch,
                    "current_epoch": row["epoch"],
                    "last_done": row["last_done"],
                    "lease_until_ms": row["lease_until_ms"],
                    "server_now_ms": now,
                    **({"seq": seq} if seq is not None else {}),
                },
                now,
            )
            raise BoardError(
                ErrorCode.STALE,
                f"{op} is not allowed for this epoch or lease",
                {
                    "epoch": epoch,
                    "current_epoch": row["epoch"],
                    "last_done": row["last_done"],
                    "lease_until_ms": row["lease_until_ms"],
                    "server_now_ms": now,
                },
            )

    def _entries(
        self, conn, task_id: str, last_done: int
    ) -> list[dict[str, Any]]:
        if last_done == 0:
            return []
        rows = conn.execute(
            "SELECT seq, payload FROM checkpoints "
            "WHERE task_id = ? ORDER BY seq ASC",
            (task_id,),
        ).fetchall()
        if len(rows) != last_done:
            raise BoardError(
                ErrorCode.INTERNAL,
                "checkpoint count does not match last_done",
                {
                    "task_id": task_id,
                    "last_done": last_done,
                    "checkpoint_rows": len(rows),
                },
            )
        entries = []
        for expected_seq, row in enumerate(rows, start=1):
            if row["seq"] != expected_seq:
                raise BoardError(
                    ErrorCode.INTERNAL,
                    "checkpoint sequence is not a contiguous prefix",
                    {
                        "task_id": task_id,
                        "expected_seq": expected_seq,
                        "actual_seq": row["seq"],
                    },
                )
            try:
                payload = json.loads(row["payload"])
            except json.JSONDecodeError as exc:
                raise BoardError(
                    ErrorCode.INTERNAL,
                    "stored checkpoint payload is not valid JSON",
                    {"task_id": task_id, "seq": row["seq"]},
                ) from exc
            entries.append({"seq": row["seq"], "payload": payload})
        return entries

    def _task_summary(self, row) -> dict[str, Any]:
        return {
            "task_id": row["task_id"],
            "state": row["state"],
            "epoch": row["epoch"],
            "owner": row["owner"],
            "total": row["total"],
            "last_done": row["last_done"],
            "lease_until_ms": row["lease_until_ms"],
        }

    def _claim_result(
        self, row, entries: list[dict[str, Any]], now: int
    ) -> dict[str, Any]:
        return {
            "task_id": row["task_id"],
            "epoch": row["epoch"],
            "lease_until_ms": row["lease_until_ms"],
            "lease_ttl_ms": row["lease_ttl_ms"],
            "server_now_ms": now,
            "total": row["total"],
            "last_done": row["last_done"],
            "entries": entries,
        }

    def _parse_final_result(self, row) -> Any:
        if row["final_result"] is None:
            return None
        try:
            return json.loads(row["final_result"])
        except json.JSONDecodeError as exc:
            raise BoardError(
                ErrorCode.INTERNAL,
                "stored final result is not valid JSON",
                {"task_id": row["task_id"]},
            ) from exc

    def _event(
        self,
        conn,
        task_id: str,
        event_type: str,
        epoch: int | None,
        payload: dict[str, Any],
        now: int,
    ) -> None:
        conn.execute(
            "INSERT INTO events (task_id, type, epoch, payload, ts_ms) "
            "VALUES (?, ?, ?, ?, ?)",
            (task_id, event_type, epoch, self._canonical(payload), now),
        )

    def _canonical(self, value: Any) -> str:
        try:
            text = json.dumps(
                value,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise BoardError(
                ErrorCode.BAD_REQUEST,
                f"value is not strict JSON: {exc}",
            ) from exc
        size = len(text.encode("utf-8"))
        if size > MAX_PAYLOAD_BYTES:
            raise BoardError(
                ErrorCode.BAD_REQUEST,
                "payload exceeds the configured size limit",
                {"size_bytes": size, "limit_bytes": MAX_PAYLOAD_BYTES},
            )
        return text

    @staticmethod
    def _checksum(canonical: str) -> str:
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _validate_task_id(task_id: str) -> None:
        if not isinstance(task_id, str) or not task_id.strip():
            raise BoardError(
                ErrorCode.BAD_REQUEST, "task_id must be a non-empty string"
            )
        if len(task_id) > MAX_ID_LEN:
            raise BoardError(
                ErrorCode.BAD_REQUEST,
                "task_id is too long",
                {"max_length": MAX_ID_LEN},
            )

    @staticmethod
    def _validate_agent_id(agent_id: str) -> None:
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise BoardError(
                ErrorCode.BAD_REQUEST, "agent_id must be a non-empty string"
            )
        if len(agent_id) > MAX_ID_LEN:
            raise BoardError(
                ErrorCode.BAD_REQUEST,
                "agent_id is too long",
                {"max_length": MAX_ID_LEN},
            )

    @staticmethod
    def _validate_total(total: int) -> None:
        if not isinstance(total, int) or isinstance(total, bool) or total <= 0:
            raise BoardError(
                ErrorCode.BAD_REQUEST, "total must be a positive integer"
            )

    @staticmethod
    def _validate_ttl(ttl_ms: int) -> None:
        if (
            not isinstance(ttl_ms, int)
            or isinstance(ttl_ms, bool)
            or ttl_ms <= 0
        ):
            raise BoardError(
                ErrorCode.BAD_REQUEST, "ttl_ms must be a positive integer"
            )

    @staticmethod
    def _validate_epoch(epoch: int) -> None:
        if (
            not isinstance(epoch, int)
            or isinstance(epoch, bool)
            or epoch < 0
        ):
            raise BoardError(
                ErrorCode.BAD_REQUEST, "epoch must be a non-negative integer"
            )

    @staticmethod
    def _validate_seq(seq: int) -> None:
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
            raise BoardError(
                ErrorCode.BAD_REQUEST, "seq must be a positive integer"
            )
