"""Labels each state: in_restricted, in_obstacle, battery_ok, can_return, at_base, inspected_X."""

from __future__ import annotations

from typing import Callable, Iterable

from aegis.core.errors import FormulaError
from aegis.core.grid import Grid
from aegis.core.state import DroneConfig, State
from aegis.core.trace import ExecutionTrace

# Atomic propositions are strings. Parametrised ones use "kind:argument".
#
#   in_bounds             state (and every cell touched flying into it) is on the map
#   in_obstacle           state's cell, or a cell touched flying into it, is an obstacle
#   in_restricted         ... is inside any restricted zone
#   in_zone:<ZONE>        ... is inside restricted zone <ZONE>
#   ("touched" = a cell whose corner the straight flight line passed exactly through; see
#   verifier/trace_builder.line_sweep.) The atoms below use the occupied cell only.
#   at_base               state is on the base cell
#   battery_ok:<P>        battery >= P% of capacity
#   can_return:<P>        battery - (moves back to base * move_cost) >= P% of capacity.
#                         A read-only distance lookup (Grid.return_distance) used only to label
#                         states; it never creates, changes or suggests plan steps.
#   inspected:<C>         checkpoint <C> has been inspected at or before this state
#   inspecting:<C>        checkpoint <C> is inspected in this very state

IN_BOUNDS = "in_bounds"
IN_OBSTACLE = "in_obstacle"
IN_RESTRICTED = "in_restricted"
AT_BASE = "at_base"


def in_zone(zone_id: str) -> str:
    return f"in_zone:{zone_id}"


def battery_ok(percent: float) -> str:
    return f"battery_ok:{percent:g}"


def can_return(percent: float) -> str:
    return f"can_return:{percent:g}"


def inspected(checkpoint_id: str) -> str:
    return f"inspected:{checkpoint_id}"


def inspecting(checkpoint_id: str) -> str:
    return f"inspecting:{checkpoint_id}"


class PropositionLabeler:
    """Computes the truth value of atomic propositions for the states of a trace."""

    def __init__(self, grid: Grid, drone: DroneConfig):
        self.grid = grid
        self.drone = drone

    def reserve(self, percent: float) -> float:
        return self.drone.battery_capacity * percent / 100.0

    def evaluate(self, name: str, state: State) -> bool:
        g, p = self.grid, state.position
        swept = (p, *state.touched)  # every cell the flight into this state passed through
        kind, _, arg = name.partition(":")
        simple: dict[str, Callable[[], bool]] = {
            IN_BOUNDS: lambda: all(g.in_bounds(c) for c in swept),
            IN_OBSTACLE: lambda: any(g.is_obstacle(c) for c in swept),
            IN_RESTRICTED: lambda: any(g.is_restricted(c) for c in swept),
            AT_BASE: lambda: g.is_base(p),
        }
        if not arg and kind in simple:
            return simple[kind]()
        if kind == "in_zone" and arg:
            return any(arg in g.zones_at(c) for c in swept)
        if kind == "battery_ok" and arg:
            return state.battery >= self.reserve(float(arg)) - 1e-9
        if kind == "can_return" and arg:
            needed = g.return_distance(p) * self.drone.move_cost
            return state.battery - needed >= self.reserve(float(arg)) - 1e-9
        if kind == "inspected" and arg:
            return arg in state.inspected
        if kind == "inspecting" and arg:
            return state.inspecting == arg
        raise FormulaError(f"unknown atomic proposition {name!r}")

    def label(self, trace: ExecutionTrace, names: Iterable[str]) -> list[dict[str, bool]]:
        """One {atom: truth value} dict per state, for the given atom names."""
        names = sorted(set(names))
        return [{n: self.evaluate(n, s) for n in names} for s in trace]
