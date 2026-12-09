"""Main verifier: plan -> trace -> propositions -> check every contract."""

from __future__ import annotations

from typing import TYPE_CHECKING, Iterable

from aegis.contracts.compiler import CompiledContract, compile_contracts
from aegis.contracts.schema import Contract
from aegis.contracts.templates import ContractType
from aegis.core.grid import Grid
from aegis.core.plan import ActionType, Plan
from aegis.core.state import DroneConfig, State, StateStatus
from aegis.core.trace import ExecutionTrace
from aegis.verifier.counterexample import (
    INSPECT_WRONG_CELL,
    RETURN_NOT_AT_BASE,
    UNKNOWN_CHECKPOINT,
    WAYPOINT_OUT_OF_BOUNDS,
    WELL_FORMED,
    Counterexample,
    build_counterexample,
    explain,
)
from aegis.verifier.ltlf import And, Evaluator, Globally, Labels, atoms, violation_points
from aegis.verifier.propositions import PropositionLabeler
from aegis.verifier.result import ContractCheck, StepStatus, VerificationResult
from aegis.verifier.trace_builder import HeadProgress, build_trace

if TYPE_CHECKING:
    from aegis.core.mission import Mission

# Contracts whose failure cannot be pinned on one step: "C2 is never inspected" is a missing step,
# not a wrong one. Their counterexamples have step_index=None and they do not mark steps unsafe.
_NOT_LOCALIZED = {ContractType.WAYPOINT_COVERAGE}


class Verifier:
    """Checks plans against a fixed map and contract set. Contracts are compiled once.

    Fully deterministic: no LLM and no path search is involved in deciding pass/fail.
    """

    def __init__(self, grid: Grid, contracts: Iterable[Contract], drone: DroneConfig | None = None):
        self.grid = grid
        self.drone = drone or DroneConfig()
        self.compiled: list[CompiledContract] = compile_contracts(contracts, grid)
        self.labeler = PropositionLabeler(grid, self.drone)
        self._atoms = set().union(*(atoms(c.formula) for c in self.compiled)) if self.compiled else set()

    @classmethod
    def for_mission(cls, mission: "Mission") -> "Verifier":
        """Verifier for a mission; refuses if its contracts are unconfirmed or changed since confirmation."""
        return cls(mission.grid, mission.require_confirmed_contracts(), mission.drone)

    def verify(
        self, plan: Plan, initial: State | None = None, first_step: int = 0, head: HeadProgress | None = None
    ) -> VerificationResult:
        """Verify `plan`. With `initial`/`first_step`, verify the remaining part of a plan from the
        middle of a mission (used by the runtime monitor); with `head`, the first action continues
        the drone's ORIGINAL leg (trace_builder.remaining_path) instead of a new line from here."""
        trace = build_trace(plan, self.grid, self.drone, initial=initial, first_step=first_step, head=head)
        labels = self.labeler.label(trace, self._atoms)

        checks: list[ContractCheck] = []
        violations: list[Counterexample] = []
        blamed: dict[int, list[str]] = {}

        def blame(step: int | None, name: str) -> None:
            if step is not None and name not in blamed.setdefault(step, []):
                blamed[step].append(name)

        for cc in self.compiled:
            ev = Evaluator(cc.formula, labels)
            first = ev.first_violation(0)
            checks.append(
                ContractCheck(
                    name=cc.name,
                    type=cc.contract.type.value,
                    formula=cc.formula_text,
                    passed=first is None,
                    violation_count=0 if first is None else violation_count(cc.formula, labels),
                )
            )
            if first is None:
                continue
            localized = cc.contract.type not in _NOT_LOCALIZED
            violations.append(
                build_counterexample(
                    contract_name=cc.name,
                    contract_type=cc.contract.type.value,
                    formula=cc.formula_text,
                    trace_index=first,
                    trace=trace,
                    plan=plan,
                    reason=explain(cc.contract, trace[first], trace, plan, self.grid, self.drone, first_step),
                    localized=localized,
                    first_step=first_step,
                )
            )
            if localized:
                for i in violation_points(cc.formula, labels):
                    blame(trace[i].step, cc.name)

        for cex in check_well_formed(plan, self.grid, trace, first_step):
            violations.append(cex)
            blame(cex.step_index, WELL_FORMED)

        violations.sort(key=lambda v: v.trace_index)
        steps = [
            StepStatus(
                index=first_step + k,
                action=a,
                safe=not blamed.get(first_step + k),
                violated_by=blamed.get(first_step + k, []),
            )
            for k, a in enumerate(plan.actions)
        ]
        return VerificationResult(
            passed=not violations, checks=checks, violations=violations, steps=steps, trace=trace
        )


def verify(
    plan: Plan,
    grid: Grid,
    contracts: Iterable[Contract],
    drone: DroneConfig | None = None,
    initial: State | None = None,
    first_step: int = 0,
) -> VerificationResult:
    """One-shot helper: Verifier(grid, contracts, drone).verify(plan, ...)."""
    return Verifier(grid, contracts, drone).verify(plan, initial=initial, first_step=first_step)


def check_well_formed(plan: Plan, grid: Grid, trace: ExecutionTrace, first_step: int = 0) -> list[Counterexample]:
    """Structural problems that make an action meaningless, independent of the contracts:
    a waypoint off the map, an inspect of a checkpoint that does not exist or is not at the
    waypoint, a return_to_base whose waypoint is not the base."""
    problems: list[Counterexample] = []

    def report(step: int, reason: str, issue: str, want_status: StateStatus | None = None) -> None:
        states = trace.states_for_step(step)
        state = next((s for s in states if s.status == want_status), states[-1]) if want_status else states[-1]
        problems.append(
            build_counterexample(
                contract_name=WELL_FORMED,
                contract_type=WELL_FORMED,
                formula=None,
                trace_index=state.index,
                trace=trace,
                plan=plan,
                reason=reason,
                first_step=first_step,
                issue=issue,
            )
        )

    for k, a in enumerate(plan.actions):
        step = first_step + k
        wp = f"({a.waypoint[0]},{a.waypoint[1]})"
        if not grid.in_bounds(a.waypoint):
            report(step, f"step {step} ({a.describe()}): waypoint {wp} is outside the {grid.width}x{grid.height} map", WAYPOINT_OUT_OF_BOUNDS)
        if a.type == ActionType.INSPECT:
            cp = grid.checkpoint(a.target or "")
            if cp is None:
                report(step, f"step {step} inspects unknown checkpoint {a.target!r}", UNKNOWN_CHECKPOINT, StateStatus.INSPECTING)
            elif cp.pos != a.waypoint:
                report(
                    step,
                    f"step {step} inspects {a.target} at {wp}, but {a.target} is at ({cp.pos[0]},{cp.pos[1]})",
                    INSPECT_WRONG_CELL,
                    StateStatus.INSPECTING,
                )
        if a.type == ActionType.RETURN_TO_BASE and a.waypoint != grid.base:
            report(step, f"step {step} returns to {wp}, but base is at ({grid.base[0]},{grid.base[1]})", RETURN_NOT_AT_BASE)
    return problems


def violation_count(formula, labels: Labels) -> int:
    """Size of a failure: violating states of G(f), failing conjuncts of an And, else 1 (0 if it holds)."""
    if isinstance(formula, Globally):
        return len(violation_points(formula, labels))
    if isinstance(formula, And):
        return sum(1 for part in formula.args if not Evaluator(part, labels).holds(0))
    return 0 if Evaluator(formula, labels).holds(0) else 1
