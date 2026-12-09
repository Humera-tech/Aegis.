"""Replaces the repair region in the plan and rejects any change to locked steps."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

from aegis.core.errors import SpliceRejected
from aegis.core.plan import Action, Plan, PlanSource


@dataclass(frozen=True)
class SpliceResult:
    plan: Plan
    origins: list[int | None]  # for each new step: index of the step it is in the input plan, or None if new
    locked_map: dict[int, int]  # locked step index (input plan) -> its index in the new plan
    window: tuple[int, int]     # where the replacement sits in the new plan: [start, end)


def splice(plan: Plan, start: int, end: int, replacement: Sequence[Action], locked: Iterable[int]) -> SpliceResult:
    """New plan = plan[:start] + replacement + plan[end:], renumbered from 0.

    Every locked step must survive unchanged and in the same order. Steps outside the window
    survive by construction; locked steps inside the window must appear in `replacement`
    identically and in their original relative order. Anything else raises SpliceRejected,
    so a bad replacement can never slip through.
    """
    n = len(plan.actions)
    if not 0 <= start <= end <= n:
        raise SpliceRejected(f"window [{start}, {end}) is outside the plan (0..{n})")
    locked = sorted(set(locked))
    bad = [i for i in locked if not 0 <= i < n]
    if bad:
        raise SpliceRejected(f"locked steps {bad} do not exist in a plan of {n} steps")
    replacement = list(replacement)
    inside = [i for i in locked if start <= i < end]

    # Locked steps inside the window: must be an in-order subsequence of the replacement.
    matched: dict[int, int] = {}  # plan index -> replacement index
    r = 0
    for i in inside:
        while r < len(replacement) and replacement[r] != plan.actions[i]:
            r += 1
        if r == len(replacement):
            action = plan.actions[i]
            if any(a == action for a in replacement):
                raise SpliceRejected(f"locked step {i} ({action.describe()}) was moved out of order")
            raise SpliceRejected(f"locked step {i} ({action.describe()}) was changed or removed")
        matched[i] = r
        r += 1

    # Unlocked window steps that reappear unchanged (e.g. the original inspect after a detour):
    # match greedily between the locked anchors, for bookkeeping only.
    origins_rep: list[int | None] = [None] * len(replacement)
    for i, ri in matched.items():
        origins_rep[ri] = i
    anchors = [(start - 1, -1)] + sorted(matched.items()) + [(end, len(replacement))]
    for (pi, ri), (pj, rj) in zip(anchors, anchors[1:]):
        w = pi + 1
        for k in range(ri + 1, rj):
            for cand in range(w, pj):
                if plan.actions[cand] == replacement[k]:
                    origins_rep[k] = cand
                    w = cand + 1
                    break

    actions = plan.actions[:start] + replacement + plan.actions[end:]
    origins = list(range(start)) + origins_rep + list(range(end, n))
    locked_map = {i: (i if i < start else (start + matched[i] if i < end else i - (end - start) + len(replacement)))
                  for i in locked}

    # Independent double check of the guarantee, on the finished plan.
    positions = [locked_map[i] for i in locked]
    if positions != sorted(positions) or any(actions[locked_map[i]] != plan.actions[i] for i in locked):
        raise SpliceRejected("internal check failed: a locked step moved or changed")  # pragma: no cover

    new_plan = Plan(
        actions=actions,
        version=plan.version,
        source=PlanSource.REPAIR,
        parent_version=plan.version,
    )
    return SpliceResult(plan=new_plan, origins=origins, locked_map=locked_map, window=(start, start + len(replacement)))


# --------------------------------------------------------------------------- preservation metrics


def lcs_length(a: Sequence[Action], b: Sequence[Action], allowed: set[int] | None = None) -> int:
    """Longest common subsequence of two action lists; only a[i] with i in `allowed` may match."""
    prev = [0] * (len(b) + 1)
    for i, x in enumerate(a):
        cur = [0] * (len(b) + 1)
        can_match = allowed is None or i in allowed
        for j, y in enumerate(b):
            cur[j + 1] = prev[j] + 1 if can_match and x == y else max(prev[j + 1], cur[j])
        prev = cur
    return prev[-1]


def preserved_locked_steps(original: Plan, locked: Iterable[int], final: Plan) -> int:
    """How many of the original locked steps appear unchanged, in order, in the final plan."""
    return lcs_length(original.actions, final.actions, allowed=set(locked))


def preservation_lcs(original: Plan, final: Plan) -> float:
    """LCS(original steps, final steps) / original step count. Two steps are the same only if their
    action type, waypoint and target are all identical. 1.0 for an empty original plan. Needs no
    verifier result, so it measures AEGIS repair and full regeneration on exactly the same scale."""
    n = len(original.actions)
    return round(lcs_length(original.actions, final.actions) / n, 4) if n else 1.0
