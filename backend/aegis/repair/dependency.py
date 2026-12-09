"""Dependency analysis: computes the repair region; all other steps are locked."""

from __future__ import annotations

from collections import deque
from typing import Iterable

from pydantic import BaseModel, ConfigDict, Field

from aegis.contracts.schema import Contract
from aegis.contracts.templates import ContractType, Sequencing, WaypointCoverage
from aegis.core.errors import RepairWindowError
from aegis.core.grid import INF, Grid, Position
from aegis.core.plan import Action, ActionType, Plan
from aegis.core.trace import ExecutionTrace
from aegis.repair.astar import state_before_step
from aegis.verifier.counterexample import (
    INSPECT_WRONG_CELL,
    RETURN_NOT_AT_BASE,
    UNKNOWN_CHECKPOINT,
    WAYPOINT_OUT_OF_BOUNDS,
    WELL_FORMED,
    Counterexample,
)
from aegis.verifier.propositions import SafetyRules
from aegis.verifier.result import VerificationResult


class RepairWindow(BaseModel):
    """The part of the plan one repair may touch.

    Steps [start, end) are replaced; start == end means "insert new steps before step `start`".
    `unlocked` are the steps inside the window the repair may change; every other step (all steps
    outside the window, and any listed in `locked` inside it) must survive unchanged and in order.
    """

    model_config = ConfigDict(frozen=True)

    start: int
    end: int
    unlocked: list[int]
    locked: list[int]
    required: list[Action] = Field(
        default_factory=list,
        description="Actions the replacement must still perform, in order (search repair routes between them).",
    )
    from_position: Position = Field(description="Where the drone is when the window starts.")
    from_battery: float
    continues_with: int | None = Field(
        default=None, description="Index (in the current plan) of the locked step that follows the window, if any."
    )
    reason: str
    widened_by: int = 0

    @property
    def is_insertion(self) -> bool:
        return self.start == self.end

    def describe(self) -> str:
        if self.is_insertion:
            return f"insert before step {self.start}" if self.continues_with is not None else "append at the end"
        return f"steps {self.start}..{self.end - 1}" if self.end - self.start > 1 else f"step {self.start}"


def _xy(p: Position) -> str:
    return f"({p[0]},{p[1]})"


def _correct(action: Action, grid: Grid) -> Action:
    """Fix an inspect/return action's waypoint to where it must be (the step is unlocked anyway)."""
    if action.type == ActionType.INSPECT:
        cp = grid.checkpoint(action.target or "")
        if cp is not None and cp.pos != action.waypoint:
            return action.model_copy(update={"waypoint": cp.pos})
    if action.type == ActionType.RETURN_TO_BASE and action.waypoint != grid.base:
        return action.model_copy(update={"waypoint": grid.base})
    return action


def essential_actions(actions: list[Action], grid: Grid, rules: SafetyRules, keep_last: bool) -> list[Action]:
    """What a stretch of plan must still achieve: its inspections and returns to base, plus (if
    `keep_last`) its final waypoint, because the next locked step starts from there. Moves into
    blocked cells are never kept. Unknown-checkpoint inspections are dropped."""
    out: list[Action] = []
    for i, a in enumerate(actions):
        a = _correct(a, grid)
        if a.type == ActionType.INSPECT and grid.checkpoint(a.target or "") is None:
            continue
        if a.type in (ActionType.INSPECT, ActionType.RETURN_TO_BASE):
            out.append(a)
        elif keep_last and i == len(actions) - 1 and not rules.cell_blocked(a.waypoint):
            out.append(a)
    return out


def _step_positions(plan: Plan, trace: ExecutionTrace) -> list[Position]:
    """pos[i] = where the drone is after step i-1, i.e. where step i starts (pos[n] = final position)."""
    return [state_before_step(trace, i).position for i in range(len(plan.actions))] + [trace.final.position]


def _first_inspect_step(trace: ExecutionTrace, checkpoint: str) -> int | None:
    for s in trace:
        if s.inspecting == checkpoint:
            return s.step
    return None


