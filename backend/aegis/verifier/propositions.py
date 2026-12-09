"""Labels each state: in_restricted, in_obstacle, battery_ok, can_return, at_base, inspected_X."""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable, Iterable

from aegis.core.errors import FormulaError
from aegis.core.grid import Grid, Position
from aegis.core.state import DroneConfig, State
from aegis.core.trace import ExecutionTrace

if TYPE_CHECKING:
    from aegis.contracts.schema import Contract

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


def reserve_level(drone: DroneConfig, percent: float) -> float:
    return drone.battery_capacity * percent / 100.0


def battery_ok_at(drone: DroneConfig, battery: float, percent: float) -> bool:
    """Atom battery_ok:P."""
    return battery >= reserve_level(drone, percent) - 1e-9


def can_return_from(grid: Grid, drone: DroneConfig, cell: Position, battery: float, percent: float) -> bool:
    """Atom can_return:P (read-only distance lookup; see docs/contract_dsl.md)."""
    needed = grid.return_distance(cell) * drone.move_cost
    return battery - needed >= reserve_level(drone, percent) - 1e-9


class PropositionLabeler:
    """Computes the truth value of atomic propositions for the states of a trace."""

    def __init__(self, grid: Grid, drone: DroneConfig):
        self.grid = grid
        self.drone = drone

    def reserve(self, percent: float) -> float:
        return reserve_level(self.drone, percent)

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
            return battery_ok_at(self.drone, state.battery, float(arg))
        if kind == "can_return" and arg:
            return can_return_from(g, self.drone, p, state.battery, float(arg))
        if kind == "inspected" and arg:
            return arg in state.inspected
        if kind == "inspecting" and arg:
            return state.inspecting == arg
        raise FormulaError(f"unknown atomic proposition {name!r}")

    def label(self, trace: ExecutionTrace, names: Iterable[str]) -> list[dict[str, bool]]:
        """One {atom: truth value} dict per state, for the given atom names."""
        names = sorted(set(names))
        return [{n: self.evaluate(n, s) for n in names} for s in trace]


class SafetyRules:
    """The cell and battery rules a contract set imposes, as plain predicates.

    Built from the same atom definitions the verifier evaluates (and the same supercover flight
    model, verifier/trace_builder.line_sweep), so a route that repair search accepts cannot fail
    verification because of a rule mismatch. Deliberately conservative: obstacles and the map
    edge are always blocked, even without an obstacle_avoidance contract.
    """

    def __init__(self, grid: Grid, drone: DroneConfig, contracts: Iterable["Contract"]):
        from aegis.contracts.templates import BatteryReserve, NoFlyZone

        self.grid = grid
        self.drone = drone
        contracts = list(contracts)
        zones: set[str] = set()
        for c in contracts:
            if isinstance(c, NoFlyZone):
                zones |= set(grid.zone_ids if c.zones is None else c.zones)
        self.forbidden_zones = frozenset(zones)
        self.battery_rules = [(c.min_percent, c.require_return) for c in contracts if isinstance(c, BatteryReserve)]

    def cell_blocked(self, cell: Position) -> bool:
        g = self.grid
        if not g.in_bounds(cell) or g.is_obstacle(cell):
            return True
        return any(z in self.forbidden_zones for z in g.zones_at(cell))

    def blocking_reason(self, cell: Position) -> str | None:
        g = self.grid
        if not g.in_bounds(cell):
            return f"({cell[0]},{cell[1]}) is outside the map"
        if g.is_obstacle(cell):
            return f"({cell[0]},{cell[1]}) is inside obstacle {g.obstacle_at(cell)}"
        zones = [z for z in g.zones_at(cell) if z in self.forbidden_zones]
        if zones:
            return f"({cell[0]},{cell[1]}) is inside restricted zone {', '.join(zones)}"
        return None

    def battery_ok(self, cell: Position, battery: float) -> bool:
        """Every battery contract holds for a drone at `cell` with `battery` left."""
        for percent, require_return in self.battery_rules:
            if not battery_ok_at(self.drone, battery, percent):
                return False
            if require_return and not can_return_from(self.grid, self.drone, cell, battery, percent):
                return False
        return True

    def segment_clear(self, start: Position, end: Position) -> bool:
        """The straight flight start -> end (as the verifier replays it) never touches a blocked cell."""
        from aegis.verifier.trace_builder import line_sweep

        return all(
            not self.cell_blocked(cell) and not any(self.cell_blocked(t) for t in touched)
            for cell, touched in line_sweep(start, end)
        )
