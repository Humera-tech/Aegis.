"""FastAPI app entry point.

Run (from backend/, venv active):
    uvicorn api.main:app --reload
Docs: http://127.0.0.1:8000/docs   OpenAPI JSON: http://127.0.0.1:8000/openapi.json
Export the spec to docs/openapi.json:
    python -m api.main --export-openapi
"""

from __future__ import annotations

import argparse
import json
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from pydantic.json_schema import models_json_schema

from aegis.llm.client import BACKEND_DIR, LLMProvider
from aegis.pipeline.config import Settings, load_settings
from aegis.pipeline.orchestrator import Orchestrator
from api.db.database import Database
from api.errors import install_error_handlers
from api.routes import catalog, execution, missions, plans, repair, results, verification
from api.schemas import WS_MESSAGE_MODELS
from api.services import AppState
from api.websocket import RunManager
from api.websocket import router as ws_router

TITLE = "AEGIS API"
DESCRIPTION = """\
LLM-proposed drone mission plans, checked by a deterministic LTLf verifier, repaired locally,
and monitored at runtime. The LLM proposes; deterministic code decides.

Every error has the shape `{"error": code, "message": ..., "details": ...}`
(404 unknown id, 409 unconfirmed/changed contracts or plan not ready, 422 bad input, 502 LLM failure).

Live runs stream over the WebSocket `/ws/runs/{run_id}`; its messages are the `WS*` schemas below
(`WSMessage` is their union, discriminated by `type`). See docs/api.md.
"""
OPENAPI_PATH = BACKEND_DIR / "docs" / "openapi.json"


def create_app(settings: Settings | None = None, provider: LLMProvider | None = None) -> FastAPI:
    """Build the app. Tests pass their own settings (temporary database, fake LLM) and provider."""
    settings = settings or load_settings()
    db = Database(settings.api.database_url)
    orchestrator = Orchestrator(settings, provider)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.create_tables()
        yield
        db.dispose()

    from api.routes.catalog import VERSION

    app = FastAPI(title=TITLE, version=VERSION, description=DESCRIPTION, lifespan=lifespan)
    app.state.aegis = AppState(settings=settings, db=db, orchestrator=orchestrator, runs=RunManager(db, orchestrator))
    app.add_middleware(CORSMiddleware, allow_origins=settings.api.cors_origins, allow_credentials=True,
                       allow_methods=["*"], allow_headers=["*"])
    install_error_handlers(app)
    for module in (catalog, missions, plans, verification, repair, execution, results):
        app.include_router(module.router)
    app.include_router(ws_router)
    app.openapi = lambda: _openapi(app)  # type: ignore[method-assign]
    return app


def _openapi(app: FastAPI) -> dict:
    """The generated spec, plus the WebSocket message schemas (not part of FastAPI's REST spec)."""
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(title=app.title, version=app.version, description=app.description, routes=app.routes)
    components = schema.setdefault("components", {}).setdefault("schemas", {})
    _, defs = models_json_schema([(m, "serialization") for m in WS_MESSAGE_MODELS],
                                 ref_template="#/components/schemas/{model}")
    for name, definition in defs.get("$defs", {}).items():
        components.setdefault(name, definition)
    components["WSMessage"] = {
        "description": "Any message on WS /ws/runs/{run_id}. The last one is always WSOutcome.",
        "oneOf": [{"$ref": f"#/components/schemas/{m.__name__}"} for m in WS_MESSAGE_MODELS],
        "discriminator": {"propertyName": "type", "mapping": {
            m.model_fields["type"].default: f"#/components/schemas/{m.__name__}" for m in WS_MESSAGE_MODELS}},
    }
    app.openapi_schema = schema
    return schema


def export_openapi(path: Path = OPENAPI_PATH, app: FastAPI | None = None) -> Path:
    spec = (app or create_app(Settings())).openapi()
    path.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    return path


app = create_app()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="AEGIS API utilities")
    parser.add_argument("--export-openapi", nargs="?", const=str(OPENAPI_PATH), metavar="PATH",
                        help="write the OpenAPI spec (default docs/openapi.json)")
    args = parser.parse_args()
    if args.export_openapi:
        print(f"wrote {export_openapi(Path(args.export_openapi))}")
    else:
        parser.print_help()