def analyze(
    plan: Plan,
    result: VerificationResult,
    violation: Counterexample,
    grid: Grid,
    contracts: Iterable[Contract],
    rules: SafetyRules,
    widen: int = 0,
) -> RepairWindow:
    """Compute the repair window for one violation. Raises RepairWindowError if none exists."""
    contracts = list(contracts)
    n = len(plan.actions)
    trace = result.trace
    v = violation
    ctype = v.contract_type
    keep_lock_inside: set[int] = set()

    if ctype in (ContractType.NO_FLY_ZONE, ContractType.OBSTACLE_AVOIDANCE) or (
        ctype == WELL_FORMED and v.issue == WAYPOINT_OUT_OF_BOUNDS
    ):
        k = _require_step(v)
        end = k + 1
        # A move whose waypoint is itself forbidden cannot be kept: extend to the next usable waypoint.
        while end < n and plan.actions[end - 1].type == ActionType.MOVE and rules.cell_blocked(plan.actions[end - 1].waypoint):
            end += 1
        start = k
        required = essential_actions(plan.actions[start:end], grid, rules, keep_last=True)
        frm = state_before_step(trace, start).position
        target = required[-1].waypoint if required else None
        reason = (
            f"{v.reason}. Window: {('step ' + str(k)) if end == k + 1 else f'steps {k}..{end - 1}'}, the bad flight. "
            f"It starts where step {k - 1} ended, {_xy(frm)}" if k > 0 else
            f"{v.reason}. Window: {('step ' + str(k)) if end == k + 1 else f'steps {k}..{end - 1}'}, the bad flight. "
            f"It starts at the start position {_xy(frm)}"
        )
        reason += f", and must still arrive at {_xy(target)}" if target else ", and its forbidden waypoint is dropped"
        reason += " so the following steps continue unchanged." if end < n else "."

    elif ctype == ContractType.BATTERY_RESERVE:
        k = _require_step(v, "the battery is already below the reserve before the first step")
        start, end = k, n
        required = essential_actions(plan.actions[start:end], grid, rules, keep_last=True)
        reason = (
            f"{v.reason}. Window: steps {k}..{n - 1}. It starts at step {k}, the first step where the battery "
            f"goes wrong, and runs to the end of the plan, because every later step's battery depends on what "
            f"the earlier steps use: changing step {k} changes the battery of steps {k + 1}..{n - 1} too. "
            f"Steps 0..{k - 1} stay locked; inside the window only the route changes, every inspection and "
            "the return to base are kept." if k > 0 else
            f"{v.reason}. Window: the whole plan (steps 0..{n - 1}), because the battery already goes wrong in "
            "step 0 and every later step's battery depends on the earlier ones. Inspections and the return are kept."
        )

    elif ctype == ContractType.RETURN_TO_BASE or (ctype == WELL_FORMED and v.issue == RETURN_NOT_AT_BASE):
        last = plan.actions[-1] if plan.actions else None
        rtb = Action(type=ActionType.RETURN_TO_BASE, waypoint=grid.base)
        if ctype == WELL_FORMED:
            k = _require_step(v)
            start, end = k, k + 1
            reason = f"{v.reason}. Window: step {k}, redirected to the base {_xy(grid.base)}."
        elif last is not None and last.type == ActionType.RETURN_TO_BASE:
            start, end = n - 1, n
            reason = f"{v.reason}. Window: the final return (step {n - 1}), redirected to the base {_xy(grid.base)}."
        else:
            start = end = n
            reason = (
                f"{v.reason}. Window: insertion after the last step; a return to base {_xy(grid.base)} is "
                "appended and every existing step stays locked."
            )
        required = [rtb]

    elif ctype == WELL_FORMED and v.issue == INSPECT_WRONG_CELL:
        k = _require_step(v)
        start, end = k, k + 1
        required = [_correct(plan.actions[k], grid)]
        reason = f"{v.reason}. Window: step {k}, flown to the checkpoint's real cell {_xy(required[0].waypoint)}."

    elif ctype == WELL_FORMED and v.issue == UNKNOWN_CHECKPOINT:
        k = _require_step(v)
        start, end = k, k + 1
        required = []
        reason = f"{v.reason}. Window: step {k}; the map has checkpoints {grid.checkpoint_ids}."

    elif ctype == ContractType.WAYPOINT_COVERAGE:
        start, required, reason = _coverage_insertion(plan, trace, v, grid, contracts, rules)
        end = start

    elif ctype == ContractType.SEQUENCING:
        start, end, keep_lock_inside, required, reason = _ordering_window(plan, trace, v, grid, contracts)

    else:
        raise RepairWindowError(f"no dependency rule for violation of {v.contract_name} ({ctype})")

    return _build(plan, trace, grid, rules, start, end, keep_lock_inside, required, reason, widen)


