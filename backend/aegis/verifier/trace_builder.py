"""Replays a plan waypoint by waypoint on the grid and builds the state trace (A* is never used here)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from aegis.core.grid import Grid, Position
from aegis.core.plan import Action, ActionType, Plan
from aegis.core.state import DroneConfig, State, StateStatus
from aegis.core.trace import ExecutionTrace


def line_sweep(start: Position, end: Position) -> list[tuple[Position, tuple[Position, ...]]]:
    """Straight flight from `start` to `end` (cell centres), as (cell, touched_cells) per tick.

    This is a supercover traversal: together, the cells and touched cells are exactly the cells
    whose closed square the straight segment intersects, so nothing the line passes through is
    missed.

    - The drone occupies one cell per tick and moves horizontally or vertically, so the occupied
      cells form a 4-connected staircase of exactly |dx| + |dy| cells. This is the cost the
      battery model charges.
    - Where the line passes exactly through a grid corner (e.g. any 45-degree move), the segment
      also touches the cell on the other side of that corner. The staircase steps along x first;
      the other side cell is reported as "touched" on the following tick so that safety checks
      see it: clipping the corner of a zone or obstacle is a violation.
    """
    x, y = start
    x1, y1 = end
    dx, dy = abs(x1 - x), abs(y1 - y)
    sx = 1 if x1 > x else -1
    sy = 1 if y1 > y else -1
    out: list[tuple[Position, tuple[Position, ...]]] = []
    ix = iy = 0
    pending: tuple[Position, ...] = ()
    while ix < dx or iy < dy:
        # The segment's next crossing of a vertical grid line happens at t = (ix + 0.5)/dx, of a
        # horizontal one at t = (iy + 0.5)/dy. Compared in integers. Equal => exact corner.
        lhs, rhs = (1 + 2 * ix) * dy, (1 + 2 * iy) * dx
        if iy >= dy or (ix < dx and lhs <= rhs):
            corner = ix < dx and iy < dy and lhs == rhs
            if corner:
                pending = ((x, y + sy),)  # the cell diagonally skipped past
            x += sx
            ix += 1
            out.append(((x, y), ()))
        else:
            y += sy
            iy += 1
            out.append(((x, y), pending))
            pending = ()
    return out


def line_cells(start: Position, end: Position) -> list[Position]:
    """The cells the drone occupies flying straight from `start` to `end`, excluding `start`."""
    return [cell for cell, _ in line_sweep(start, end)]


Sweep = tuple[tuple[Position, tuple[Position, ...]], ...]


@dataclass(frozen=True)
class HeadProgress:
    """How far the drone has got through the FIRST remaining action, mid-mission.

    leg:   the cells (with corner-touched cells) of that action's ORIGINAL straight line that are
           still to be flown, in order; empty once the drone is on the waypoint.
    phase: "fly"     cells of `leg` are still to be flown;
           "arrive"  on the waypoint, the zero-length arrival tick is still to come;
           "inspect" arrived, only the inspection tick is left.
    """

    leg: Sweep = ()
    phase: str = "fly"

    def __post_init__(self):
        if self.phase not in ("fly", "arrive", "inspect"):
            raise ValueError(f"unknown head phase {self.phase!r}")
        if (self.phase == "fly") != bool(self.leg):
            raise ValueError("phase 'fly' needs leg cells, and only 'fly' may have them")


@dataclass(frozen=True)
class ActionPath:
    """What executing one action from a given point will produce, tick by tick."""

    cells: Sweep          # cells flown, one tick each
    arrive_tick: bool     # a zero-length ARRIVED tick (the drone is already on the waypoint)
    inspect: bool         # an INSPECTING tick at the end

    @property
    def end(self) -> Position | None:
        return self.cells[-1][0] if self.cells else None


def fresh_path(position: Position, action: Action) -> ActionPath:
    """The path of `action` started from `position`: a straight line to its waypoint."""
    cells = tuple(line_sweep(position, action.waypoint))
    return ActionPath(cells=cells, arrive_tick=not cells, inspect=action.type == ActionType.INSPECT)


def remaining_path(position: Position, actions: Sequence[Action], head: HeadProgress | None = None) -> list[ActionPath]:
    """THE "remaining path from here", shared by the simulator (what it will fly) and the verifier
    (what the runtime monitor checks), so the two cannot disagree.

    - Without `head` every action starts fresh: action 0 is a straight line from `position`.
    - With `head` (the drone is part-way through action 0), action 0 is the REST OF ITS ORIGINAL
      LEG (head.leg), then its pending arrival / inspection; it is never re-drawn from the
      drone's current cell, which could cut a different corner than the drone actually flies.
    Later actions are straight lines from where the previous one ends.
    """
    out: list[ActionPath] = []
    pos = position
    for i, action in enumerate(actions):
        if i == 0 and head is not None:
            is_inspect = action.type == ActionType.INSPECT
            path = ActionPath(cells=tuple(head.leg), arrive_tick=head.phase == "arrive",
                              inspect=is_inspect)
        else:
            path = fresh_path(pos, action)
        out.append(path)
        pos = path.end or pos
    return out


def build_trace(
    plan: Plan,
    grid: Grid,
    drone: DroneConfig | None = None,
    initial: State | None = None,
    first_step: int = 0,
    head: HeadProgress | None = None,
) -> ExecutionTrace:
    """Replay `plan` literally and return the trace of states.

    - s_0 is the initial state: `initial` if given (runtime re-verification from mid-mission),
      otherwise the drone at the grid's start cell with a full battery.
    - Each action adds one state per cell flown (battery -= move_cost each). The last of these
      states is ARRIVED. An action whose waypoint is the current cell adds one ARRIVED state.
    - An inspect action then adds an INSPECTING state (battery -= inspect_cost). The checkpoint
      only counts as inspected if the drone is actually on that checkpoint's cell.
    - Nothing is "fixed" here: if the plan flies into an obstacle, off the map, or runs the
      battery below zero, the trace shows it and the verifier reports it.

    `first_step` is the plan-step number given to the first action (used when replaying the
    remaining part of a plan from the middle of a mission). `head` says how far the drone has got
    through that first action (see remaining_path): the replay then continues the original leg.
    """
    drone = drone or DroneConfig()
    if initial is None:
        initial = State(
            index=0,
            step=None,
            position=grid.start_position,
            battery=drone.start_battery,
            status=StateStatus.START,
        )
    else:
        initial = initial.model_copy(update={"index": 0, "inspecting": None, "touched": ()})

    states = [initial]
    pos, battery, inspected = initial.position, initial.battery, tuple(initial.inspected)

    def push(step: int, status: StateStatus, inspecting: str | None = None, touched: tuple = ()) -> None:
        states.append(
            State(
                index=len(states),
                step=step,
                position=pos,
                touched=touched,
                battery=round(battery, 6),
                inspected=inspected,
                status=status,
                inspecting=inspecting,
            )
        )

    paths = remaining_path(pos, plan.actions, head)
    for offset, (action, path) in enumerate(zip(plan.actions, paths)):
        step = first_step + offset
        cells = path.cells
        if path.arrive_tick:
            push(step, StateStatus.ARRIVED)
        for i, (cell, touched) in enumerate(cells):
            pos = cell
            battery -= drone.move_cost
            push(step, StateStatus.ARRIVED if i == len(cells) - 1 else StateStatus.MOVING, touched=touched)

        if path.inspect:
            battery -= drone.inspect_cost
            target = action.target
            success = target is not None and grid.checkpoint_at(pos) == target
            if success and target not in inspected:
                inspected = (*inspected, target)
            push(step, StateStatus.INSPECTING, inspecting=target if success else None)

    return ExecutionTrace(states=states)
