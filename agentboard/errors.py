"""Error types shared by the task board and the client SDK.

The distinction between :class:`BoardError` and :class:`TransportError` is
important for retry decisions.  A ``BoardError`` means the task board produced
a definite decision (for example, the caller's epoch is stale), so retrying the
same request cannot change the outcome.  A ``TransportError`` means no decision
was received, so the SDK may retry an idempotent operation.
"""

from __future__ import annotations

from enum import Enum
from typing import Any


class ErrorCode(str, Enum):
    """Error codes carried in protocol error responses."""

    BAD_REQUEST = "BAD_REQUEST"
    NOT_FOUND = "NOT_FOUND"
    CONFLICT = "CONFLICT"
    LEASE_HELD = "LEASE_HELD"
    STALE = "STALE"
    SEQ_GAP = "SEQ_GAP"
    INCOMPLETE = "INCOMPLETE"
    ALREADY_DONE = "ALREADY_DONE"
    INTERNAL = "INTERNAL"


class BoardError(Exception):
    """A request that the task board has judged and rejected."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_wire(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "details": self.details,
        }

    @classmethod
    def from_wire(cls, payload: dict[str, Any]) -> "BoardError":
        raw_code = payload.get("code", ErrorCode.INTERNAL.value)
        try:
            code = ErrorCode(raw_code)
        except ValueError:
            code = ErrorCode.INTERNAL
        message = payload.get("message", "")
        details = payload.get("details")
        return cls(code, str(message), details if isinstance(details, dict) else {})

    def __repr__(self) -> str:
        return (
            f"BoardError({self.code.value!r}, {self.message!r}, "
            f"{self.details!r})"
        )


class TransportError(Exception):
    """A request did not produce a decidable response from the task board.

    The operation may or may not have been applied.  Callers may retry only
    because every mutating operation has an idempotent retry semantics.
    """