def _require_step(v: Counterexample, why: str | None = None) -> int:
    if v.step_index is None:
        raise RepairWindowError(why or f"{v.reason}: the initial state already breaks the rule, no step can fix it")
    return v.step_index


def _build(plan, trace, grid, rules, start, end, keep_lock_inside, required, reason, widen) -> RepairWindow:
    n = len(plan.actions)
    if widen:
        new_start, new_end = max(0, start - widen), min(n, end + widen)
        before = essential_actions(plan.actions[new_start:start], grid, rules, keep_last=False)
        after = essential_actions(plan.actions[end:new_end], grid, rules, keep_last=new_end < n)
        required = before + list(required) + after
        reason += (
            f" The same violation already failed twice, so the window is widened by {widen} step(s) on each "
            f"side: steps {new_start}..{new_end - 1}."
        )
        start, end = new_start, new_end
    unlocked = [i for i in range(start, end) if i not in keep_lock_inside]
    locked = [i for i in range(n) if i not in unlocked]
    before = state_before_step(trace, start) if start < n else trace.final
    return RepairWindow(
        start=start,
        end=end,
        unlocked=unlocked,
        locked=locked,
        required=required,
        from_position=before.position,
        from_battery=before.battery,
        continues_with=end if end < n else None,
        reason=reason,
        widened_by=widen,
    )


def _bfs_from(cell: Position, rules: SafetyRules) -> dict[Position, int]:
    dist = {cell: 0}
    queue = deque([cell])
    while queue:
        cur = queue.popleft()
        for nb in rules.grid.neighbors(cur):
            if nb not in dist and not rules.cell_blocked(nb):
                dist[nb] = dist[cur] + 1
                queue.append(nb)
    return dist


def _order_constraints(checkpoint: str, contracts: list[Contract]) -> tuple[set[str], set[str]]:
    """Checkpoints that must be inspected before / after `checkpoint` according to sequencing contracts."""
    before: set[str] = set()
    after: set[str] = set()
    for c in contracts:
        if isinstance(c, Sequencing) and checkpoint in c.order:
            i = c.order.index(checkpoint)
            before |= set(c.order[:i])
            after |= set(c.order[i + 1:])
    return before, after


