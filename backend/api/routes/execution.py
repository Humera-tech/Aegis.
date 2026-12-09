"""Start a mission run in the simulator (watch it on WS /ws/runs/{run_id})."""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends

from aegis.core.mission import MissionStatus
from api.db.repositories import MissionRepository, RunRepository
from api.errors import ApiError
from api.schemas import ErrorResponse, ExecuteRequest, ExecuteResponse
from api.services import AppState, get_scenario, state

router = APIRouter(tags=["execution"])


@router.post("/missions/{mission_id}/execute", response_model=ExecuteResponse, status_code=202,
             responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}, 422: {"model": ErrorResponse}})
def execute(mission_id: str, req: ExecuteRequest | None = Body(default=None),
            app: AppState = Depends(state)) -> ExecuteResponse:
    """Fly the current plan in the simulator with the runtime monitor, in the background.

    Needs confirmed contracts and a current plan that passes verification (409 otherwise). With
    scenario_id, that scenario's events fire during the flight; the mission's own map, contracts,
    drone and plan are used. Returns at once with run_id: connect to websocket_url to watch, then
    GET /runs/{run_id} for the result."""
    req = req or ExecuteRequest()
    sim = app.settings.simulator
    scenario = get_scenario(req.scenario_id) if req.scenario_id else None
    delay = sim.default_tick_delay_ms if req.tick_delay_ms is None else req.tick_delay_ms
    if delay > sim.max_tick_delay_ms:
        raise ApiError(422, "invalid_input", f"tick_delay_ms must be at most {sim.max_tick_delay_ms}",
                       {"max_tick_delay_ms": sim.max_tick_delay_ms})
    seed = req.seed if req.seed is not None else (scenario.seed if scenario else sim.default_seed)

    run_id = app.runs.new_id()
    with app.db.session() as s:
        repo = MissionRepository(s)
        mission = repo.get(mission_id)
        app.orchestrator.require_ready(mission)  # 409: unconfirmed / changed contracts, no or unsafe plan
        if scenario is not None and scenario.map_name != mission.map_name:
            raise ApiError(422, "invalid_input",
                           f"scenario {scenario.name!r} is for map {scenario.map_name!r}, but this mission uses {mission.map_name!r}",
                           {"scenario_map": scenario.map_name, "mission_map": mission.map_name})
        mission.status = MissionStatus.EXECUTING
        repo.save(mission)
        RunRepository(s).create(run_id, mission_id, req.scenario_id, seed, delay)
    app.runs.start(run_id, mission_id, scenario, seed, delay)
    return ExecuteResponse(run_id=run_id, mission_id=mission_id, status="running", scenario_id=req.scenario_id,
                           seed=seed, tick_delay_ms=delay, websocket_url=f"/ws/runs/{run_id}")
