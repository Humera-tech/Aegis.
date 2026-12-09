"""Runtime monitor: checks executed states and re-verifies the remaining plan.

AEGIS at runtime (approach "aegis"):
  - The monitor keeps its own world model (map + drain multiplier), updated from the events it
    observes. Before take-off, after every completed step, and immediately when an event fires,
    it re-verifies the REMAINING plan from the drone's current state with the verifier's
    mid-mission re-check (Verifier.verify(plan, initial=state, first_step=k, head=progress)). Mid-leg,
    the check covers the rest of the ORIGINAL leg, exactly the cells the simulator will fly
    (trace_builder.remaining_path is shared by both); only a repair puts the drone on a new line.
  - A failed check is a detection: the violation lies ahead in the remaining trace, so it is
    caught before the drone gets there. detection_lead_ticks / detection_lead_steps say how far.
  - The drone then pauses and runtime/resume.py decides: skip unreachable checkpoints, repair the
    remaining plan, resume, or fall back (return to base / hold). A check that passes changes
    nothing: an event that does not affect the remaining plan never triggers a repair.

Baselines for evaluation (same simulator, same events, same ground-truth violation recorder):
  - "no_monitor":     flies the original plan blindly.
  - "preflight_only": verifies once before take-off (As You Wish style), then flies blindly.

Ground truth: after every tick, the simulator's state is checked against the TRUE world (not the
monitor's model) and every actual violation is recorded: collision with an obstacle or leaving the
map (the flight ends: crashed), entering a no-fly zone, battery below the reserve, battery empty.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Callable, Iterable, Sequence

from pydantic import BaseModel, Field

from aegis.contracts.schema import Contract
from aegis.contracts.templates import BatteryReserve, NoFlyZone, WaypointCoverage
from aegis.core.grid import Grid, Position
from aegis.core.plan import Action, ActionType, Plan
from aegis.core.state import DroneConfig, State
from aegis.repair.llm_repairer import LLMRepairer
from aegis.repair.loop import RepairConfig
from aegis.repair.splice import preservation_lcs
from aegis.runtime.events import RuntimeEvent, Scenario, apply_event
from aegis.runtime.resume import (
    DecisionKind,
    SkippedCheckpoint,
    handle_unsafe_plan,
    runtime_contracts,
    safety_contracts,
)
from aegis.simulation.base import Simulator, TickRecord, World
from aegis.simulation.grid_sim import GridSimulator
from aegis.verifier.propositions import SafetyRules, reserve_level
from aegis.verifier.trace_builder import build_trace
from aegis.verifier.verifier import Verifier

AEGIS, NO_MONITOR, PREFLIGHT_ONLY = "aegis", "no_monitor", "preflight_only"
APPROACHES = (AEGIS, NO_MONITOR, PREFLIGHT_ONLY)


class MissionOutcome(str, Enum):
    COMPLETED = "completed"                # plan finished, every planned checkpoint inspected
    PARTIAL = "partial"                    # plan finished, some checkpoints skipped (reasons reported)
    RETURNED_TO_BASE = "returned_to_base"  # repair rejected; flew home on a verified route
    HOLDING = "holding"                    # no safe option; holding position, operator needed
    CRASHED = "crashed"                    # hit an obstacle, left the map or emptied the battery (baselines)
    NOT_STARTED = "not_started"            # failed the pre-flight check (preflight_only baseline)


# --------------------------------------------------------------------------- records


class Detection(BaseModel):
    tick: int
    trigger: str = Field(description="preflight | step | event")
    trigger_detail: str
    contract_name: str
    contract_type: str
    reason: str
    position: Position
    current_step: int = Field(description="As-flown index of the step in progress or about to start.")
    violating_step: int | None
    detection_lead_ticks: int = Field(description="Ticks the drone would fly before reaching the violating state (>= 1: caught before it).")
    detection_lead_steps: int | None = Field(
        description="Plan steps from the last completed step to the violating step: 1 = the violation is in "
        "the step in progress / about to start. None for violations not tied to a step (e.g. coverage)."
    )


class EventRecord(BaseModel):
    tick: int
    type: str
    description: str
    fired: bool
    remaining_plan_affected: bool | None = Field(default=None, description="None for approaches that do not check.")
    repair_triggered: bool = False


class RepairRecord(BaseModel):
    tick: int
    decision: DecisionKind
    status: str = Field(description="accepted | rejected | not_run (skipping alone made the plan safe)")
    methods: list[str] = Field(default_factory=list)
    attempts: int = 0
    llm_calls: int = 0
    latency_s: float = 0.0
    message: str
    skipped: list[str] = Field(default_factory=list)
    remaining_before: list[Action]
    remaining_after: list[Action]
    preservation_lcs: float = Field(description="Of the remaining plan, before vs after.")


TIGHTENING, RELAXATION = "tightening", "relaxation"


class ContractAdaptation(BaseModel):
    """One mid-flight change to the contracts the monitor checks against. The mission's confirmed
    contracts (and their hash) are never modified: these are runtime adaptations, all recorded.
    Only RELAXATIONS (something the operator asked for is no longer checked) need operator review;
    tightenings (e.g. a newly closed zone is avoided too) only make the mission safer."""

    tick: int
    contract_name: str
    change: str = Field(description="added | modified | dropped")
    kind: str = Field(description="tightening (stricter: e.g. a closed zone added; recorded, no review needed) | "
                                  "relaxation (something is no longer checked: a checkpoint dropped, coverage or "
                                  "ordering removed, a zone removed; the operator should review it)")
    what: str = Field(description="What changed, e.g. \"zones: ['R1'] -> ['R1', 'Z1']\".")
    why: str = Field(description="The event or decision that caused it.")
    original: Contract | None = Field(description="The contract as confirmed by the operator (None if added at runtime).")
    adapted: Contract | None = Field(description="The contract as checked from this tick on, with 'all zones' / "
                                     "'all checkpoints' written out explicitly (None if dropped).")


def effective_contract(c: Contract, grid: Grid) -> Contract:
    """`c` with implicit 'every zone' / 'every checkpoint' written out for `grid`, so that a zone
    closing or opening shows up as a visible change."""
    if isinstance(c, NoFlyZone) and c.zones is None:
        return c.model_copy(update={"zones": list(grid.zone_ids)})
    if isinstance(c, WaypointCoverage) and c.checkpoints is None:
        return c.model_copy(update={"checkpoints": list(grid.checkpoint_ids)})
    return c


def adaptation_kind(change: str, before: Contract | None, after: Contract | None) -> str:
    """tightening or relaxation, from the contract as checked before and after (effective form).

    - added contract: tightening (one more thing is checked);
    - dropped contract: relaxation (coverage / ordering / a no-fly list no longer checked);
    - modified: a list that only GREW (zones added to a no-fly list) is a tightening; one that lost
      anything (zone removed, checkpoint no longer required, order shortened) is a relaxation.
    Any other modification counts as a relaxation, so an unforeseen change is always reviewed.
    """
    if change == "added":
        return TIGHTENING
    if change == "dropped" or before is None or after is None:
        return RELAXATION
    if isinstance(before, NoFlyZone) and isinstance(after, NoFlyZone):
        b, a = set(before.zones or []), set(after.zones or [])
        rest = {"zones", "name", "description"}
        others_same = before.model_dump(exclude=rest) == after.model_dump(exclude=rest)
        return TIGHTENING if b <= a and others_same else RELAXATION
    return RELAXATION


def _describe_change(old: dict, new: dict) -> str:
    keys = [k for k in dict.fromkeys([*old, *new]) if k not in ("name", "description") and old.get(k) != new.get(k)]
    return "; ".join(f"{k}: {old.get(k)} -> {new.get(k)}" for k in keys) or "parameters changed"


class ActualViolation(BaseModel):
    tick: int
    step: int | None
    kind: str = Field(description="collision | out_of_bounds | restricted_zone | battery_reserve | battery_depleted")
    cell: Position
    detail: str


class RuntimeMetrics(BaseModel):
    """The per-run numbers the evaluation needs."""

    approach: str
    scenario: str
    seed: int
    ticks: int
    violation_detected: bool
    detections: int
    detection_lead_ticks: int | None = Field(description="Of the first detection.")
    detection_lead_steps: int | None = Field(description="Of the first detection.")
    repairs_triggered: int
    repair_triggered: bool = Field(description="At least one repair was triggered (counted separately from operator_review_needed).")
    repair_success: bool | None = Field(description="None if no repair was needed; else every repair accepted.")
    repair_methods: list[str]
    repair_attempts: int
    repair_llm_calls: int
    repair_latency_s: float
    outcome: MissionOutcome
    operator_needed: bool
    checkpoints_planned: list[str]
    checkpoints_done: list[str]
    checkpoints_skipped: list[SkippedCheckpoint]
    actual_violations: int
    actual_violation_kinds: list[str]
    battery_start: float
    battery_final: float
    battery_min: float
    battery_reserve: float | None = Field(description="Highest reserve level among battery contracts.")
    planned_battery_used: float = Field(description="What the original plan uses in the original world.")
    battery_used: float
    extra_battery_used: float = Field(description="battery_used - planned_battery_used (negative = used less).")
    contract_adaptations: int = Field(description="Number of mid-flight contract adaptations (both kinds).")
    contract_tightenings: int = Field(default=0, description="Adaptations that made a contract stricter (no review needed).")
    contract_relaxations: int = Field(default=0, description="Adaptations that stopped checking something.")
    operator_review_needed: bool = Field(description="True if any contract was RELAXED mid-flight (tightenings alone do not set it).")
    message: str


class RuntimeRun(BaseModel):
    metrics: RuntimeMetrics
    detections: list[Detection]
    repairs: list[RepairRecord]
    events: list[EventRecord]
    actual_violations: list[ActualViolation]
    contract_adaptations: list[ContractAdaptation] = Field(default_factory=list)
    repair_triggered: bool = Field(default=False, description="At least one repair was triggered during the run.")
    operator_review_needed: bool = Field(default=False, description="True if any contract was RELAXED mid-flight.")
    executed: list[Action] = Field(description="The as-flown plan: steps actually completed, in order.")
    original_plan: list[Action]
    ticks: list[TickRecord]

    def deterministic_view(self) -> dict[str, Any]:
        """Everything except wall-clock latencies (for same-seed comparisons)."""
        return _strip_latency(self.model_dump(mode="json"))


def _strip_latency(x: Any) -> Any:
    if isinstance(x, dict):
        return {k: _strip_latency(v) for k, v in x.items() if "latency" not in k}
    if isinstance(x, list):
        return [_strip_latency(v) for v in x]
    return x


# --------------------------------------------------------------------------- ground truth


class ViolationRecorder:
    """Judges each simulated state against the TRUE world and the mission's contracts."""

    def __init__(self, contracts: Sequence[Contract], original_grid: Grid, drone: DroneConfig):
        self.contracts = list(contracts)
        self.original_grid = original_grid
        self.drone = drone
        self.reserves = [c.min_percent for c in self.contracts if isinstance(c, BatteryReserve)]
        self.found: list[ActualViolation] = []
        self._below_reserve = False

    def observe(self, record: TickRecord, world: World) -> bool:
        """Record violations in this tick's state. Returns True if the flight ends here (crash)."""
        s, grid = record.state, world.grid
        rules = SafetyRules(grid, self.drone, runtime_contracts(self.contracts, self.original_grid, grid))
        crashed = False
        for cell in (s.position, *s.touched):
            how = "flies into" if cell == s.position else "clips the corner of"
            if not grid.in_bounds(cell):
                self._add(record, "out_of_bounds", cell, f"{how} ({cell[0]},{cell[1]}), outside the map")
                crashed = True
            elif grid.is_obstacle(cell):
                self._add(record, "collision", cell, f"{how} obstacle {grid.obstacle_at(cell)} at ({cell[0]},{cell[1]})")
                crashed = True
            else:
                zones = [z for z in grid.zones_at(cell) if z in rules.forbidden_zones]
                if zones:
                    self._add(record, "restricted_zone", cell, f"{how} restricted zone {', '.join(zones)} at ({cell[0]},{cell[1]})")
        if self.reserves:
            level = max(reserve_level(self.drone, p) for p in self.reserves)
            below = s.battery < level - 1e-9
            if below and not self._below_reserve:
                self._add(record, "battery_reserve", s.position, f"battery {s.battery:g} drops below the reserve {level:g}")
            self._below_reserve = below
        if s.battery <= 1e-9:
            self._add(record, "battery_depleted", s.position, f"battery empty ({s.battery:g})")
            crashed = True
        return crashed

    def _add(self, record: TickRecord, kind: str, cell: Position, detail: str) -> None:
        last = self.found[-1] if self.found else None
        if last and last.kind == kind == "restricted_zone" and last.cell == cell and last.tick == record.tick - 1:
            return  # still on the same zone cell (arrival, then inspection): one violation, not two
        self.found.append(ActualViolation(tick=record.tick, step=record.step, kind=kind, cell=cell,
                                          detail=f"tick {record.tick}, step {record.step}: {detail}"))


