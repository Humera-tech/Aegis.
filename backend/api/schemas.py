"""Request/response models: the single source of truth for the API.

Every REST response and every WebSocket message is one of these models. docs/openapi.json is
generated from them (python -m api.main --export-openapi), including the WebSocket messages
(components "WSMessage" and WS*). Core AEGIS models (Contract, Action, Grid, Counterexample,
RuntimeMetrics, ...) are reused as they are, so the API can never drift from the engine.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field

from aegis.contracts.schema import Contract
from aegis.core.grid import Grid, Position
from aegis.core.mission import MissionStatus
from aegis.core.plan import Action, PlanSource
from aegis.core.state import DroneConfig, State, StateStatus
from aegis.repair.loop import RepairMetrics
from aegis.runtime.events import RuntimeEvent
from aegis.runtime.monitor import (
    ActualViolation,
    ContractAdaptation,
    Detection,
    EventRecord,
    RepairRecord,
    RuntimeMetrics,
)
from aegis.runtime.resume import SkippedCheckpoint
from aegis.verifier.counterexample import Counterexample
from aegis.verifier.result import ContractCheck, StepStatus


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- errors


class ErrorResponse(BaseModel):
    """Every error, from every endpoint."""

    error: str = Field(description="Machine-readable code, e.g. mission_not_found, contracts_not_confirmed, llm_failed.")
    message: str = Field(description="Human-readable explanation.")
    details: Any = Field(default=None, description="Extra data: validation errors, LLM attempt history, ids.")


# --------------------------------------------------------------------------- catalog


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    version: str
    llm_provider: str
    fake_mode: bool = Field(description="True when LLM_PROVIDER=fake: canned replies, no Ollama or API key needed.")
    llm_available: bool
    database: str


class MapSummary(BaseModel):
    id: str
    name: str
    description: str
    width: int
    height: int
    checkpoints: list[str]
    zones: list[str]


class MapResponse(BaseModel):
    id: str
    map: Grid


class ScenarioSummary(BaseModel):
    id: str
    name: str
    description: str
    map_id: str
    seed: int
    events: list[RuntimeEvent]


# --------------------------------------------------------------------------- missions and contracts


class CreateMissionRequest(_Strict):
    map_id: str = Field(min_length=1, examples=["small_field"])
    instruction: str = Field(min_length=1, max_length=2000, examples=["Inspect C1 then C2 and return to base."])
    drone: DroneConfig | None = Field(default=None, description="Battery model; defaults to capacity 100, move 1, inspect 2.")


class MissionResponse(BaseModel):
    id: str
    map_id: str
    instruction: str
    status: MissionStatus
    drone: DroneConfig
    contracts: list[Contract]
    contracts_confirmed: bool = Field(description="True only if the operator confirmed exactly the current contracts.")
    contracts_hash: str = Field(description="SHA-256 of the current contracts.")
    confirmed_contracts_hash: str | None = Field(description="Hash at confirmation time; differs from contracts_hash once edited.")
    plan_versions: int
    current_plan_version: int | None
    created_at: datetime
    updated_at: datetime


class LLMAttemptOut(BaseModel):
    attempt: int
    timestamp: str
    provider: str
    model: str
    latency_s: float
    ok: bool
    error_kind: str | None = None
    error: str | None = None
    raw_text: str


class ContractProposalOut(BaseModel):
    instruction: str
    proposed: list[Contract]
    confirmed: Literal[False] = False


class ExtractResponse(BaseModel):
    mission: MissionResponse
    proposal: ContractProposalOut
    llm_attempts: list[LLMAttemptOut]


class UpdateContractsRequest(_Strict):
    contracts: list[Contract] = Field(description="The full new contract list (replaces the current one; unconfirmed until confirmed).")


# --------------------------------------------------------------------------- plans and verification


class PlanVersionResponse(BaseModel):
    version: int
    source: PlanSource
    parent_version: int | None
    actions: list[Action]
    created_at: datetime


class PlanResponse(BaseModel):
    mission_id: str
    plan: PlanVersionResponse
    llm_attempts: list[LLMAttemptOut]


class PlanListResponse(BaseModel):
    mission_id: str
    current_version: int | None
    plans: list[PlanVersionResponse]


class PlanVersionRequest(_Strict):
    plan_version: int | None = Field(default=None, description="Defaults to the current (latest) plan version.")


class VerificationResponse(BaseModel):
    mission_id: str
    plan_version: int
    passed: bool
    checks: list[ContractCheck] = Field(description="One per contract: pass/fail and how many states violate it.")
    violations: list[Counterexample] = Field(description="Counterexamples: the first state that breaks each failing contract.")
    steps: list[StepStatus] = Field(description="Every plan step, safe or not, and which contracts it breaks.")
    safe_steps: list[int]
    unsafe_steps: list[int]
    trace: list[State] = Field(description="The replayed flight, one state per tick (state 0 = take-off).")


class RepairAttemptOut(BaseModel):
    number: int
    violation_key: str
    contract_name: str
    violation_reason: str
    step_index: int | None
    method: str = Field(description="search (A*) | llm")
    widened_by: int
    window: str | None
    outcome: str
    detail: str
    latency_s: float
    llm_calls: int
    severity_before: int
    severity_after: int | None


class RepairResponse(BaseModel):
    mission_id: str
    status: Literal["accepted", "rejected"]
    message: str
    original_version: int
    final_version: int = Field(description="The new plan version if the repair was accepted and changed the plan.")
    final_plan: list[Action]
    attempts: list[RepairAttemptOut]
    metrics: RepairMetrics
    final_verification: VerificationResponse


# --------------------------------------------------------------------------- execution and runs


class ExecuteRequest(_Strict):
    scenario_id: str | None = Field(default=None, description="Runtime event file from GET /scenarios; none = no events.")
    seed: int | None = Field(default=None, description="Defaults to the scenario's seed, else configs/simulator.yaml.")
    tick_delay_ms: int | None = Field(default=None, ge=0, description="Pause after each tick, for watching live. Default from config.")


RunStatus = Literal["running", "finished", "failed"]


class ExecuteResponse(BaseModel):
    run_id: str
    mission_id: str
    status: RunStatus
    scenario_id: str | None
    seed: int
    tick_delay_ms: int
    websocket_url: str = Field(description="Path of the WebSocket that streams this run, e.g. /ws/runs/<run_id>.")


class RunResult(BaseModel):
    metrics: RuntimeMetrics
    detections: list[Detection]
    repairs: list[RepairRecord]
    events: list[EventRecord]
    actual_violations: list[ActualViolation]
    contract_adaptations: list[ContractAdaptation]
    repair_triggered: bool = Field(description="At least one repair was triggered during the run.")
    operator_review_needed: bool = Field(description="A contract was RELAXED mid-flight (a checkpoint dropped, coverage or "
                                                     "ordering no longer checked, a zone removed); the operator should review it. "
                                                     "Tightenings (e.g. a newly closed zone avoided) are listed but do not set it.")
    executed: list[Action] = Field(description="The plan as actually flown.")
    original_plan: list[Action]
    path: list[Position] = Field(description="Drone position after every tick (index = tick).")


class RunResponse(BaseModel):
    run_id: str
    mission_id: str
    scenario_id: str | None
    seed: int
    tick_delay_ms: int
    status: RunStatus
    created_at: datetime
    finished_at: datetime | None
    error: str | None = None
    result: RunResult | None = Field(default=None, description="Present once status is 'finished'.")


# --------------------------------------------------------------------------- WebSocket messages


class _WS(BaseModel):
    run_id: str
    seq: int = Field(description="0, 1, 2, ... in sending order.")
    tick: int = Field(description="Simulation tick the message belongs to.")


class WSState(_WS):
    """Sent once per tick (and once for tick 0, before take-off)."""

    type: Literal["state"] = "state"
    step: int | None = Field(description="As-flown index of the action that produced this state (None at tick 0).")
    action: Action | None
    position: Position
    touched: list[Position]
    battery: float
    status: StateStatus
    inspected: list[str]


class WSEvent(_WS):
    type: Literal["event"] = "event"
    event: RuntimeEvent
    description: str


class WSDetection(_WS):
    type: Literal["detection"] = "detection"
    detection: Detection


class WSRepairStarted(_WS):
    type: Literal["repair_started"] = "repair_started"
    reason: str
    remaining_plan: list[Action]


class WSRepairResult(_WS):
    type: Literal["repair_result"] = "repair_result"
    repair: RepairRecord


class WSContractAdapted(_WS):
    type: Literal["contract_adapted"] = "contract_adapted"
    adaptation: ContractAdaptation


class WSCheckpointSkipped(_WS):
    type: Literal["checkpoint_skipped"] = "checkpoint_skipped"
    checkpoint: SkippedCheckpoint


class WSOutcome(_WS):
    """Always the last message of a run."""

    type: Literal["outcome"] = "outcome"
    outcome: str = Field(description="completed | partial | returned_to_base | holding | crashed | not_started | error")
    message: str
    operator_review_needed: bool
    metrics: RuntimeMetrics | None = Field(description="None only when outcome is 'error'.")


WSMessage = Annotated[
    Union[WSState, WSEvent, WSDetection, WSRepairStarted, WSRepairResult, WSContractAdapted, WSCheckpointSkipped, WSOutcome],
    Field(discriminator="type"),
]
WS_MESSAGE_MODELS = (WSState, WSEvent, WSDetection, WSRepairStarted, WSRepairResult, WSContractAdapted,
                     WSCheckpointSkipped, WSOutcome)
