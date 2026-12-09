"""What to do when the remaining plan is no longer safe: pause, repair the remaining plan only,
then resume, or fall back.

Order of decisions (handle_unsafe_plan):
  1. Checkpoints that can no longer be reached (their cell is now blocked, or no safe route leads
     there) are SKIPPED: their inspections are dropped from the remaining plan, the coverage and
     ordering contracts stop asking for them, and each skip is reported with its reason. The
     mission then ends as PARTIAL instead of failing silently.
  2. If the remaining plan is still unsafe, the repair loop (repair/loop.py) runs on the remaining
     plan only, from the drone's current state. Executed steps are history: they are not part of
     the plan given to repair, so they cannot change. The current position is the start point.
  3. Repair ACCEPTED -> resume with the repaired plan (it passed the full verifier).
  4. Repair REJECTED -> return to base by A* if a route exists that keeps the battery reserve
     (checked again by the verifier against the safety contracts); otherwise HOLD position and
     report "operator needed". The drone never continues with a plan the verifier rejects.
"""

from __future__ import annotations

from enum import Enum
from typing import Iterable, Sequence

from pydantic import BaseModel, Field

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
from aegis.core.plan import Action, ActionType, Plan, PlanSource
from aegis.core.state import DroneConfig, State
from aegis.repair.astar import _reachable, astar, path_to_waypoints
from aegis.repair.llm_repairer import LLMRepairer
from aegis.repair.loop import RepairConfig, RepairLoop, RepairOutcome
from aegis.verifier.propositions import SafetyRules
from aegis.verifier.verifier import Verifier

SAFETY_TYPES = (NoFlyZone, ObstacleAvoidance, BatteryReserve, ReturnToBase)
RUNTIME_NO_FLY = "runtime_no_fly"


class DecisionKind(str, Enum):
    RESUME = "resume"                  # continue with a verified remaining plan
    RETURN_TO_BASE = "return_to_base"  # repair rejected: fly home on a verified safe route
    HOLD = "hold"                      # no safe option: hold position, operator needed


class SkippedCheckpoint(BaseModel):
    id: str
    reason: str
    tick: int | None = Field(default=None, description="Tick at which the skip was decided.")


class ResumeDecision(BaseModel):
    kind: DecisionKind
    plan: list[Action] = Field(description="The new remaining plan (empty when holding).")
    contracts: list[Contract] = Field(description="The contracts the new remaining plan was verified against.")
    skipped: list[SkippedCheckpoint] = Field(default_factory=list, description="Newly skipped checkpoints.")
    repair: RepairOutcome | None = None
    message: str
    operator_needed: bool = False


# --------------------------------------------------------------------------- runtime contracts


def runtime_contracts(
    contracts: Iterable[Contract],
    original_grid: Grid,
    grid: Grid,
    skipped: Iterable[str] = (),
) -> list[Contract]:
    """The mission's confirmed contracts, adapted to the world as it is now.

    - A zone closed mid-mission is always forbidden: added to explicit no-fly lists, or covered by
      an added `runtime_no_fly` contract if the mission had no no-fly contract.
    - A zone that opened is removed from explicit no-fly lists (it no longer exists).
    - Skipped checkpoints are no longer required by coverage, and are removed from ordering
      contracts (an order with fewer than two checkpoints left is dropped).
    Nothing else changes: battery, obstacle and return-to-base contracts stay exactly as confirmed.
    """
    skipped = set(skipped)
    new_zones = [z for z in grid.zone_ids if z not in original_grid.zone_ids]
    out: list[Contract] = []
    has_no_fly = False
    for c in contracts:
        if isinstance(c, NoFlyZone):
            has_no_fly = True
            if c.zones is not None:
                zones = [z for z in c.zones if z in grid.zone_ids] + [z for z in new_zones if z not in c.zones]
                if not zones:
                    continue
                c = NoFlyZone(**{**c.model_dump(), "zones": zones})
        elif isinstance(c, WaypointCoverage) and skipped:
            ids = c.checkpoints if c.checkpoints is not None else grid.checkpoint_ids
            ids = [i for i in ids if i not in skipped]
            if not ids:
                continue
            c = WaypointCoverage(**{**c.model_dump(), "checkpoints": ids})
        elif isinstance(c, Sequencing) and skipped:
            order = [i for i in c.order if i not in skipped]
            if len(order) < 2:
                continue
            c = Sequencing(**{**c.model_dump(), "order": order})
        out.append(c)
    if new_zones and not has_no_fly:
        out.append(NoFlyZone(name=RUNTIME_NO_FLY, zones=new_zones))
    return out


def safety_contracts(contracts: Iterable[Contract]) -> list[Contract]:
    """The contracts a return-to-base fallback must keep (no coverage or ordering)."""
    out = [c for c in contracts if isinstance(c, SAFETY_TYPES)]
    if not any(isinstance(c, ReturnToBase) for c in out):
        out.append(ReturnToBase())
    return out


# --------------------------------------------------------------------------- unreachable checkpoints


