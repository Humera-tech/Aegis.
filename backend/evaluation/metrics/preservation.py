"""Preservation rate: share of original steps kept."""

from __future__ import annotations

from typing import Iterable

from evaluation.metrics.stats import mean_ci


def preservation(rows: Iterable[dict], only_successful: bool = True) -> dict:
    """rows with preservation_lcs, preservation_locked, steps_added, steps_removed (from
    aegis.repair.loop.compute_metrics). By default only missions that needed repair AND ended
    with an accepted plan are counted: an unchanged plan trivially preserves 100%."""
    rows = [r for r in rows if not r.get("initially_valid") and r.get("preservation_lcs") is not None
            and (r.get("success") or not only_successful)]
    return {
        "n": len(rows),
        "preservation_lcs": mean_ci(r["preservation_lcs"] for r in rows),
        "preservation_locked": mean_ci(r.get("preservation_locked") for r in rows),
        "steps_added": mean_ci(r.get("steps_added") for r in rows),
        "steps_removed": mean_ci(r.get("steps_removed") for r in rows),
    }
