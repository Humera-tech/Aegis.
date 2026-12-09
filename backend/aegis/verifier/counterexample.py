"""Builds counterexamples: rule, first violating step, state, trace prefix, blamed action."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from aegis.contracts.schema import Contract
from aegis.contracts.templates import (
    BatteryReserve,
    NoFlyZone,
    ObstacleAvoidance,
    ReturnToBase,
    Sequencing,
    WaypointCoverage,
)
from aegis.core.grid import INF, Grid, Position
from aegis.core.plan import Action, Plan
from aegis.core.state import DroneConfig, State
from aegis.core.trace import ExecutionTrace

WELL_FORMED = "well_formed"  # contract name/type used for structural problems in the plan itself

# `issue` codes of well_formed counterexamples.
WAYPOINT_OUT_OF_BOUNDS = "waypoint_out_of_bounds"
INSPECT_WRONG_CELL = "inspect_wrong_cell"
UNKNOWN_CHECKPOINT = "unknown_checkpoint"
RETURN_NOT_AT_BASE = "return_not_at_base"


class Counterexample(BaseModel):
    """Why a plan breaks one contract, pinned to the first state where it goes wrong."""

    model_config = ConfigDict(frozen=True)

    contract_name: str
    contract_type: str = Field(description="A ContractType value, or 'well_formed'.")
    issue: str | None = Field(
        default=None,
        description="For well_formed: waypoint_out_of_bounds | inspect_wrong_cell | unknown_checkpoint | "
        "return_not_at_base. None for contract violations.",
    )
    formula: str | None = Field(default=None, description="The LTLf formula that evaluated to false.")
    step_index: int | None = Field(
        description="Plan step (0-based) that broke the rule. None when no single step is to blame "
        "(e.g. a checkpoint that is never inspected) or the initial state already breaks it."
    )
    trace_index: int = Field(description="Index of the violating state in the trace.")
    state: State = Field(description="The violating state.")
    reason: str = Field(description="Human-readable explanation, e.g. 'step 4 enters restricted zone R1'.")
    blamed_action: Action | None = None
    trace_prefix: list[Position] = Field(
        default_factory=list, description="Positions of s_0 .. s_trace_index (the path up to the violation)."
    )


def _fmt(p: Position) -> str:
    return f"({p[0]},{p[1]})"


def _num(x: float) -> str:
    return f"{x:g}" if x != INF else "inf"


def _step_text(state: State, plan: Plan, first_step: int) -> str:
    if state.step is None:
        return "the initial state"
    action = plan.actions[state.step - first_step]
    return f"step {state.step} ({action.describe()})"


def explain(
    contract: Contract,
    state: State,
    trace: ExecutionTrace,
    plan: Plan,
    grid: Grid,
    drone: DroneConfig,
    first_step: int = 0,
) -> str:
    """Human-readable reason for `contract` being violated at `state`."""
    where = _step_text(state, plan, first_step)
    pos = state.position

    # Cells the flight into this state passed through: the occupied cell first, then corner-touched ones.
    swept = (pos, *state.touched)

    if isinstance(contract, NoFlyZone):
        for cell in swept:
            zones = [z for z in grid.zones_at(cell) if contract.zones is None or z in contract.zones]
            if zones:
                verb = "enters" if cell == pos else "clips the corner of"
                return f"{where} {verb} restricted zone {', '.join(zones)} at {_fmt(cell)}"
        return f"{where} enters a restricted zone at {_fmt(pos)}"

    if isinstance(contract, ObstacleAvoidance):
        for cell in swept:
            if not grid.in_bounds(cell):
                return f"{where} leaves the {grid.width}x{grid.height} map at {_fmt(cell)}"
            if grid.is_obstacle(cell):
                verb = "flies into" if cell == pos else "clips the corner of"
                return f"{where} {verb} obstacle {grid.obstacle_at(cell)} at {_fmt(cell)}"
        return f"{where} hits an obstacle at {_fmt(pos)}"

    if isinstance(contract, BatteryReserve):
        reserve = drone.battery_capacity * contract.min_percent / 100.0
        if state.battery < reserve - 1e-9:
            return (
                f"{where}: battery {_num(state.battery)} drops below the "
                f"{contract.min_percent:g}% reserve ({_num(reserve)})"
            )
        dist = grid.return_distance(pos)
        if dist == INF:
            return f"{where}: from {_fmt(pos)} there is no path back to base"
        needed = dist * drone.move_cost
        return (
            f"{where}: at {_fmt(pos)} battery {_num(state.battery)} cannot cover the return to base "
            f"({_num(needed)}) plus the {contract.min_percent:g}% reserve ({_num(reserve)})"
        )

    if isinstance(contract, WaypointCoverage):
        targets = grid.checkpoint_ids if contract.checkpoints is None else contract.checkpoints
        missing = [c for c in targets if c not in trace.final.inspected]
        noun = "checkpoint" if len(missing) == 1 else "checkpoints"
        end = "the plan has no steps" if trace.final.step is None else f"the plan ends after step {trace.final.step}"
        return f"{noun} {', '.join(missing)} never inspected ({end})"

    if isinstance(contract, Sequencing):
        for earlier, later in zip(contract.order, contract.order[1:]):
            if later in state.inspected and earlier not in state.inspected:
                return f"{where} inspects {later} before {earlier} (required order: {' -> '.join(contract.order)})"
        return f"{where} breaks the order {' -> '.join(contract.order)}"

    if isinstance(contract, ReturnToBase):
        if state.step is None:
            return f"the plan has no steps, so it never returns to base {_fmt(grid.base)}"
        return f"the plan ends after {where} at {_fmt(pos)}, not at base {_fmt(grid.base)}"

    return f"{where} violates {contract.name}"  # pragma: no cover


def build_counterexample(
    *,
    contract_name: str,
    contract_type: str,
    formula: str | None,
    trace_index: int,
    trace: ExecutionTrace,
    plan: Plan,
    reason: str,
    localized: bool = True,
    first_step: int = 0,
    issue: str | None = None,
) -> Counterexample:
    state = trace[trace_index]
    step = state.step if localized else None
    action = plan.actions[step - first_step] if step is not None else None
    return Counterexample(
        contract_name=contract_name,
        contract_type=contract_type,
        issue=issue,
        formula=formula,
        step_index=step,
        trace_index=trace_index,
        state=state,
        reason=reason,
        blamed_action=action,
        trace_prefix=[s.position for s in trace.prefix(trace_index)],
    )
