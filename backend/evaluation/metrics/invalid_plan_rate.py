"""LLM invalid-plan rate: share of first plans that do not parse, and of parsed plans that break a contract."""

from __future__ import annotations

from collections import Counter
from typing import Iterable

from evaluation.metrics.stats import proportion


def invalid_plan_rate(rows: Iterable[dict]) -> dict:
    """rows: one per mission with
        parse_ok (bool)          the FIRST LLM reply parsed into a well-formed plan
        parse_ok_after_retries   a well-formed plan came out within the retry budget
        violates (bool | None)   that plan breaks >= 1 contract (None if no plan)
        violated_types (list)    contract types it breaks
    Returns rates with 95% Wilson CIs: unparseable (first try and after retries), violating among
    parsed plans, overall invalid (unparseable after retries OR violating), and counts per type."""
    rows = list(rows)
    parsed = [r for r in rows if r.get("parse_ok_after_retries")]
    types = Counter(t for r in parsed for t in set(r.get("violated_types") or []))
    return {
        "n": len(rows),
        "unparseable_first_try": proportion(not r["parse_ok"] for r in rows),
        "unparseable_after_retries": proportion(not r["parse_ok_after_retries"] for r in rows),
        "violating_given_parsed": proportion(bool(r.get("violates")) for r in parsed),
        "invalid_overall": proportion((not r["parse_ok_after_retries"]) or bool(r.get("violates")) for r in rows),
        "violation_type_counts": dict(sorted(types.items())),
        "violation_type_rate_given_parsed": {t: c / len(parsed) for t, c in sorted(types.items())} if parsed else {},
    }
