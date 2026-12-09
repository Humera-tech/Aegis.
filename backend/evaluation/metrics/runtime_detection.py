"""Violations caught before the robot reached them (runtime experiments)."""

from __future__ import annotations

from collections import Counter
from typing import Iterable

from evaluation.metrics.stats import mean_ci, median, proportion


def runtime_detection(rows: Iterable[dict]) -> dict:
    """rows: one per (run, approach) with
        actual_violations (int), outcome (str), detection_lead_ticks (int | None),
        checkpoints_done (int), checkpoints_planned (int), extra_battery_used (float),
        repair_triggered (bool), operator_review_needed (bool),
        would_violate_unmonitored (bool): the no_monitor run of the SAME world violated.
    A false alarm is a repair triggered in a run where flying on unmonitored would NOT have violated."""
    rows = list(rows)
    triggered = [r for r in rows if r.get("repair_triggered")]
    leads = [r["detection_lead_ticks"] for r in rows if r.get("detection_lead_ticks") is not None]
    return {
        "n": len(rows),
        "runs_with_violation": proportion(r["actual_violations"] > 0 for r in rows),
        "violations_total": sum(r["actual_violations"] for r in rows),
        "outcomes": dict(sorted(Counter(r["outcome"] for r in rows).items())),
        "detection_lead_ticks": mean_ci(leads),
        "detection_lead_ticks_median": median(leads),
        "checkpoint_completion": mean_ci(
            r["checkpoints_done"] / r["checkpoints_planned"] for r in rows if r.get("checkpoints_planned")),
        "extra_battery_used": mean_ci(r.get("extra_battery_used") for r in rows),
        "repair_triggered": proportion(bool(r.get("repair_triggered")) for r in rows),
        "operator_review_needed": proportion(bool(r.get("operator_review_needed")) for r in rows),
        "false_alarm_rate": proportion(not r["would_violate_unmonitored"] for r in triggered),
    }


def lead_histogram(rows: Iterable[dict]) -> dict[int, int]:
    return dict(sorted(Counter(r["detection_lead_ticks"] for r in rows
                               if r.get("detection_lead_ticks") is not None).items()))
