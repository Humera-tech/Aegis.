"""Run targeted repair."""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends

from api.db.repositories import MissionRepository
from api.schemas import ErrorResponse, PlanVersionRequest, RepairResponse
from api.services import AppState, plan_version, repair_out, state

router = APIRouter(tags=["repair"])


@router.post("/missions/{mission_id}/repair", response_model=RepairResponse,
             responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}, 502: {"model": ErrorResponse}})
def repair_plan(mission_id: str, req: PlanVersionRequest | None = Body(default=None),
                app: AppState = Depends(state)) -> RepairResponse:
    """Repair only the failing parts of a plan version (default: the current one), re-verifying
    after every attempt. An accepted repair that changed the plan is stored as a new version
    (source "repair"). A rejected repair stores nothing; its attempt history explains why."""
    with app.db.session() as s:
        repo = MissionRepository(s)
        mission = repo.get(mission_id)
        mission.require_confirmed_contracts()
        plan = plan_version(mission, req.plan_version if req else None)
        outcome = app.orchestrator.repair(mission, plan)
        repo.save(mission)
        return repair_out(mission_id, plan, outcome)
