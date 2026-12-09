"""Full AEGIS workflow: contracts -> plan -> verify -> repair -> execute + monitor.

Stages, in order:

    extract             the LLM proposes contracts (unconfirmed)
    await_confirmation  stop until the operator confirms (possibly edited) contracts
    plan                the LLM writes a plan (format-checked only)
    verify              the deterministic verifier checks it
    repair              targeted repair of the failing parts (only if verify failed)
    ready               the current plan passes verification
    execute             fly it in the simulator under the runtime monitor
    results             the run's metrics, detections, repairs and contract adaptations

Each stage reports through a progress callback (Progress objects), so the API can stream it.
The stages can be run one by one (the REST API does that, one endpoint per stage) or all at once
with `run()`. Nothing here decides safety: the verifier does.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Callable, Sequence

from pydantic import BaseModel, ConfigDict, Field

from aegis.contracts.extractor import ContractExtractor, ExtractionResult
from aegis.contracts.schema import Contract, ContractProposal
from aegis.core.errors import PlanNotReadyError, ScenarioError
from aegis.core.grid import load_map
from aegis.core.mission import Mission, MissionStatus
from aegis.core.plan import Plan, PlanSource
from aegis.core.state import DroneConfig
from aegis.llm.client import LLMProvider, create_provider
from aegis.pipeline.config import Settings, load_settings
from aegis.planner.llm_planner import LLMPlanner, PlanningResult
from aegis.repair.llm_repairer import LLMRepairer
from aegis.repair.loop import RepairLoop, RepairOutcome
from aegis.runtime.events import RuntimeEvent, Scenario
from aegis.runtime.monitor import MissionOutcome, RuntimeMonitor, RuntimeRun
from aegis.verifier.result import VerificationResult
from aegis.verifier.verifier import Verifier


class Stage(str, Enum):
    EXTRACT = "extract"
    AWAIT_CONFIRMATION = "await_confirmation"
    PLAN = "plan"
    VERIFY = "verify"
    REPAIR = "repair"
    READY = "ready"
    EXECUTE = "execute"
    RESULTS = "results"


class Progress(BaseModel):
    stage: Stage
    status: str = Field(description="started | completed | waiting | skipped | failed")
    message: str
    data: dict[str, Any] = Field(default_factory=dict)


ProgressCallback = Callable[[Progress], None]
# operator(proposal) -> the contracts to confirm (edited or as proposed), or None to stop and wait
Operator = Callable[[ContractProposal], "list[Contract] | None"]


class PipelineResult(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    mission: Mission
    stage: Stage = Field(description="The last stage reached.")
    extraction: ExtractionResult | None = None
    planning: PlanningResult | None = None
    verification: VerificationResult | None = None
    repair: RepairOutcome | None = None
    run: RuntimeRun | None = None

    @property
    def waiting_for_confirmation(self) -> bool:
        return self.stage == Stage.AWAIT_CONFIRMATION


class Orchestrator:
    """Runs the AEGIS stages for missions. One instance can serve many missions."""

    def __init__(
        self,
        settings: Settings | None = None,
        provider: LLMProvider | None = None,
        progress: ProgressCallback | None = None,
    ):
        self.settings = settings or load_settings()
        self._provider = provider
        self.progress = progress

    # ------------------------------------------------------------------ LLM components

    @property
    def provider(self) -> LLMProvider:
        if self._provider is None:  # created on first use: no LLM is touched just to build the app
            self._provider = create_provider(self.settings.llm)
        return self._provider

    def extractor(self) -> ContractExtractor:
        return ContractExtractor.from_config(self.settings.llm, self.provider)

    def planner(self) -> LLMPlanner:
        return LLMPlanner.from_config(self.settings.llm, self.provider)

    def repairer(self) -> LLMRepairer:
        return LLMRepairer.from_config(self.settings.llm, self.provider)

    def _report(self, stage: Stage, status: str, message: str, progress: ProgressCallback | None = None, **data) -> None:
        callback = progress or self.progress
        if callback is not None:
            callback(Progress(stage=stage, status=status, message=message, data=data))

    # ------------------------------------------------------------------ stages

    @staticmethod
    def create_mission(map_id: str, instruction: str, drone: DroneConfig | None = None) -> Mission:
        return Mission(instruction=instruction, map_name=map_id, grid=load_map(map_id), drone=drone or DroneConfig())

    def extract(self, mission: Mission, progress: ProgressCallback | None = None) -> ExtractionResult:
        """The LLM proposes contracts. They are attached UNCONFIRMED; planning is refused until
        the operator confirms them."""
        self._report(Stage.EXTRACT, "started", "asking the LLM to propose contracts", progress)
        result = self.extractor().extract(mission.instruction, mission.grid, run_id=mission.id)
        mission.propose_contracts(result.proposal)
        self._report(Stage.EXTRACT, "completed", f"{len(result.proposal.proposed)} contract(s) proposed", progress,
                     contracts=[c.name for c in result.proposal.proposed], llm_attempts=len(result.attempts))
        self._report(Stage.AWAIT_CONFIRMATION, "waiting", "waiting for the operator to confirm the contracts", progress)
        return result

    def confirm(self, mission: Mission, edited: Sequence[Contract] | None = None,
                progress: ProgressCallback | None = None) -> None:
        mission.confirm_contracts(list(edited) if edited is not None else None)
        self._report(Stage.AWAIT_CONFIRMATION, "completed", "contracts confirmed by the operator", progress,
                     contracts_hash=mission.confirmed_contracts_hash)

    def plan(self, mission: Mission, progress: ProgressCallback | None = None) -> PlanningResult:
        mission.require_confirmed_contracts()
        self._report(Stage.PLAN, "started", "asking the LLM for a plan", progress)
        result = self.planner().plan_for_mission(mission, run_id=mission.id)  # stores the new version
        stored = result.plan
        self._report(Stage.PLAN, "completed", f"plan version {stored.version} with {len(stored)} step(s)", progress,
                     version=stored.version, llm_attempts=len(result.attempts))
        return result

    def verify(self, mission: Mission, plan: Plan | None = None, progress: ProgressCallback | None = None) -> VerificationResult:
        plan = plan or self._current(mission)
        self._report(Stage.VERIFY, "started", f"verifying plan version {plan.version}", progress)
        result = Verifier.for_mission(mission).verify(plan)
        if result.passed and plan is mission.current_plan:
            mission.status = MissionStatus.VERIFIED
            self._report(Stage.READY, "completed", f"plan version {plan.version} passes every contract", progress)
        self._report(Stage.VERIFY, "completed",
                     "passed" if result.passed else f"{len(result.violations)} violation(s): {result.violations[0].reason}",
                     progress, passed=result.passed, unsafe_steps=result.unsafe_steps)
        return result

    def repair(self, mission: Mission, plan: Plan | None = None, progress: ProgressCallback | None = None) -> RepairOutcome:
        """Targeted repair. An accepted repair that changed the plan is stored as a new version."""
        plan = plan or self._current(mission)
        self._report(Stage.REPAIR, "started", f"repairing plan version {plan.version}", progress)
        outcome = RepairLoop.for_mission(mission, self.repairer(), self.settings.repair).run(plan, run_id=mission.id)
        if outcome.accepted and outcome.final_plan.actions != plan.actions:
            stored = mission.add_plan(outcome.final_plan.model_copy(update={"source": PlanSource.REPAIR}))
            outcome = outcome.model_copy(update={"final_plan": stored})
        if outcome.accepted:
            mission.status = MissionStatus.VERIFIED
            self._report(Stage.READY, "completed", f"plan version {outcome.final_plan.version} passes every contract", progress)
        self._report(Stage.REPAIR, "completed" if outcome.accepted else "failed", outcome.message, progress,
                     repair_status=outcome.status.value, attempts=len(outcome.attempts),
                     preservation_lcs=outcome.metrics.preservation_lcs)
        return outcome

    def require_ready(self, mission: Mission) -> Plan:
        """The current plan, if contracts are confirmed and the plan passes verification."""
        mission.require_confirmed_contracts()
        plan = self._current(mission)
        result = Verifier.for_mission(mission).verify(plan)
        if not result.passed:
            raise PlanNotReadyError(
                f"plan version {plan.version} does not pass verification ({result.violations[0].reason}); "
                "repair it before executing"
            )
        return plan

    def execute(
        self,
        mission: Mission,
        scenario: Scenario | None = None,
        events: Sequence[RuntimeEvent] | None = None,
        seed: int | None = None,
        on_message: Callable[[dict], None] | None = None,
        progress: ProgressCallback | None = None,
    ) -> RuntimeRun:
        """Fly the current (verified) plan in the simulator with the runtime monitor. A scenario
        contributes its events (and seed / battery noise); the mission's own map, contracts, drone
        and plan are always the ones used."""
        plan = self.require_ready(mission)
        if scenario is not None and scenario.map_name != mission.map_name and scenario.grid != mission.grid:
            raise ScenarioError(f"scenario {scenario.name!r} is for map {scenario.map_name!r}, "
                                f"but the mission uses map {mission.map_name!r}")
        events = list(events if events is not None else (scenario.events if scenario else []))
        if seed is None:
            seed = scenario.seed if scenario else self.settings.simulator.default_seed
        noise = scenario.battery_noise if scenario else self.settings.simulator.battery_noise
        mission.status = MissionStatus.EXECUTING
        self._report(Stage.EXECUTE, "started", f"executing plan version {plan.version}", progress,
                     events=len(events), seed=seed)
        monitor = RuntimeMonitor.for_mission(
            mission, plan, events, seed=seed, battery_noise=noise, llm_repairer=self.repairer(),
            repair_config=self.settings.repair, name=scenario.name if scenario else "no_events",
            on_message=on_message,
        )
        run = monitor.run()
        good = run.metrics.outcome in (MissionOutcome.COMPLETED, MissionOutcome.PARTIAL)
        mission.status = MissionStatus.COMPLETED if good else MissionStatus.ABORTED
        self._report(Stage.EXECUTE, "completed", run.metrics.message, progress)
        self._report(Stage.RESULTS, "completed", f"outcome: {run.metrics.outcome.value}", progress,
                     outcome=run.metrics.outcome.value, operator_review_needed=run.operator_review_needed)
        return run

    # ------------------------------------------------------------------ all at once

    def run(
        self,
        mission: Mission,
        operator: Operator | None = None,
        scenario: Scenario | None = None,
        seed: int | None = None,
        on_message: Callable[[dict], None] | None = None,
        progress: ProgressCallback | None = None,
    ) -> PipelineResult:
        """Every stage in order. Without an operator (or if it returns None) the pipeline stops at
        await_confirmation: contracts are never confirmed automatically. Call run() again after
        confirming; stages already done (contracts proposed) are not repeated."""
        out = PipelineResult(mission=mission, stage=Stage.EXTRACT)
        if not mission.contracts_confirmed:
            if not mission.contracts:
                out.extraction = self.extract(mission, progress)
            contracts = operator(ContractProposal(instruction=mission.instruction, proposed=mission.contracts)) if operator else None
            if contracts is None:
                out.stage = Stage.AWAIT_CONFIRMATION
                return out
            self.confirm(mission, contracts, progress)

        out.stage = Stage.PLAN
        out.planning = self.plan(mission, progress)
        out.stage = Stage.VERIFY
        out.verification = self.verify(mission, progress=progress)
        if not out.verification.passed:
            out.stage = Stage.REPAIR
            out.repair = self.repair(mission, progress=progress)
            if not out.repair.accepted:
                return out
        else:
            self._report(Stage.REPAIR, "skipped", "the plan already passes every contract", progress)
        out.stage = Stage.EXECUTE
        out.run = self.execute(mission, scenario=scenario, seed=seed, on_message=on_message, progress=progress)
        out.stage = Stage.RESULTS
        return out

    @staticmethod
    def _current(mission: Mission) -> Plan:
        if mission.current_plan is None:
            raise PlanNotReadyError(f"mission {mission.id} has no plan yet; generate one first")
        return mission.current_plan
