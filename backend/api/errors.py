"""One error format for every endpoint: {"error": code, "message": ..., "details": ...}.

    404  mission_not_found | map_not_found | scenario_not_found | run_not_found | plan_not_found | not_found
    409  contracts_not_confirmed | contracts_changed | plan_not_ready
    422  invalid_request (body / query / path did not validate) | invalid_input (well-formed but not usable)
    502  llm_failed (details.attempts = every LLM attempt) | llm_unavailable
    500  internal_error
"""

from __future__ import annotations

import logging
import re
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from aegis.core.errors import (
    AegisError,
    ConfigError,
    ContractError,
    LLMError,
    LLMOutputError,
    LLMUnavailableError,
    MapFormatError,
    PlanNotReadyError,
    PlanValidationError,
    ScenarioError,
    UnconfirmedContractsError,
)

log = logging.getLogger("aegis.api")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details


def not_found(kind: str, ident: str) -> ApiError:
    return ApiError(404, f"{kind}_not_found", f"no {kind.replace('_', ' ')} with id {ident!r}", {"id": ident})


def error_body(code: str, message: str, details: Any = None) -> dict:
    return {"error": code, "message": message, "details": jsonable_encoder(details)}


def _response(status: int, code: str, message: str, details: Any = None) -> JSONResponse:
    return JSONResponse(status_code=status, content=error_body(code, message, details))


def llm_attempts(exc: BaseException) -> list[dict]:
    """The attempt history of an LLMOutputError, without the (long) prompts."""
    out = []
    for a in getattr(exc, "attempts", []) or []:
        data = a.model_dump(mode="json") if hasattr(a, "model_dump") else dict(a)
        data.pop("user_prompt", None)
        out.append(data)
    return out


def to_api_error(exc: Exception) -> ApiError:
    """Map a core AEGIS exception to its HTTP status and error code."""
    msg = str(exc)
    if isinstance(exc, ApiError):
        return exc
    if isinstance(exc, UnconfirmedContractsError):
        code = "contracts_changed" if "changed after" in msg else "contracts_not_confirmed"
        m = re.match(r"mission (\w+): ", msg)
        where = f"POST /missions/{m.group(1)}/contracts/confirm" if m else "POST /missions/{id}/contracts/confirm"
        msg = (msg.replace("call mission.confirm_contracts() first", f"confirm them with {where}")
                  .replace("(mission.confirm_contracts())", f"with {where}"))
        return ApiError(409, code, msg, {"confirm_with": where})
    if isinstance(exc, PlanNotReadyError):
        return ApiError(409, "plan_not_ready", msg)
    if isinstance(exc, LLMOutputError):
        return ApiError(502, "llm_failed", msg, {"attempts": llm_attempts(exc)})
    if isinstance(exc, LLMUnavailableError):
        return ApiError(502, "llm_unavailable", msg)
    if isinstance(exc, LLMError):
        return ApiError(502, "llm_failed", msg, {"attempts": llm_attempts(exc)})
    if isinstance(exc, (ContractError, ScenarioError, MapFormatError, PlanValidationError)):
        return ApiError(422, "invalid_input", msg)
    if isinstance(exc, ConfigError):
        return ApiError(500, "config_error", msg)
    if isinstance(exc, AegisError):
        return ApiError(422, "invalid_input", msg)
    return ApiError(500, "internal_error", "unexpected server error", {"type": type(exc).__name__})


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api(_: Request, exc: ApiError):
        return _response(exc.status, exc.code, exc.message, exc.details)

    @app.exception_handler(AegisError)
    async def _aegis(_: Request, exc: AegisError):
        e = to_api_error(exc)
        return _response(e.status, e.code, e.message, e.details)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError):
        errors = [{k: v for k, v in e.items() if k in ("loc", "msg", "type")} for e in exc.errors()]
        return _response(422, "invalid_request", "the request did not validate", {"errors": errors})

    @app.exception_handler(ValidationError)
    async def _model(_: Request, exc: ValidationError):  # e.g. duplicate contract names
        errors = [{k: v for k, v in e.items() if k in ("loc", "msg", "type")} for e in exc.errors()]
        return _response(422, "invalid_input", exc.errors()[0]["msg"] if exc.errors() else str(exc), {"errors": errors})

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException):
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
        return _response(exc.status_code, code, str(exc.detail))

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, exc: Exception):
        log.exception("unhandled error")
        return _response(500, "internal_error", "unexpected server error", {"type": type(exc).__name__})
