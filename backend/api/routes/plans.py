"""Generate plans and list plan versions."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from api.db.repositories import MissionRepository
from api.schemas import ErrorResponse, PlanListResponse, PlanResponse
from api.services import AppState, attempts_out, plan_out, state

router = APIRouter(tags=["plans"])


@router.post("/missions/{mission_id}/plan", response_model=PlanResponse,
             responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}, 502: {"model": ErrorResponse}})
def generate_plan(mission_id: str, app: AppState = Depends(state)) -> PlanResponse:
    """The LLM writes a new plan version (format-checked only; POST .../verify checks safety).
    409 if the contracts are not confirmed, or changed since confirmation."""
    with app.db.session() as s:
        repo = MissionRepository(s)
        mission = repo.get(mission_id)
        mission.require_confirmed_contracts()
        result = app.orchestrator.plan(mission)
        repo.save(mission)
        row = next(r for r in repo.plan_rows(mission_id) if r.version == result.plan.version)
        return PlanResponse(mission_id=mission_id, plan=plan_out(row), llm_attempts=attempts_out(result.attempts))


@router.get("/missions/{mission_id}/plans", response_model=PlanListResponse, responses={404: {"model": ErrorResponse}})
def list_plans(mission_id: str, app: AppState = Depends(state)) -> PlanListResponse:
    """Every plan version, oldest first (source: llm = generated, repair = produced by repair)."""
    with app.db.session() as s:
        repo = MissionRepository(s)
        repo.row(mission_id)
        rows = repo.plan_rows(mission_id)
        return PlanListResponse(mission_id=mission_id, current_version=rows[-1].version if rows else None,
                                plans=[plan_out(r) for r in rows])
