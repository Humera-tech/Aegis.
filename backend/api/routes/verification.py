"""Verify plans and return counterexamples."""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends

from api.db.repositories import MissionRepository
from api.schemas import ErrorResponse, PlanVersionRequest, VerificationResponse
from api.services import AppState, plan_version, state, verification_out

router = APIRouter(tags=["verification"])


@router.post("/missions/{mission_id}/verify", response_model=VerificationResponse,
             responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}})
def verify_plan(mission_id: str, req: PlanVersionRequest | None = Body(default=None),
                app: AppState = Depends(state)) -> VerificationResponse:
    """Deterministic verification of a plan version (default: the current one) against the
    confirmed contracts: pass/fail per contract, counterexamples, safe and unsafe steps."""
    with app.db.session() as s:
        repo = MissionRepository(s)
        mission = repo.get(mission_id)
        mission.require_confirmed_contracts()
        plan = plan_version(mission, req.plan_version if req else None)
        result = app.orchestrator.verify(mission, plan)
        repo.add_verification(mission_id, plan.version, result)
        repo.save(mission)
        return verification_out(mission_id, plan.version, result)
