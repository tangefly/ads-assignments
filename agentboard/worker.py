"""Client-side execution loop for a task.

The worker claims a task, starts a background renewal thread, processes the
remaining units in order, commits one checkpoint per unit, and finally asks the
board to complete the task.  The renewal thread uses a separate client
connection so that a slow checkpoint request cannot delay lease renewal.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable

from .client import BoardClient
from .errors import BoardError, ErrorCode, TransportError

ClientFactory = Callable[[], BoardClient]
ProcessFn = Callable[["WorkContext"], Any]
FinalizeFn = Callable[[list[dict[str, Any]]], Any]
EventHandler = Callable[[str, dict[str, Any]], None]


class RunStatus(str, Enum):
    DONE = "done"
    STALE = "stale"
    ERROR = "error"


@dataclass
class WorkContext:
    task_id: str
    agent_id: str
    seq: int
    total: int
    entries: list[dict[str, Any]]


@dataclass
class RunOutcome:
    status: RunStatus
    last_done: int
    detail: str = ""


class _LeaseLost(Exception):
    pass


class _WorkerStopped(Exception):
    pass


class Worker:
    def __init__(
        self,
        client_factory: ClientFactory,
        task_id: str,
        agent_id: str,
        ttl_ms: int,
        process: ProcessFn,
        *,
        finalize: FinalizeFn | None = None,
        resume: bool = True,
        claim_poll_ms: int = 100,
        on_event: EventHandler | None = None,
    ) -> None:
        if ttl_ms <= 0:
            raise ValueError("ttl_ms must be positive")
        self.client_factory = client_factory
        self.task_id = task_id
        self.agent_id = agent_id
        self.ttl_ms = ttl_ms
        self.process = process
        self.finalize = finalize or (lambda entries: {"count": len(entries)})
        self.resume = resume
        self.claim_poll_s = max(0.01, claim_poll_ms / 1000)
        self.on_event = on_event

        self._renew_interval_s = max(0.05, ttl_ms / 3000)
        self._retry_backoff_s = min(0.5, max(0.05, ttl_ms / 6000))
        self._data_client = client_factory()
        try:
            self._renew_client = client_factory()
        except Exception:
            self._data_client.close()
            raise
        self._stop = threading.Event()
        self._lease_lost = threading.Event()
        self._renew_thread: threading.Thread | None = None

        self._epoch = 0
        self._total = 0
        self._last_done = 0

    def run(self) -> RunOutcome:
        try:
            claim = self._claim_until_available()
            if claim is None:
                raise _WorkerStopped()
            if claim.get("already_done"):
                return RunOutcome(
                    RunStatus.DONE,
                    int(claim.get("last_done", 0)),
                    "task already done",
                )

            self._epoch = int(claim["epoch"])
            self._total = int(claim["total"])
            board_last_done = int(claim["last_done"])
            self._last_done = 0 if not self.resume else board_last_done
            committed = list(claim["entries"]) if self.resume else []
            self._emit(
                "claimed",
                epoch=self._epoch,
                total=self._total,
                last_done=board_last_done,
            )
            self._start_renewal()

            start_seq = 1 if not self.resume else board_last_done + 1
            for seq in range(start_seq, self._total + 1):
                self._check_lease()
                context = WorkContext(
                    task_id=self.task_id,
                    agent_id=self.agent_id,
                    seq=seq,
                    total=self._total,
                    entries=list(committed),
                )
                payload = self.process(context)
                self._emit("processed", seq=seq)
                self._check_lease()
                self._checkpoint_until_acked(seq, payload)
                committed.append({"seq": seq, "payload": payload})
                self._last_done = seq

            result = self.finalize(committed)
            status = self._complete_until_resolved(result)
            detail = (
                "completed"
                if status is RunStatus.DONE
                else "lease lost during completion"
            )
            return RunOutcome(status, self._last_done, detail)
        except _LeaseLost:
            return RunOutcome(RunStatus.STALE, self._last_done, "lease lost")
        except _WorkerStopped:
            return RunOutcome(
                RunStatus.ERROR, self._last_done, "worker stopped"
            )
        except BoardError as exc:
            self._emit(
                "error", code=exc.code.value, message=exc.message
            )
            return RunOutcome(
                RunStatus.ERROR,
                self._last_done,
                f"{exc.code.value}: {exc.message}",
            )
        except Exception as exc:  # pragma: no cover - defensive boundary
            self._emit("error", error=repr(exc))
            return RunOutcome(RunStatus.ERROR, self._last_done, repr(exc))
        finally:
            self._stop.set()
            if self._renew_thread is not None:
                self._renew_thread.join(
                    timeout=max(5.0, self._data_client.timeout + 1.0)
                )
            else:
                # The renewal thread was never started, so it cannot close
                # its own client.
                self._renew_client.close()
            self._data_client.close()

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------------
    # Claim and completion
    # ------------------------------------------------------------------

    def _claim_until_available(self) -> dict[str, Any] | None:
        while not self._stop.is_set():
            try:
                return self._data_client.claim(
                    self.task_id, self.agent_id, self.ttl_ms
                )
            except BoardError as exc:
                if exc.code is ErrorCode.ALREADY_DONE:
                    return {
                        "already_done": True,
                        "last_done": exc.details.get("last_done", 0),
                    }
                if exc.code is ErrorCode.LEASE_HELD:
                    self._emit(
                        "claim_wait",
                        owner=exc.details.get("owner"),
                        lease_until_ms=exc.details.get("lease_until_ms"),
                    )
                    self._stop.wait(self.claim_poll_s)
                    continue
                raise
            except TransportError as exc:
                self._emit("claim_retry", error=str(exc))
                self._stop.wait(self.claim_poll_s)
        return None

    def _checkpoint_until_acked(self, seq: int, payload: Any) -> None:
        while True:
            if self._stop.is_set():
                raise _WorkerStopped()
            if self._lease_lost.is_set():
                raise _LeaseLost()
            try:
                result = self._data_client.checkpoint(
                    self.task_id, self._epoch, seq, payload
                )
                self._emit(
                    "checkpoint",
                    seq=seq,
                    last_done=result.get("last_done"),
                )
                return
            except BoardError as exc:
                if exc.code is ErrorCode.STALE:
                    self._lease_lost.set()
                    self._emit("stale", op="checkpoint", seq=seq)
                    raise _LeaseLost() from exc
                raise
            except TransportError as exc:
                self._emit("checkpoint_retry", seq=seq, error=str(exc))
                self._stop.wait(self._retry_backoff_s)

    def _complete_until_resolved(self, result: Any) -> RunStatus:
        while True:
            if self._stop.is_set():
                raise _WorkerStopped()
            if self._lease_lost.is_set():
                return RunStatus.STALE
            try:
                response = self._data_client.complete(
                    self.task_id, self._epoch, result
                )
                self._emit(
                    "completed", last_done=response.get("last_done")
                )
                return RunStatus.DONE
            except BoardError as exc:
                if exc.code is ErrorCode.ALREADY_DONE:
                    self._emit("completed", already_done=True)
                    return RunStatus.DONE
                if exc.code is ErrorCode.STALE:
                    self._lease_lost.set()
                    self._emit("stale", op="complete")
                    return RunStatus.STALE
                raise
            except TransportError as exc:
                self._emit("complete_retry", error=str(exc))
                self._stop.wait(self._retry_backoff_s)

    # ------------------------------------------------------------------
    # Renewal
    # ------------------------------------------------------------------

    def _start_renewal(self) -> None:
        self._renew_thread = threading.Thread(
            target=self._renew_loop,
            args=(self._epoch,),
            name=f"agentboard-renew-{self.agent_id}",
            daemon=True,
        )
        self._renew_thread.start()

    def _renew_loop(self, epoch: int) -> None:
        delay = self._renew_interval_s
        try:
            while not self._stop.wait(delay):
                if self._lease_lost.is_set():
                    return
                try:
                    result = self._renew_client.renew(
                        self.task_id, epoch
                    )
                    self._emit(
                        "renewed",
                        lease_until_ms=result.get("lease_until_ms"),
                    )
                    delay = self._renew_interval_s
                except BoardError as exc:
                    if exc.code is ErrorCode.STALE:
                        self._lease_lost.set()
                        self._emit("stale", op="renew")
                        return
                    self._lease_lost.set()
                    self._emit(
                        "renew_error",
                        code=exc.code.value,
                        message=exc.message,
                    )
                    return
                except TransportError as exc:
                    self._emit("renew_retry", error=str(exc))
                    delay = self._retry_backoff_s
        finally:
            self._renew_client.close()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _check_lease(self) -> None:
        if self._lease_lost.is_set():
            raise _LeaseLost()

    def _emit(self, event: str, **fields: Any) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(event, fields)
        except Exception:
            # The observer is application logging; a broken observer must not
            # change the worker's outcome.
            pass
