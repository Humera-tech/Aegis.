"""Plan and Action models (actions carry explicit waypoints)."""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from aegis.core.grid import Position


class ActionType(str, Enum):
    MOVE = "move"                      # fly to `waypoint`
    INSPECT = "inspect"                # fly to `waypoint`, then inspect checkpoint `target` there
    RETURN_TO_BASE = "return_to_base"  # fly to `waypoint`, which must be the base cell


class Action(BaseModel):
    """One plan step. Every action names an explicit waypoint: the drone flies there in a straight
    line (see verifier/trace_builder.py), then performs the action."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: ActionType
    waypoint: Position
    target: str | None = Field(default=None, description="Checkpoint id; required for inspect.")

    @model_validator(mode="after")
    def _target_matches_type(self) -> "Action":
        if self.type == ActionType.INSPECT and not self.target:
            raise ValueError("an inspect action needs a 'target' checkpoint id")
        if self.type != ActionType.INSPECT and self.target is not None:
            raise ValueError(f"a {self.type.value} action must not have a 'target'")
        return self

    def describe(self) -> str:
        wp = f"({self.waypoint[0]},{self.waypoint[1]})"
        if self.type == ActionType.INSPECT:
            return f"inspect {self.target} at {wp}"
        if self.type == ActionType.RETURN_TO_BASE:
            return f"return to base at {wp}"
        return f"move to {wp}"


class PlanSource(str, Enum):
    LLM = "llm"
    REPAIR = "repair"
    MANUAL = "manual"


class Plan(BaseModel):
    """An ordered list of actions. Step i of the plan is `actions[i]` (0-based)."""

    model_config = ConfigDict(frozen=True)

    actions: list[Action] = Field(default_factory=list)
    version: int = 0
    source: PlanSource = PlanSource.MANUAL
    parent_version: int | None = None

    def __len__(self) -> int:
        return len(self.actions)

    @property
    def waypoints(self) -> list[Position]:
        return [a.waypoint for a in self.actions]

    def with_actions(self, actions: list[Action], **changes) -> "Plan":
        return self.model_copy(update={"actions": list(actions), **changes})
