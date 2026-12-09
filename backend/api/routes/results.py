"""Run results: metrics, detections, repairs and contract adaptations."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from api.db.repositories import MissionRepository, RunRepository
from api.schemas import ErrorResponse, RunResponse
from api.services import AppState, run_out, state

router = APIRouter(tags=["runs"])


@router.get("/runs/{run_id}", response_model=RunResponse, responses={404: {"model": ErrorResponse}})
def get_run(run_id: str, app: AppState = Depends(state)) -> RunResponse:
    """status 'running' until the run ends; then 'finished' with the full result (or 'failed')."""
    with app.db.session() as s:
        return run_out(RunRepository(s).get(run_id))


@router.get("/missions/{mission_id}/runs", response_model=list[RunResponse], responses={404: {"model": ErrorResponse}})
def mission_runs(mission_id: str, app: AppState = Depends(state)) -> list[RunResponse]:
    with app.db.session() as s:
        MissionRepository(s).row(mission_id)
        return [run_out(r) for r in RunRepository(s).for_mission(mission_id)]
