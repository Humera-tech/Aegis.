"""Pydantic schema validation of LLM plan output."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from aegis.core.plan import Action, Plan, PlanSource
from aegis.llm.structured import OutputRejected, extract_json, format_validation_error


class PlanOutput(BaseModel):
    """The exact JSON object the planner LLM must return.

    {"actions": [{"type": "move" | "inspect" | "return_to_base", "waypoint": [x, y], "target": "C1"}],
     "notes": "optional free text"}

    This checks FORMAT only (JSON shape, field names, types, inspect has a target). It does not
    check whether waypoints are on the map or safe: that is the verifier's job.
    """

    model_config = ConfigDict(extra="forbid")

    actions: list[Action] = Field(min_length=1)
    notes: str | None = Field(default=None, description="Optional reasoning; ignored by AEGIS.")


def plan_output_json_schema() -> dict[str, Any]:
    """JSON schema handed to providers that support constrained (structured) output."""
    return PlanOutput.model_json_schema()


def parse_plan_output(text: str) -> Plan:
    """LLM reply text -> Plan(source=llm). Raises OutputRejected("json" | "schema", reason)."""
    data = extract_json(text)
    if isinstance(data, list):
        raise OutputRejected("schema", 'expected a JSON object {"actions": [...]}, got a bare list')
    try:
        out = PlanOutput.model_validate(data)
    except ValidationError as exc:
        raise OutputRejected("schema", "the JSON does not match the plan format:\n" + format_validation_error(exc))
    return Plan(actions=out.actions, source=PlanSource.LLM)
