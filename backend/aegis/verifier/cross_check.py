"""Independent by-definition checker, used to measure the verifier's accuracy (evaluation).

It decides every contract directly from its definition in docs/contract_dsl.md, sharing NO code
with the verifier's decision path: no LTLf formulas or evaluator, no proposition labeler, no
trace builder, no line_sweep, no Grid.return_distance. Only the map/plan/contract data models
are shared.

- Cells a straight leg touches: an exact segment / closed-square intersection test (Liang-Barsky
  clipping with Fractions) over the leg's bounding box.
- Cells the drone occupies, in order: the times t at which the segment crosses vertical and
  horizontal grid lines, sorted (x first on a tie, as the DSL defines), one cell per crossing.
- Distance home: its own breadth-first search (avoid obstacles and every zone; if base is not
  reachable that way, avoid only obstacles; otherwise infinite).

The verifier and this checker should agree on every plan; evaluation/experiments/
run_verification_accuracy.py measures how often they do.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Iterable

from aegis.contracts.schema import Contract
from aegis.contracts.templates import (
    BatteryReserve,
    NoFlyZone,
    ObstacleAvoidance,
    ReturnToBase,
    Sequencing,
    WaypointCoverage,
)
from aegis.core.grid import Grid, Position
from aegis.core.plan import ActionType, Plan
from aegis.core.state import DroneConfig

EPS = 1e-9


def touched_cells(a: Position, b: Position) -> set[Position]:
    """Every cell whose closed unit square (centred on the cell) intersects segment a-b."""
    (x0, y0), (x1, y1) = a, b
    out = set()
    for cx in range(min(x0, x1) - 1, max(x0, x1) + 2):
        for cy in range(min(y0, y1) - 1, max(y0, y1) + 2):
            if _segment_hits_square((x0, y0), (x1, y1), cx, cy):
                out.add((cx, cy))
    return out


def _segment_hits_square(a, b, cx, cy) -> bool:
    lo, hi = Fraction(0), Fraction(1)
    half = Fraction(1, 2)
    for p0, d, low, high in ((a[0], b[0] - a[0], cx - half, cx + half), (a[1], b[1] - a[1], cy - half, cy + half)):
        if d == 0:
            if not (low <= p0 <= high):
                return False
            continue
        t1, t2 = Fraction(low - p0, 1) / d, Fraction(high - p0, 1) / d
        if t1 > t2:
            t1, t2 = t2, t1
        lo, hi = max(lo, t1), min(hi, t2)
        if lo > hi:
            return False
    return True


def occupied_cells(a: Position, b: Position) -> list[Position]:
    """The drone's cells after each move along a-b (|dx|+|dy| of them, start excluded)."""
    (x, y), (x1, y1) = a, b
    dx, dy = abs(x1 - x), abs(y1 - y)
    sx, sy = (1 if x1 > x else -1), (1 if y1 > y else -1)
    events = [(Fraction(2 * i + 1, 2 * dx), 0) for i in range(dx)] + [(Fraction(2 * j + 1, 2 * dy), 1) for j in range(dy)]
    cells = []
    for _, axis in sorted(events):
        if axis == 0:
            x += sx
        else:
            y += sy
        cells.append((x, y))
    return cells


def distances_home(grid: Grid) -> dict[Position, int]:
    obstacles = {c for r in grid.obstacles for c in r.cell_set()}
    zones = {c for r in grid.restricted_zones for c in r.cell_set()}

    def bfs(blocked: set) -> dict:
        dist = {grid.base: 0}
        q = deque([grid.base])
        while q:
            x, y = q.popleft()
            for n in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if 0 <= n[0] < grid.width and 0 <= n[1] < grid.height and n not in dist and n not in blocked:
                    dist[n] = dist[(x, y)] + 1
                    q.append(n)
        return dist

    strict = bfs((obstacles | zones) - {grid.base})
    return {**bfs(obstacles), **strict}


@dataclass
class _State:
    pos: Position
    cells: set  # every cell this state's movement touched (incl. pos)
    battery: float
    inspected: tuple
    step: int | None


@dataclass
class CrossCheckResult:
    passed: bool
    contracts: dict[str, bool] = field(default_factory=dict)
    steps_violating: dict[str, set[int]] = field(default_factory=dict)  # geometric contracts only
    well_formed: set[str] = field(default_factory=set)


