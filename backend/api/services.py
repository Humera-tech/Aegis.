"""Shared state for the routes (settings, database, orchestrator, live runs) and the conversions
from core AEGIS models to the response schemas in api/schemas.py."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from fastapi import Request

from aegis.core.grid import MAPS_DIR, Grid, load_map
from aegis.core.mission import Mission
from aegis.core.plan import Plan
from aegis.pipeline.config import Settings
from aegis.pipeline.orchestrator import Orchestrator
from aegis.repair.loop import RepairOutcome
from aegis.runtime.events import Scenario, list_scenarios, load_scenario
from aegis.runtime.monitor import RuntimeRun
from aegis.verifier.result import VerificationResult
from api.db.database import Database
from api.db.models import MissionRow, PlanVersionRow, RunRow
from api.errors import ApiError, not_found
from api.schemas import (
    LLMAttemptOut,
    MissionResponse,
    PlanVersionResponse,
    RepairAttemptOut,
    RepairResponse,
    RunResponse,
    RunResult,
    VerificationResponse,
)

if TYPE_CHECKING:
    from api.websocket import RunManager


@dataclass
class AppState:
    settings: Settings
    db: Database
    orchestrator: Orchestrator
    runs: "RunManager"


def state(request: Request) -> AppState:
    return request.app.state.aegis


# --------------------------------------------------------------------------- catalog lookups


def map_ids() -> list[str]:
    return sorted(p.stem for p in MAPS_DIR.glob("*.json"))


def get_map(map_id: str) -> Grid:
    if map_id not in map_ids():  # only known names: never a file path from the request
        raise not_found("map", map_id)
    return load_map(map_id)


def get_scenario(scenario_id: str) -> Scenario:
    if scenario_id not in list_scenarios():
        raise not_found("scenario", scenario_id)
    return load_scenario(scenario_id)


def plan_version(mission: Mission, version: int | None) -> Plan:
    if not mission.plans:
        raise ApiError(409, "plan_not_ready", f"mission {mission.id} has no plan yet; POST /missions/{mission.id}/plan first")
    if version is None:
        return mission.plans[-1]
    for p in mission.plans:
        if p.version == version:
            return p
    raise ApiError(404, "plan_not_found", f"mission {mission.id} has no plan version {version}",
                   {"versions": [p.version for p in mission.plans]})


# --------------------------------------------------------------------------- conversions


def utc(t: datetime | None) -> datetime | None:
    """SQLite drops the time zone on the way back; every timestamp the API returns is UTC."""
    return t.replace(tzinfo=timezone.utc) if t is not None and t.tzinfo is None else t


def mission_out(row: MissionRow, m: Mission) -> MissionResponse:
    return MissionResponse(
        id=m.id, map_id=row.map_id, instruction=m.instruction, status=m.status, drone=m.drone,
        contracts=m.contracts, contracts_confirmed=m.contracts_confirmed, contracts_hash=m.contracts_hash(),
        confirmed_contracts_hash=m.confirmed_contracts_hash, plan_versions=len(m.plans),
        current_plan_version=m.current_plan.version if m.current_plan else None,
        created_at=utc(row.created_at), updated_at=utc(row.updated_at),
    )


def plan_out(row: PlanVersionRow) -> PlanVersionResponse:
    return PlanVersionResponse(version=row.version, source=row.source, parent_version=row.parent_version,
                               actions=row.actions, created_at=utc(row.created_at))


def attempts_out(attempts) -> list[LLMAttemptOut]:
    return [LLMAttemptOut.model_validate(a.model_dump(exclude={"user_prompt", "prompt_tokens", "completion_tokens"}))
            for a in attempts]


def verification_out(mission_id: str, version: int, r: VerificationResult) -> VerificationResponse:
    return VerificationResponse(
        mission_id=mission_id, plan_version=version, passed=r.passed, checks=r.checks, violations=r.violations,
        steps=r.steps, safe_steps=r.safe_steps, unsafe_steps=r.unsafe_steps, trace=r.trace.states,
    )


def repair_out(mission_id: str, original: Plan, outcome: RepairOutcome) -> RepairResponse:
    return RepairResponse(
        mission_id=mission_id, status=outcome.status.value, message=outcome.message,
        original_version=original.version, final_version=outcome.final_plan.version,
        final_plan=outcome.final_plan.actions,
        attempts=[RepairAttemptOut(
            number=a.number, violation_key=a.violation_key, contract_name=a.contract_name,
            violation_reason=a.violation_reason, step_index=a.step_index, method=a.method, widened_by=a.widened_by,
            window=a.window.describe() if a.window else None, outcome=a.outcome.value, detail=a.detail,
            latency_s=a.latency_s, llm_calls=a.llm_calls, severity_before=a.severity_before,
            severity_after=a.severity_after,
        ) for a in outcome.attempts],
        metrics=outcome.metrics,
        final_verification=verification_out(mission_id, outcome.final_plan.version, outcome.final_result),
    )


def run_result(run: RuntimeRun, start) -> RunResult:
    return RunResult(
        metrics=run.metrics, detections=run.detections, repairs=run.repairs, events=run.events,
        actual_violations=run.actual_violations, contract_adaptations=run.contract_adaptations,
        repair_triggered=run.repair_triggered, operator_review_needed=run.operator_review_needed, executed=run.executed, original_plan=run.original_plan,
        path=[start, *(t.state.position for t in run.ticks)],
    )


def run_out(row: RunRow) -> RunResponse:
    return RunResponse(
        run_id=row.id, mission_id=row.mission_id, scenario_id=row.scenario_id, seed=row.seed,
        tick_delay_ms=row.tick_delay_ms, status=row.status, created_at=utc(row.created_at),
        finished_at=utc(row.finished_at), error=row.error,
        result=RunResult.model_validate(row.result) if row.result else None,
    )
