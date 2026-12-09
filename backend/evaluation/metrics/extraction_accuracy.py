"""Contract extraction: precision / recall per contract type against the missions' ground truth."""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable

from aegis.contracts.schema import Contract


def contract_key(c: Contract | dict) -> tuple:
    """What a contract MEANS, ignoring its name and description: type plus normalised parameters.
    'zones: None' (every zone) is distinct from an explicit list, because they differ when a zone
    is permitted; the same for coverage. Order matters only for sequencing."""
    d = c if isinstance(c, dict) else c.model_dump(mode="json")
    t = d["type"]
    if t == "no_fly_zone":
        return (t, None if d.get("zones") is None else tuple(sorted(d["zones"])))
    if t == "battery_reserve":
        return (t, float(d.get("min_percent", 20.0)), bool(d.get("require_return", True)))
    if t == "waypoint_coverage":
        return (t, None if d.get("checkpoints") is None else tuple(sorted(d["checkpoints"])))
    if t == "sequencing":
        return (t, tuple(d["order"]))
    return (t,)


def extraction_scores(rows: Iterable[dict]) -> dict:
    """rows: one per mission with `truth` and `extracted` (lists of contract dicts; `extracted` is
    None if extraction failed: every truth contract then counts as missed).
    Per type: TP = extracted contract whose key matches a truth contract exactly; FP = extracted but
    unmatched; FN = truth but unmatched. Also: share of missions extracted EXACTLY (as sets)."""
    tp: dict[str, int] = defaultdict(int)
    fp: dict[str, int] = defaultdict(int)
    fn: dict[str, int] = defaultdict(int)
    exact = n = failed = 0
    for r in rows:
        n += 1
        truth = [contract_key(c) for c in r["truth"]]
        got = [contract_key(c) for c in (r["extracted"] or [])]
        failed += r["extracted"] is None
        exact += r["extracted"] is not None and sorted(map(repr, truth)) == sorted(map(repr, got))
        left = list(truth)
        for k in got:
            if k in left:
                left.remove(k)
                tp[k[0]] += 1
            else:
                fp[k[0]] += 1
        for k in left:
            fn[k[0]] += 1
    out = {}
    for t in sorted(set(tp) | set(fp) | set(fn)):
        p = tp[t] / (tp[t] + fp[t]) if tp[t] + fp[t] else None
        rc = tp[t] / (tp[t] + fn[t]) if tp[t] + fn[t] else None
        f1 = 2 * p * rc / (p + rc) if p and rc else (0.0 if p is not None and rc is not None else None)
        out[t] = {"tp": tp[t], "fp": fp[t], "fn": fn[t], "precision": p, "recall": rc, "f1": f1}
    return {"n": n, "extraction_failed": failed, "exact_match_rate": exact / n if n else None, "per_type": out}
