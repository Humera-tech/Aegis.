"""A* path search used only during repair."""

from __future__ import annotations

import heapq
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from aegis.core.errors import SearchFailed
from aegis.core.grid import Position
from aegis.core.plan import Action, ActionType, Plan
from aegis.core.state import State
from aegis.core.trace import ExecutionTrace
from aegis.verifier.propositions import SafetyRules
from aegis.verifier.trace_builder import line_sweep

if TYPE_CHECKING:
    from aegis.repair.dependency import RepairWindow

# Rules shared with the verifier (no duplicated logic):
#   - SafetyRules.cell_blocked / battery_ok   (verifier/propositions.py: same atoms the verifier checks)
#   - line_sweep                               (verifier/trace_builder.py: the replay's flight model,
#                                               including corner-touched cells)
# A* moves one cell at a time, which is exactly what line_sweep produces for a unit move, and every
# straight leg we emit afterwards is re-checked with line_sweep, so search and verification agree.


@dataclass(frozen=True)
class SearchResult:
    """Outcome of one A* query. `path` is the full cell sequence start..goal, or empty if not found."""

    found: bool
    path: tuple[Position, ...] = ()
    battery_used: float = 0.0
    reason: str = ""
    expanded: int = 0


def _manhattan(a: Position, b: Position) -> int:
    return abs(a[0] - b[0]) + abs(a[1] - b[1])


def astar(
    start: Position,
    goal: Position,
    rules: SafetyRules,
    start_battery: float,
    goal_extra_cost: float = 0.0,
) -> SearchResult:
    """Cheapest 4-connected route start -> goal that never enters a blocked cell and keeps every
    battery contract (reserve, and the ability to return home) in every state on the way.

    Cost = battery used = moves * move_cost. `goal_extra_cost` is spent at the goal (an inspection)
    and must also be affordable. The start cell itself is not checked (the drone is already there).
    Returns found=False with a clear reason when no such route exists; never a partial path.
    """
    grid, move_cost = rules.grid, rules.drone.move_cost

    blocked = rules.blocking_reason(goal)
    if blocked:
        return SearchResult(False, reason=f"the target {blocked}")

    def arrival_ok(cell: Position, battery: float) -> bool:
        if not rules.battery_ok(cell, battery):
            return False
        return cell != goal or rules.battery_ok(cell, battery - goal_extra_cost)

    if start == goal:
        if arrival_ok(goal, start_battery):
            return SearchResult(True, (start,), 0.0, "already there")
        return SearchResult(False, reason="not enough battery to act at the target while keeping the reserve")

    counter = 0
    open_heap: list[tuple[float, int, int, Position]] = [(_manhattan(start, goal) * move_cost, 0, counter, start)]
    best_g: dict[Position, int] = {start: 0}
    parent: dict[Position, Position] = {}
    expanded = 0
    while open_heap:
        _, g, _, cur = heapq.heappop(open_heap)
        if g != best_g.get(cur):
            continue  # stale entry
        expanded += 1
        if cur == goal:
            path = [cur]
            while cur in parent:
                cur = parent[cur]
                path.append(cur)
            path.reverse()
            return SearchResult(True, tuple(path), g * move_cost, f"{g} moves", expanded)
        for nb in grid.neighbors(cur):
            # A unit move, replayed exactly as the verifier does (no touched cells for unit moves).
            if not rules.segment_clear(cur, nb):
                continue
            ng = g + 1
            if ng >= best_g.get(nb, 1 << 30):
                continue
            if not arrival_ok(nb, start_battery - ng * move_cost):
                continue  # g is minimal here, so if the battery fails now it fails on every route
            best_g[nb] = ng
            parent[nb] = cur
            counter += 1
            heapq.heappush(open_heap, ((ng + _manhattan(nb, goal)) * move_cost, ng, counter, nb))

    # Explain why: blocked off, or only the battery stops it?
    if _reachable(start, goal, rules):
        return SearchResult(
            False,
            reason=f"a safe route to ({goal[0]},{goal[1]}) exists, but none keeps the battery contract "
            f"(battery {start_battery:g} at ({start[0]},{start[1]}))",
            expanded=expanded,
        )
    return SearchResult(
        False,
        reason=f"({goal[0]},{goal[1]}) cannot be reached from ({start[0]},{start[1]}) without entering a "
        "blocked cell (obstacle, no-fly zone or map edge)",
        expanded=expanded,
    )


