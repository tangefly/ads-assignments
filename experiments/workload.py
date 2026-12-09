"""Deterministic mock workload shared by the agent and the verifier.

Each unit is identified by ``(task_id, seq)``.  The payload contains no agent
identity or timestamp, so the same unit produces byte-identical JSON when a
different agent recomputes it.  Duplicate checkpoints therefore match the
board's checksum rule, which makes the from-scratch baseline meaningful.
"""

from __future__ import annotations

import hashlib


def doc_id(seq: int) -> str:
    return f"doc-{seq:04d}"


def expected_digest(task_id: str, seq: int) -> str:
    raw = f"{task_id}:{seq}:{doc_id(seq)}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def expected_entry(task_id: str, seq: int) -> dict:
    return {
        "seq": seq,
        "doc": doc_id(seq),
        "digest": expected_digest(task_id, seq),
    }


def final_result_from_digests(task_id: str, digests: list[str]) -> dict:
    joined = ":".join(digests).encode("utf-8")
    return {
        "task_id": task_id,
        "count": len(digests),
        "digest": hashlib.sha256(joined).hexdigest()[:16],
    }


def expected_final_result(task_id: str, total: int) -> dict:
    digests = [expected_digest(task_id, seq) for seq in range(1, total + 1)]
    return final_result_from_digests(task_id, digests)
