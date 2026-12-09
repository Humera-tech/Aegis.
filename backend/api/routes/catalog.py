"""Health, maps and runtime scenarios (read-only)."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from aegis.runtime.events import list_scenarios, load_scenario
from api.schemas import ErrorResponse, HealthResponse, MapResponse, MapSummary, ScenarioSummary
from api.services import AppState, get_map, map_ids, state

router = APIRouter(tags=["catalog"])
VERSION = "0.6.0"


@router.get("/health", response_model=HealthResponse)
def health(app: AppState = Depends(state)) -> HealthResponse:
    """Liveness plus which LLM is configured. In fake mode no LLM server is needed."""
    llm = app.settings.llm
    try:
        available = app.orchestrator.provider.is_available()
    except Exception:  # a misconfigured provider must not break /health
        available = False
    return HealthResponse(version=VERSION, llm_provider=llm.provider, fake_mode=app.settings.fake_mode,
                          llm_available=available, database=app.db.url.split(":", 1)[0])


@router.get("/maps", response_model=list[MapSummary])
def list_maps() -> list[MapSummary]:
    out = []
    for mid in map_ids():
        g = get_map(mid)
        out.append(MapSummary(id=mid, name=g.name, description=g.description or "", width=g.width, height=g.height,
                              checkpoints=g.checkpoint_ids, zones=g.zone_ids))
    return out


@router.get("/maps/{map_id}", response_model=MapResponse, responses={404: {"model": ErrorResponse}})
def get_one_map(map_id: str) -> MapResponse:
    return MapResponse(id=map_id, map=get_map(map_id))


@router.get("/scenarios", response_model=list[ScenarioSummary])
def scenarios() -> list[ScenarioSummary]:
    """Runtime event files (missions/runtime_events). Pass an id as scenario_id to POST /missions/{id}/execute."""
    out = []
    for sid in list_scenarios():
        s = load_scenario(sid)
        out.append(ScenarioSummary(id=sid, name=s.name, description=s.description, map_id=s.map_name, seed=s.seed,
                                   events=s.events))
    return out
