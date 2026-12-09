"""Repair time and LLM calls."""

from __future__ import annotations

from typing import Iterable

from evaluation.metrics.stats import mean_ci, median


def efficiency(rows: Iterable[dict]) -> dict:
    """rows with llm_calls (int) and latency_s (float): calls and time spent AFTER the initial plan
    (the initial plan is shared by every method, so it is not charged to any of them)."""
    rows = list(rows)
    return {
        "n": len(rows),
        "llm_calls": mean_ci(r.get("llm_calls") for r in rows),
        "llm_calls_total": sum(int(r.get("llm_calls") or 0) for r in rows),
        "latency_s": mean_ci(r.get("latency_s") for r in rows),
        "latency_s_median": median(r.get("latency_s") for r in rows),
    }
