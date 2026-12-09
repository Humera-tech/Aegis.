"""Create and list missions; propose, edit and confirm contracts."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from aegis.contracts.compiler import check_references
from aegis.contracts.schema import ContractSet
from aegis.core.mission import Mission, MissionStatus
from api.db.repositories import MissionRepository
from api.errors import ApiError
from api.schemas import (
    ContractProposalOut,
    CreateMissionRequest,
    ErrorResponse,
    ExtractResponse,
    MissionResponse,
    UpdateContractsRequest,
)
from api.services import AppState, attempts_out, get_map, mission_out, state

router = APIRouter(tags=["missions"])
E404 = {404: {"model": ErrorResponse}}


@router.post("/missions", response_model=MissionResponse, status_code=201,
             responses={404: {"model": ErrorResponse}, 422: {"model": ErrorResponse}})
def create_mission(req: CreateMissionRequest, app: AppState = Depends(state)) -> MissionResponse:
    grid = get_map(req.map_id)
    mission = Mission(instruction=req.instruction, map_name=req.map_id, grid=grid, **({"drone": req.drone} if req.drone else {}))
    with app.db.session() as s:
        row = MissionRepository(s).save(mission)
        return mission_out(row, mission)


@router.get("/missions", response_model=list[MissionResponse])
def list_missions(app: AppState = Depends(state)) -> list[MissionResponse]:
    with app.db.session() as s:
        repo = MissionRepository(s)
        return [mission_out(row, repo.get(row.id)) for row in repo.list()]


@router.get("/missions/{mission_id}", response_model=MissionResponse, responses=E404)
def get_mission(mission_id: str, app: AppState = Depends(state)) -> MissionResponse:
    with app.db.session() as s:
        repo = MissionRepository(s)
        return mission_out(repo.row(mission_id), repo.get(mission_id))


@router.post("/missions/{mission_id}/contracts/extract", response_model=ExtractResponse,
             responses={404: {"model": ErrorResponse}, 502: {"model": ErrorResponse}})
def extract_contracts(mission_id: str, app: AppState = Depends(state)) -> ExtractResponse:
    """The LLM proposes contracts. They replace the mission's contracts UNCONFIRMED: planning,
    verification, repair and execution answer 409 until POST .../contracts/confirm."""
    with app.db.session() as s:
        repo = MissionRepository(s)
        mission = repo.get(mission_id)
        result = app.orchestrator.extract(mission)
        row = repo.save(mission)
        return ExtractResponse(
            mission=mission_out(row, mission),
            proposal=ContractProposalOut(instruction=result.proposal.instruction, proposed=result.proposal.proposed),
            llm_attempts=attempts_out(result.attempts),
        )


@router.put("/missions/{mission_id}/contracts", response_model=MissionResponse,
            responses={404: {"model": ErrorResponse}, 422: {"model": ErrorResponse}})
def update_contracts(mission_id: str, req: UpdateContractsRequest, app: AppState = Depends(state)) -> MissionResponse:
    """Operator edits. Replaces the contract list; the mission is unconfirmed again until confirmed
    (the stored confirmation hash no longer matches)."""
    ContractSet(contracts=req.contracts)  # unique names -> 422 otherwise
    with app.db.session() as s:
        repo = MissionRepository(s)
        mission = repo.get(mission_id)
        for c in req.contracts:
            check_references(c, mission.grid)  # unknown zone / checkpoint ids -> 422
        mission.contracts = list(req.contracts)
        if not mission.contracts_confirmed and mission.status != MissionStatus.DRAFT:
            mission.status = MissionStatus.DRAFT
        row = repo.save(mission)
        return mission_out(row, mission)


@router.post("/missions/{mission_id}/contracts/confirm", response_model=MissionResponse,
             responses={404: {"model": ErrorResponse}, 422: {"model": ErrorResponse}})
def confirm_contracts(mission_id: str, app: AppState = Depends(state)) -> MissionResponse:
    """Operator approval of the mission's current contracts (records their hash)."""
    with app.db.session() as s:
        repo = MissionRepository(s)
        mission = repo.get(mission_id)
        if not mission.contracts:
            raise ApiError(422, "invalid_input", "there are no contracts to confirm; extract or PUT them first")
        app.orchestrator.confirm(mission)
        if mission.status == MissionStatus.CONTRACTS_CONFIRMED and mission.plans:
            mission.status = MissionStatus.PLANNED
        row = repo.save(mission)
        return mission_out(row, mission)