def _coverage_insertion(plan, trace, v, grid, contracts, rules) -> tuple[int, list[Action], str]:
    """Where to insert an inspection of the first missing checkpoint: the cheapest detour from the
    existing route, among the insertion points the sequencing contracts allow."""
    contract = next((c for c in contracts if isinstance(c, WaypointCoverage) and c.name == v.contract_name), None)
    targets = grid.checkpoint_ids if contract is None or contract.checkpoints is None else contract.checkpoints
    missing = [c for c in targets if c not in trace.final.inspected]
    if not missing:
        raise RepairWindowError(f"{v.reason}: but no checkpoint is missing")
    cp_id = missing[0]
    cp = grid.checkpoint(cp_id)
    if rules.cell_blocked(cp.pos):
        raise RepairWindowError(f"checkpoint {cp_id} cannot be inspected: {rules.blocking_reason(cp.pos)}")

    n = len(plan.actions)
    pos = _step_positions(plan, trace)
    must_before, must_after = _order_constraints(cp_id, contracts)
    lo, hi = 0, n
    for other in must_before:  # insert after these inspections
        s = _first_inspect_step(trace, other)
        if s is not None:
            lo = max(lo, s + 1)
    for other in must_after:   # insert before these inspections
        s = _first_inspect_step(trace, other)
        if s is not None:
            hi = min(hi, s)
    if plan.actions and plan.actions[-1].type == ActionType.RETURN_TO_BASE:
        hi = min(hi, n - 1)    # never after the final return home
    if lo > hi:
        raise RepairWindowError(
            f"checkpoint {cp_id} is missing, but the sequencing contracts leave no place to insert it "
            f"(it must come after step {lo - 1} and before step {hi})"
        )

    dist = _bfs_from(cp.pos, rules)
    best: tuple[float, int] | None = None
    for i in range(lo, hi + 1):
        prev = pos[i]
        go = dist.get(prev, INF)
        if i < n:
            nxt = plan.actions[i].waypoint
            back = dist.get(nxt, INF)
            existing = abs(prev[0] - nxt[0]) + abs(prev[1] - nxt[1])
            detour = go + back - existing
        else:
            detour = go
        if detour < INF and (best is None or detour < best[0]):
            best = (detour, i)
    if best is None:
        raise RepairWindowError(f"checkpoint {cp_id} cannot be reached from any point of the route")
    detour, i = best

    order_note = ""
    if must_before or must_after:
        parts = []
        if must_before:
            parts.append("after " + ", ".join(sorted(must_before)))
        if must_after:
            parts.append("before " + ", ".join(sorted(must_after)))
        order_note = f", and the sequencing contracts allow it here ({' and '.join(parts)})"
    where = f"between step {i - 1} and step {i}" if 0 < i < n else ("before step 0" if i == 0 else f"after step {n - 1}")
    reason = (
        f"{v.reason}. Window: insertion {where}, starting from {_xy(pos[i])}. This is the cheapest detour from the "
        f"existing route to {cp_id} at {_xy(cp.pos)} (about {detour:g} extra moves){order_note}. "
        "Every existing step stays locked."
    )
    return i, [Action(type=ActionType.INSPECT, waypoint=cp.pos, target=cp_id)], reason


def _ordering_window(plan, trace, v, grid, contracts):
    """The out-of-order inspections and the moves between them. Inspections of other checkpoints
    in between stay locked (they are not part of the conflict)."""
    contract = next((c for c in contracts if isinstance(c, Sequencing) and c.name == v.contract_name), None)
    k = _require_step(v)
    pair = None
    if contract is not None:
        for earlier, later in zip(contract.order, contract.order[1:]):
            if later in v.state.inspected and earlier not in v.state.inspected:
                pair = (earlier, later)
                break
    if pair is None:
        raise RepairWindowError(f"{v.reason}: could not identify the out-of-order pair")
    earlier, later = pair
    j = _first_inspect_step(trace, earlier)
    end = (j + 1) if j is not None and j > k else k + 1
    keep_locked = {i for i in range(k + 1, end - 1) if plan.actions[i].type != ActionType.MOVE}
    required = [
        Action(type=ActionType.INSPECT, waypoint=grid.checkpoint(earlier).pos, target=earlier),
        Action(type=ActionType.INSPECT, waypoint=grid.checkpoint(later).pos, target=later),
    ]
    span = f"steps {k}..{end - 1}" if end - k > 1 else f"step {k}"
    reason = f"{v.reason}. Window: {span}: the inspection of {later} (step {k})"
    reason += f" and of {earlier} (step {j}), plus the moves between them" if j is not None and j > k else (
        f"; {earlier} is never inspected, so the replacement must inspect {earlier} first"
    )
    if keep_locked:
        reason += f". Steps {sorted(keep_locked)} inspect other checkpoints and stay LOCKED inside the window"
    reason += "."
    return k, end, keep_locked, required, reason