def unreachable_checkpoints(
    remaining: Sequence[Action], state: State, grid: Grid, rules: SafetyRules
) -> list[SkippedCheckpoint]:
    """Checkpoints the remaining plan still has to inspect that can no longer be reached at all
    (blocked cell, or walled off). Battery limits are NOT a reason to skip here: those are for the
    repair loop, and if it fails, the fallback."""
    out: list[SkippedCheckpoint] = []
    seen: set[str] = set()
    for a in remaining:
        if a.type != ActionType.INSPECT or a.target in seen or a.target in state.inspected:
            continue
        seen.add(a.target)
        cp = grid.checkpoint(a.target)
        if cp is None:
            continue  # unknown id: a plan error, reported by the verifier, not a skip
        blocked = rules.blocking_reason(cp.pos)
        if blocked:
            out.append(SkippedCheckpoint(id=a.target, reason=f"checkpoint {a.target}: {blocked}"))
        elif not _reachable(state.position, cp.pos, rules):
            out.append(SkippedCheckpoint(
                id=a.target,
                reason=f"checkpoint {a.target} at ({cp.pos[0]},{cp.pos[1]}) can no longer be reached "
                f"from ({state.position[0]},{state.position[1]}) without entering a blocked cell",
            ))
    return out


def drop_inspections(actions: Sequence[Action], ids: Iterable[str]) -> list[Action]:
    ids = set(ids)
    return [a for a in actions if not (a.type == ActionType.INSPECT and a.target in ids)]


# --------------------------------------------------------------------------- fallback


def return_to_base_plan(
    state: State, grid: Grid, drone: DroneConfig, contracts: Iterable[Contract]
) -> tuple[list[Action] | None, str]:
    """A* route home from the current state that keeps the battery reserve, verified against the
    safety contracts. Returns (plan, reason); plan is None if there is no such route."""
    safety = safety_contracts(contracts)
    rules = SafetyRules(grid, drone, safety)
    found = astar(state.position, grid.base, rules, state.battery)
    if not found.found:
        return None, f"no safe route back to base: {found.reason}"
    waypoints = path_to_waypoints(found.path, rules, state.battery) or [grid.base]
    actions = [Action(type=ActionType.MOVE, waypoint=w) for w in waypoints[:-1]]
    actions.append(Action(type=ActionType.RETURN_TO_BASE, waypoint=grid.base))
    check = Verifier(grid, safety, drone).verify(Plan(actions=actions), initial=state)
    if not check.passed:
        return None, f"the route back to base fails verification: {check.violations[0].reason}"
    return actions, f"returning to base in {len(actions)} step(s), {found.battery_used:g} battery"


# --------------------------------------------------------------------------- the decision


def handle_unsafe_plan(
    *,
    state: State,
    remaining: Sequence[Action],
    grid: Grid,
    original_grid: Grid,
    mission_contracts: Sequence[Contract],
    already_skipped: Iterable[str],
    drone: DroneConfig,
    llm_repairer: LLMRepairer | None = None,
    repair_config: RepairConfig | None = None,
    run_id: str | None = None,
    tick: int | None = None,
    safety_only: bool = False,
) -> ResumeDecision:
    """Pause point: the remaining plan failed verification from `state`. Decide how to go on.
    `drone` is the monitor's current drone model (costs already scaled by the drain multiplier).
    `safety_only`: the drone is already returning to base; only the safety contracts apply."""
    skipped_ids = list(already_skipped)

    def adapted(ids):
        c = runtime_contracts(mission_contracts, original_grid, grid, ids)
        return safety_contracts(c) if safety_only else c

    contracts = adapted(skipped_ids)
    rules = SafetyRules(grid, drone, contracts)

    # 1. Skip checkpoints that can no longer be reached.
    new_skips = unreachable_checkpoints(remaining, state, grid, rules)
    for s in new_skips:
        s.tick = tick
    if new_skips:
        skipped_ids += [s.id for s in new_skips]
        contracts = adapted(skipped_ids)
    plan = Plan(actions=drop_inspections(remaining, [s.id for s in new_skips]), source=PlanSource.REPAIR)
    skip_note = "".join(f"; skipped {s.id} ({s.reason})" for s in new_skips)

    verifier = Verifier(grid, contracts, drone)
    if plan.actions and verifier.verify(plan, initial=state).passed:
        return ResumeDecision(kind=DecisionKind.RESUME, plan=list(plan.actions), contracts=contracts,
                              skipped=new_skips, message="resumed after skipping" + skip_note)

    # 2-3. Repair the remaining plan only, from the current state.
    repair = None
    if plan.actions:
        repair = RepairLoop(grid, contracts, drone, llm_repairer=llm_repairer,
                            config=repair_config or RepairConfig()).run(plan, run_id=run_id, initial=state)
        if repair.accepted:
            return ResumeDecision(kind=DecisionKind.RESUME, plan=list(repair.final_plan.actions),
                                  contracts=contracts, skipped=new_skips, repair=repair,
                                  message="remaining plan repaired (step numbers count from the current "
                                  "position): " + repair.message + skip_note)

    # 4. Fallback: return to base, else hold.
    why = f"remaining-plan steps counted from the current position: {repair.message}" if repair else "nothing left to fly"
    home, detail = return_to_base_plan(state, grid, drone, contracts)
    if home is not None:
        return ResumeDecision(kind=DecisionKind.RETURN_TO_BASE, plan=home, contracts=safety_contracts(contracts),
                              skipped=new_skips, repair=repair,
                              message=f"repair failed ({why}); {detail}{skip_note}")
    return ResumeDecision(kind=DecisionKind.HOLD, plan=[], contracts=contracts, skipped=new_skips, repair=repair,
                          operator_needed=True,
                          message=f"HOLDING at ({state.position[0]},{state.position[1]}), operator needed: "
                          f"repair failed ({why}) and {detail}{skip_note}")
