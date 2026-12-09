"""Repair success rate and iterations."""

from __future__ import annotations

from typing import Iterable

from evaluation.metrics.stats import mean_ci, proportion


def repair_success(rows: Iterable[dict]) -> dict:
    """rows: one per mission with
        success (bool)            the method ends with a plan the verifier accepts
        initially_valid (bool)    the initial plan already passed (no repair needed)
        attempts (int)            repair / regeneration rounds used
    Success counts every mission, including ones whose initial plan failed to parse (they fail)."""
    rows = list(rows)
    needed = [r for r in rows if not r.get("initially_valid")]
    return {
        "n": len(rows),
        "success": proportion(r["success"] for r in rows),
        "success_when_repair_needed": proportion(r["success"] for r in needed),
        "initially_valid": proportion(bool(r.get("initially_valid")) for r in rows),
        "attempts": mean_ci(r.get("attempts") for r in needed),
        "attempts_when_successful": mean_ci(r.get("attempts") for r in needed if r["success"]),
    }