# --------------------------------------------------------------------------- the runner


class RuntimeMonitor:
    """Runs one mission in the simulator under one approach: aegis, no_monitor or preflight_only."""

    def __init__(
        self,
        grid: Grid,
        contracts: Iterable[Contract],
        plan: Plan | Sequence[Action],
        events: Sequence[RuntimeEvent] = (),
        drone: DroneConfig | None = None,
        approach: str = AEGIS,
        seed: int = 0,
        battery_noise: float = 0.0,
        llm_repairer: LLMRepairer | None = None,
        repair_config: RepairConfig | None = None,
        name: str = "mission",
        simulator: Simulator | None = None,
        on_message: Callable[[dict], None] | None = None,
    ):
        """on_message: called with a JSON-ready dict for every state, event, detection, repair and
        adaptation as it happens, and finally the outcome (the API streams these over WebSocket)."""
        if approach not in APPROACHES:
            raise ValueError(f"unknown approach {approach!r}; use one of {APPROACHES}")
        self.grid = grid
        self.contracts = list(contracts)
        self.plan = list(plan.actions if isinstance(plan, Plan) else plan)
        self.events = sorted(events, key=lambda e: e.tick)
        self.drone = drone or DroneConfig()
        self.approach = approach
        self.seed = seed
        self.llm_repairer = llm_repairer
        self.repair_config = repair_config or RepairConfig()
        self.name = name
        self.on_message = on_message
        self.sim = simulator or GridSimulator(World(grid=grid), self.drone, self.plan, seed=seed, battery_noise=battery_noise)

    @classmethod
    def from_scenario(cls, scenario: Scenario, approach: str = AEGIS, **kwargs) -> "RuntimeMonitor":
        kwargs.setdefault("seed", scenario.seed)
        kwargs.setdefault("battery_noise", scenario.battery_noise)
        return cls(scenario.grid, scenario.contracts, scenario.plan, scenario.events, scenario.drone,
                   approach=approach, name=scenario.name, **kwargs)

    @classmethod
    def for_mission(cls, mission, plan: Plan, events: Sequence[RuntimeEvent] = (), **kwargs) -> "RuntimeMonitor":
        """Refuses if the mission's contracts are unconfirmed or changed since confirmation."""
        return cls(mission.grid, mission.require_confirmed_contracts(), plan, events, mission.drone, **kwargs)

    # ------------------------------------------------------------------ run

    def run(self) -> RuntimeRun:
        sim = self.sim
        self.model = World(grid=self.grid)           # the monitor's world model
        self.true_world = World(grid=self.grid)      # the simulator's world (ground truth)
        self.active_contracts = runtime_contracts(self.contracts, self.grid, self.grid)
        self.skipped: list[SkippedCheckpoint] = []
        self.detections: list[Detection] = []
        self.repairs: list[RepairRecord] = []
        self.event_records: list[EventRecord] = []
        self.recorder = ViolationRecorder(self.contracts, self.grid, self.drone)
        self.final_decision: DecisionKind | None = None
        self.stop_message = ""
        self.adaptations: list[ContractAdaptation] = []
        self._confirmed = {c.name: c for c in self.contracts}
        self._effective = {c.name: effective_contract(c, self.grid) for c in self.contracts}
        crashed = not_started = False
        self._emit_state(None)
        battery_min = sim.state.battery
        pending = list(self.events)

        if self.approach == PREFLIGHT_ONLY:
            pre = Verifier(self.grid, self.active_contracts, self.drone).verify(Plan(actions=self.plan))
            if not pre.passed:
                not_started = True
                self.stop_message = f"pre-flight check failed: {pre.violations[0].reason}"
        elif self.approach == AEGIS:
            self._check("preflight", "before take-off")

        while not (not_started or crashed or sim.done or self.final_decision == DecisionKind.HOLD):
            fired = [e for e in pending if e.tick == sim.tick_count]
            pending = [e for e in pending if e.tick != sim.tick_count]
            for event in fired:
                self.true_world = apply_event(event, self.true_world)
                sim.set_world(self.true_world)
                self.event_records.append(EventRecord(tick=event.tick, type=event.type,
                                                      description=event.describe(), fired=True))
                self._emit("event", tick=event.tick, event=event.model_dump(mode="json"), description=event.describe())
            if fired and self.approach == AEGIS:
                for event in fired:  # the monitor observes the events and updates its model
                    self.model = apply_event(event, self.model)
                self._check("event", "; ".join(e.describe() for e in fired), self.event_records[-len(fired):])
                if self.final_decision == DecisionKind.HOLD:
                    break

            record = sim.tick()
            self._emit_state(record)
            battery_min = min(battery_min, record.state.battery)
            crashed = self.recorder.observe(record, self.true_world)
            if record.completed_step and not sim.done and not crashed and self.approach == AEGIS:
                self._check("step", f"step {record.step} completed")

        for e in pending:
            self.event_records.append(EventRecord(tick=e.tick, type=e.type, description=e.describe(), fired=False))
        result = self._result(crashed, not_started, battery_min)
        m = result.metrics
        self._emit("outcome", tick=sim.tick_count, outcome=m.outcome.value, message=m.message,
                   operator_review_needed=result.operator_review_needed, metrics=m.model_dump(mode="json"))
        return result

    # ------------------------------------------------------------------ messages and adaptations

    def _emit(self, type_: str, **payload) -> None:
        if self.on_message is not None:
            self.on_message({"type": type_, **payload})

    def _emit_state(self, record: TickRecord | None) -> None:
        if self.on_message is None:
            return
        s = self.sim.state
        self._emit("state", tick=s.index, step=s.step, action=record.action.model_dump(mode="json") if record else None,
                   position=list(s.position), touched=[list(c) for c in s.touched], battery=s.battery,
                   status=s.status.value, inspected=list(s.inspected))

    def _track_contracts(self, contracts: Sequence[Contract], grid: Grid, why: str) -> None:
        """Record every difference between the contracts now in force and the previous ones."""
        now = {c.name: effective_contract(c, grid) for c in contracts}
        tick = self.sim.tick_count
        new: list[ContractAdaptation] = []
        for name, before in self._effective.items():
            after = now.get(name)
            if after is None:
                new.append(ContractAdaptation(tick=tick, contract_name=name, change="dropped",
                                              kind=adaptation_kind("dropped", before, None),
                                              what=f"no longer checked ({before.summary()})", why=why,
                                              original=self._confirmed.get(name), adapted=None))
            elif after != before:
                what = _describe_change(before.model_dump(mode="json"), after.model_dump(mode="json"))
                new.append(ContractAdaptation(tick=tick, contract_name=name, change="modified",
                                              kind=adaptation_kind("modified", before, after), what=what, why=why,
                                              original=self._confirmed.get(name), adapted=after))
        for name, after in now.items():
            if name not in self._effective:
                new.append(ContractAdaptation(tick=tick, contract_name=name, change="added",
                                              kind=adaptation_kind("added", None, after),
                                              what=f"added: {after.summary()}", why=why,
                                              original=self._confirmed.get(name), adapted=after))
        self._effective = now
        for a in new:
            self.adaptations.append(a)
            self._emit("contract_adapted", tick=tick, adaptation=a.model_dump(mode="json"))

    # ------------------------------------------------------------------ the check

    def _check(self, trigger: str, detail: str, events: list[EventRecord] | None = None) -> None:
        sim = self.sim
        drone = self.model.drone_model(self.drone)
        grid = self.model.grid
        contracts = runtime_contracts(self.contracts, self.grid, grid, [s.id for s in self.skipped])
        returning = self.final_decision == DecisionKind.RETURN_TO_BASE
        if returning:
            contracts = safety_contracts(contracts)
        self._track_contracts(contracts, grid, why=detail)
        self.active_contracts = contracts
        remaining = sim.remaining
        k = len(sim.executed)
        state = sim.state
        # Check EXACTLY what the drone will fly if nothing changes: the rest of its current leg (the
        # original line, not a new one from here), then the following legs (trace_builder.remaining_path,
        # shared with the simulator).
        result = Verifier(grid, contracts, drone).verify(Plan(actions=remaining), initial=state, first_step=k,
                                                         head=sim.head_progress)
        for ev in events or []:
            ev.remaining_plan_affected = not result.passed
        if result.passed:
            return  # nothing changes: the drone carries on along the leg that was just checked

        v = result.violations[0]  # the earliest one along the remaining trace
        self.detections.append(Detection(
            tick=sim.tick_count, trigger=trigger, trigger_detail=detail,
            contract_name=v.contract_name, contract_type=v.contract_type, reason=v.reason,
            position=state.position, current_step=k, violating_step=v.step_index,
            detection_lead_ticks=v.trace_index,
            detection_lead_steps=None if v.step_index is None else v.step_index - k + 1,
        ))
        for ev in events or []:
            ev.repair_triggered = True
        self._emit("detection", tick=sim.tick_count, detection=self.detections[-1].model_dump(mode="json"))
        self._emit("repair_started", tick=sim.tick_count, reason=v.reason,
                   remaining_plan=[a.model_dump(mode="json") for a in remaining])

        decision = handle_unsafe_plan(
            state=state, remaining=remaining, grid=grid, original_grid=self.grid,
            mission_contracts=self.contracts, already_skipped=[s.id for s in self.skipped], drone=drone,
            llm_repairer=self.llm_repairer, repair_config=self.repair_config,
            run_id=f"{self.name}-s{self.seed}-t{sim.tick_count}", tick=sim.tick_count, safety_only=returning,
        )
        self.skipped += decision.skipped
        for s_ in decision.skipped:
            self._emit("checkpoint_skipped", tick=sim.tick_count, checkpoint=s_.model_dump(mode="json"))
        if decision.skipped:
            self._track_contracts(decision.contracts if decision.kind != DecisionKind.RETURN_TO_BASE else
                                  runtime_contracts(self.contracts, self.grid, grid, [s.id for s in self.skipped]),
                                  grid, why="; ".join(s_.reason for s_ in decision.skipped))
        if decision.kind == DecisionKind.RETURN_TO_BASE:
            self._track_contracts(decision.contracts, grid,
                                  why="repair was rejected; returning to base, so only the safety contracts apply")
        rep = decision.repair
        self.repairs.append(RepairRecord(
            tick=sim.tick_count, decision=decision.kind,
            status=rep.status.value if rep else "not_run",
            methods=(rep.metrics.methods_used if rep else []) + (["fallback_astar"] if decision.kind == DecisionKind.RETURN_TO_BASE else []),
            attempts=rep.metrics.attempts if rep else 0,
            llm_calls=rep.metrics.llm_calls if rep else 0,
            latency_s=rep.metrics.latency_s if rep else 0.0,
            message=decision.message, skipped=[s.id for s in decision.skipped],
            remaining_before=remaining, remaining_after=decision.plan,
            preservation_lcs=preservation_lcs(Plan(actions=remaining), Plan(actions=decision.plan)),
        ))
        self._emit("repair_result", tick=sim.tick_count, repair=self.repairs[-1].model_dump(mode="json"))
        if decision.kind != DecisionKind.RESUME:
            self.final_decision = decision.kind
            self.stop_message = decision.message
        self.active_contracts = decision.contracts
        sim.load_plan(decision.plan)

    # ------------------------------------------------------------------ metrics

    def _result(self, crashed: bool, not_started: bool, battery_min: float) -> RuntimeRun:
        sim = self.sim
        planned = list(dict.fromkeys(a.target for a in self.plan if a.type == ActionType.INSPECT))
        done = list(sim.state.inspected)
        skipped = list(self.skipped)
        if self.final_decision in (DecisionKind.RETURN_TO_BASE, DecisionKind.HOLD):
            why = "returned to base" if self.final_decision == DecisionKind.RETURN_TO_BASE else "holding, operator needed"
            skipped += [SkippedCheckpoint(id=c, reason=f"not inspected: mission ended early ({why})", tick=sim.tick_count)
                        for c in planned if c not in done and c not in {s.id for s in skipped}]

        if not_started:
            outcome = MissionOutcome.NOT_STARTED
        elif crashed:
            outcome = MissionOutcome.CRASHED
        elif self.final_decision == DecisionKind.HOLD:
            outcome = MissionOutcome.HOLDING
        elif self.final_decision == DecisionKind.RETURN_TO_BASE:
            outcome = MissionOutcome.RETURNED_TO_BASE
        elif all(c in done for c in planned):
            outcome = MissionOutcome.COMPLETED
        else:
            outcome = MissionOutcome.PARTIAL
            if self.approach != AEGIS:
                skipped += [SkippedCheckpoint(id=c, reason="not inspected (no runtime monitoring)")
                            for c in planned if c not in done and c not in {s.id for s in skipped}]

        nominal = build_trace(Plan(actions=self.plan), self.grid, self.drone)
        start = self.drone.start_battery
        planned_used = round(start - nominal.final.battery, 6)
        used = round(start - sim.state.battery, 6)
        reserves = [c.min_percent for c in self.contracts if isinstance(c, BatteryReserve)]
        actual = self.recorder.found
        first = self.detections[0] if self.detections else None
        repairs = [r for r in self.repairs if r.status != "not_run"]
        message = self.stop_message or {
            MissionOutcome.COMPLETED: "mission completed",
            MissionOutcome.PARTIAL: "mission partially completed; skipped: "
            + "; ".join(f"{s.id} ({s.reason})" for s in skipped),
            MissionOutcome.CRASHED: "flight ended: " + (actual[-1].detail if actual else "crashed"),
        }.get(outcome, outcome.value)

        relaxed = sum(a.kind == RELAXATION for a in self.adaptations)
        metrics = RuntimeMetrics(
            approach=self.approach, scenario=self.name, seed=self.seed, ticks=sim.tick_count,
            violation_detected=bool(self.detections), detections=len(self.detections),
            detection_lead_ticks=first.detection_lead_ticks if first else None,
            detection_lead_steps=first.detection_lead_steps if first else None,
            repairs_triggered=len(self.repairs), repair_triggered=bool(self.repairs),
            repair_success=None if not self.repairs else all(
                r.decision == DecisionKind.RESUME for r in self.repairs),
            repair_methods=[m for r in self.repairs for m in r.methods],
            repair_attempts=sum(r.attempts for r in repairs),
            repair_llm_calls=sum(r.llm_calls for r in repairs),
            repair_latency_s=round(sum(r.latency_s for r in repairs), 4),
            outcome=outcome, operator_needed=outcome == MissionOutcome.HOLDING,
            checkpoints_planned=planned, checkpoints_done=done, checkpoints_skipped=skipped,
            actual_violations=len(actual), actual_violation_kinds=sorted({v.kind for v in actual}),
            battery_start=start, battery_final=sim.state.battery, battery_min=battery_min,
            battery_reserve=max((reserve_level(self.drone, p) for p in reserves), default=None),
            planned_battery_used=planned_used, battery_used=used,
            extra_battery_used=round(used - planned_used, 6),
            contract_adaptations=len(self.adaptations), contract_tightenings=len(self.adaptations) - relaxed,
            contract_relaxations=relaxed, operator_review_needed=relaxed > 0,
            message=message,
        )
        return RuntimeRun(
            metrics=metrics, detections=self.detections, repairs=self.repairs, events=self.event_records,
            actual_violations=actual, contract_adaptations=self.adaptations,
            repair_triggered=bool(self.repairs), operator_review_needed=relaxed > 0, executed=sim.executed, original_plan=self.plan, ticks=sim.history,
        )


# --------------------------------------------------------------------------- entry points


def run_scenario(scenario: Scenario, approach: str = AEGIS, **kwargs) -> RuntimeRun:
    """Run one scenario under one approach (aegis | no_monitor | preflight_only)."""
    return RuntimeMonitor.from_scenario(scenario, approach=approach, **kwargs).run()


def run_aegis(scenario: Scenario, **kwargs) -> RuntimeRun:
    return run_scenario(scenario, AEGIS, **kwargs)


def run_no_monitor(scenario: Scenario, **kwargs) -> RuntimeRun:
    """Baseline: execute the original plan blindly; record which violations actually happen."""
    return run_scenario(scenario, NO_MONITOR, **kwargs)


def run_preflight_only(scenario: Scenario, **kwargs) -> RuntimeRun:
    """Baseline: verify once before take-off, never again; record violations during the mission."""
    return run_scenario(scenario, PREFLIGHT_ONLY, **kwargs)