def replay(plan: Plan, grid: Grid, drone: DroneConfig) -> list[_State]:
    pos = grid.start if grid.start is not None else grid.base
    battery, inspected = drone.start_battery, ()
    states = [_State(pos, {pos}, battery, inspected, None)]
    for k, a in enumerate(plan.actions):
        start = pos
        moves = occupied_cells(start, a.waypoint)
        all_touched = touched_cells(start, a.waypoint)
        if not moves:
            states.append(_State(pos, {pos}, battery, inspected, k))
        for cell in moves:
            pos = cell
            battery -= drone.move_cost
            # attribute every touched cell of the leg to the leg's states; geometric verdicts are per step
            states.append(_State(pos, {pos}, battery, inspected, k))
        if moves:
            states[-1].cells = set(all_touched) - {start} | {pos}
        if a.type == ActionType.INSPECT:
            battery -= drone.inspect_cost
            cp = next((c for c in grid.checkpoints if c.pos == pos), None)
            if cp is not None and cp.id == a.target and a.target not in inspected:
                inspected = (*inspected, a.target)
            states.append(_State(pos, {pos}, battery, inspected, k))
    return states


def independent_check(plan: Plan, grid: Grid, contracts: Iterable[Contract], drone: DroneConfig | None = None) -> CrossCheckResult:
    drone = drone or DroneConfig()
    states = replay(plan, grid, drone)
    obstacles = {c for r in grid.obstacles for c in r.cell_set()}
    zone_cells = {r.id: r.cell_set() for r in grid.restricted_zones}
    in_map = lambda c: 0 <= c[0] < grid.width and 0 <= c[1] < grid.height  # noqa: E731
    out = CrossCheckResult(passed=True)

    def geometric(name: str, bad) -> None:
        steps = {s.step for s in states if any(bad(c) for c in s.cells)}
        out.contracts[name] = not steps
        out.steps_violating[name] = {st for st in steps if st is not None}

    home = None
    for c in contracts:
        if isinstance(c, ObstacleAvoidance):
            geometric(c.name, lambda cell: not in_map(cell) or cell in obstacles)
        elif isinstance(c, NoFlyZone):
            ids = c.zones if c.zones is not None else list(zone_cells)
            cells = set().union(*(zone_cells[z] for z in ids)) if ids else set()
            geometric(c.name, lambda cell, cells=cells: cell in cells)
        elif isinstance(c, BatteryReserve):
            reserve = drone.battery_capacity * c.min_percent / 100.0
            if c.require_return and home is None:
                home = distances_home(grid)
            ok = True
            for s in states:
                if s.battery < reserve - EPS:
                    ok = False
                elif c.require_return:
                    d = home.get(s.pos)
                    if d is None or s.battery - d * drone.move_cost < reserve - EPS:
                        ok = False
            out.contracts[c.name] = ok
        elif isinstance(c, WaypointCoverage):
            ids = c.checkpoints if c.checkpoints is not None else [cp.id for cp in grid.checkpoints]
            out.contracts[c.name] = all(i in states[-1].inspected for i in ids)
        elif isinstance(c, Sequencing):
            def first(cp):
                return next((i for i, s in enumerate(states) if cp in s.inspected), None)
            ok = True
            for a_, b_ in zip(c.order, c.order[1:]):
                fb = first(b_)
                if fb is not None and (first(a_) is None or first(a_) > fb):
                    ok = False
            out.contracts[c.name] = ok
        elif isinstance(c, ReturnToBase):
            out.contracts[c.name] = states[-1].pos == grid.base

    for a in plan.actions:  # well-formedness, as defined in docs/contract_dsl.md section 5
        if not in_map(a.waypoint):
            out.well_formed.add("waypoint_out_of_bounds")
        if a.type == ActionType.INSPECT:
            cp = next((c for c in grid.checkpoints if c.id == a.target), None)
            if cp is None:
                out.well_formed.add("unknown_checkpoint")
            elif cp.pos != a.waypoint:
                out.well_formed.add("inspect_wrong_cell")
        if a.type == ActionType.RETURN_TO_BASE and a.waypoint != grid.base:
            out.well_formed.add("return_not_at_base")
    out.passed = all(out.contracts.values()) and not out.well_formed
    return out
