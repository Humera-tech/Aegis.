"""Replays a plan waypoint by waypoint on the grid and builds the state trace (A* is never used here)."""

from __future__ import annotations

from aegis.core.grid import Grid, Position
from aegis.core.plan import ActionType, Plan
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


def build_trace(
    plan: Plan,
    grid: Grid,
    drone: DroneConfig | None = None,
    initial: State | None = None,
    first_step: int = 0,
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
    remaining part of a plan from the middle of a mission).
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

    for offset, action in enumerate(plan.actions):
        step = first_step + offset
        cells = line_sweep(pos, action.waypoint)
        if not cells:
            push(step, StateStatus.ARRIVED)
        for i, (cell, touched) in enumerate(cells):
            pos = cell
            battery -= drone.move_cost
            push(step, StateStatus.ARRIVED if i == len(cells) - 1 else StateStatus.MOVING, touched=touched)

        if action.type == ActionType.INSPECT:
            battery -= drone.inspect_cost
            target = action.target
            success = target is not None and grid.checkpoint_at(pos) == target
            if success and target not in inspected:
                inspected = (*inspected, target)
            push(step, StateStatus.INSPECTING, inspecting=target if success else None)

    return ExecutionTrace(states=states)