def _reachable(start: Position, goal: Position, rules: SafetyRules) -> bool:
    seen, queue = {start}, deque([start])
    while queue:
        cur = queue.popleft()
        if cur == goal:
            return True
        for nb in rules.grid.neighbors(cur):
            if nb not in seen and rules.segment_clear(cur, nb):
                seen.add(nb)
                queue.append(nb)
    return False


def _leg_ok(a: Position, b: Position, battery_at_a: float, rules: SafetyRules, extra_at_end: float) -> bool:
    """Would the verifier accept flying straight a -> b? Same sweep, same cell and battery rules."""
    battery = battery_at_a
    sweep = line_sweep(a, b)
    for i, (cell, touched) in enumerate(sweep):
        battery -= rules.drone.move_cost
        if rules.cell_blocked(cell) or any(rules.cell_blocked(t) for t in touched):
            return False
        if not rules.battery_ok(cell, battery):
            return False
        if i == len(sweep) - 1 and extra_at_end and not rules.battery_ok(cell, battery - extra_at_end):
            return False
    return True


def path_to_waypoints(
    path: tuple[Position, ...], rules: SafetyRules, start_battery: float, goal_extra_cost: float = 0.0
) -> list[Position]:
    """Shorten an A* path into as few straight legs as possible (greedy farthest-visible point).

    A straight leg costs |dx|+|dy| moves, never more than the path it replaces, and each leg is
    checked with the verifier's own sweep and rules. The unit steps of the A* path are always
    valid legs, so this never fails. Returns the waypoints after the start, ending at the goal.
    """
    waypoints: list[Position] = []
    i, battery = 0, start_battery
    last = len(path) - 1
    while i < last:
        j = last
        while j > i + 1:
            extra = goal_extra_cost if j == last else 0.0
            if _leg_ok(path[i], path[j], battery, rules, extra):
                break
            j -= 1
        battery -= _manhattan(path[i], path[j]) * rules.drone.move_cost
        waypoints.append(path[j])
        i = j
    return waypoints


# --------------------------------------------------------------------------- search repair


@dataclass
class SearchRepair:
    replacement: list[Action]
    legs: list[str] = field(default_factory=list)  # human-readable summary of each routed leg


def state_before_step(trace: ExecutionTrace, step: int) -> State:
    """The drone's state just before plan step `step` starts (the initial state for step 0)."""
    if step == 0:
        return trace[0]
    previous = trace.states_for_step(step - 1)
    return previous[-1] if previous else trace[0]


def search_repair(plan: Plan, window: "RepairWindow", trace: ExecutionTrace, rules: SafetyRules) -> SearchRepair:
    """Rebuild the window as: [detour moves] + required action, for each required action in order.

    Each required action (an inspection, a return to base, or the move whose endpoint the next
    locked step starts from) is kept exactly; only the route to it changes. Raises SearchFailed if
    any leg has no valid route.
    """
    drone = rules.drone
    cur, battery = window.from_position, window.from_battery
    replacement: list[Action] = []
    legs: list[str] = []
    for action in window.required:
        extra = drone.inspect_cost if action.type == ActionType.INSPECT else 0.0
        result = astar(cur, action.waypoint, rules, battery, goal_extra_cost=extra)
        if not result.found:
            raise SearchFailed(f"no valid route for '{action.describe()}' from ({cur[0]},{cur[1]}): {result.reason}")
        waypoints = path_to_waypoints(result.path, rules, battery, goal_extra_cost=extra)
        for w in waypoints[:-1]:
            replacement.append(Action(type=ActionType.MOVE, waypoint=w))
        replacement.append(action)
        used = sum(_manhattan(a, b) for a, b in zip([cur, *waypoints[:-1]], waypoints)) * drone.move_cost
        legs.append(
            f"({cur[0]},{cur[1]}) -> {action.describe()} via "
            + (", ".join(f"({w[0]},{w[1]})" for w in waypoints[:-1]) or "a straight line")
        )
        battery -= used + extra
        cur = action.waypoint
    return SearchRepair(replacement=replacement, legs=legs)
