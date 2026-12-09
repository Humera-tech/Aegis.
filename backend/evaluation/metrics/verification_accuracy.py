"""Verifier vs the independent by-definition checker (aegis/verifier/cross_check.py)."""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable

from evaluation.metrics.stats import proportion


def confusion(pairs: Iterable[tuple[bool, bool]]) -> dict:
    """pairs of (verifier_passed, reference_passed); "positive" = the plan is UNSAFE."""
    tp = fp = fn = tn = 0
    for v, ref in pairs:
        if not ref and not v:
            tp += 1
        elif ref and not v:
            fp += 1
        elif not ref and v:
            fn += 1
        else:
            tn += 1
    n = tp + fp + fn + tn
    return {"n": n, "tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "agreement": proportion([True] * (tp + tn) + [False] * (fp + fn)),
            "precision": tp / (tp + fp) if tp + fp else None,
            "recall": tp / (tp + fn) if tp + fn else None}


def verification_accuracy(rows: Iterable[dict]) -> dict:
    """rows: one per (plan, contract set) with verifier_passed, reference_passed, and
    per_contract: {type: [verifier_passed, reference_passed], ...} (one entry per contract)."""
    rows = list(rows)
    per_type: dict[str, list[tuple[bool, bool]]] = defaultdict(list)
    for r in rows:
        for t, pairs in (r.get("per_contract") or {}).items():
            per_type[t] += [tuple(p) for p in pairs]
    return {
        "plan_level": confusion((r["verifier_passed"], r["reference_passed"]) for r in rows),
        "contract_level": {t: confusion(p) for t, p in sorted(per_type.items())},
        "steps_agree": proportion(r.get("steps_agree") for r in rows),
    }
