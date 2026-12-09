"""Contract types: NoFlyZone, ObstacleAvoidance, BatteryReserve, WaypointCoverage, Sequencing, ReturnToBase."""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ContractType(str, Enum):
    NO_FLY_ZONE = "no_fly_zone"
    OBSTACLE_AVOIDANCE = "obstacle_avoidance"
    BATTERY_RESERVE = "battery_reserve"
    WAYPOINT_COVERAGE = "waypoint_coverage"
    SEQUENCING = "sequencing"
    RETURN_TO_BASE = "return_to_base"


class ContractBase(BaseModel):
    """Fields shared by every contract. `name` is filled in automatically when omitted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = ""
    description: str | None = None

    def default_name(self) -> str:  # overridden by each template
        raise NotImplementedError

    def summary(self) -> str:
        """One-line natural-language statement of the rule."""
        raise NotImplementedError

    @model_validator(mode="after")
    def _fill_name(self) -> "ContractBase":
        if not self.name:
            object.__setattr__(self, "name", self.default_name())
        return self


class NoFlyZone(ContractBase):
    """Never enter the listed restricted zones (all zones on the map when `zones` is omitted)."""

    type: Literal[ContractType.NO_FLY_ZONE] = ContractType.NO_FLY_ZONE
    zones: list[str] | None = None

    def default_name(self) -> str:
        return "no_fly_zone" if self.zones is None else f"no_fly_zone({','.join(self.zones)})"

    def summary(self) -> str:
        which = "any restricted zone" if self.zones is None else "restricted zone(s) " + ", ".join(self.zones)
        return f"The drone never enters {which}."


class ObstacleAvoidance(ContractBase):
    """Never enter an obstacle cell and never leave the map."""

    type: Literal[ContractType.OBSTACLE_AVOIDANCE] = ContractType.OBSTACLE_AVOIDANCE

    def default_name(self) -> str:
        return "obstacle_avoidance"

    def summary(self) -> str:
        return "The drone never enters an obstacle cell or leaves the map."


class BatteryReserve(ContractBase):
    """Battery never drops below `min_percent` of capacity.

    With `require_return` (default), the drone must also always be able to fly back to base
    along a safe path and still land with at least the reserve.
    """

    type: Literal[ContractType.BATTERY_RESERVE] = ContractType.BATTERY_RESERVE
    min_percent: float = Field(default=20.0, ge=0, le=100)
    require_return: bool = True

    def default_name(self) -> str:
        return f"battery_reserve({self.min_percent:g}%)"

    def summary(self) -> str:
        base = f"Battery always stays at or above {self.min_percent:g}% of capacity"
        return base + (", including the cost of flying back to base." if self.require_return else ".")


class WaypointCoverage(ContractBase):
    """Every listed checkpoint is inspected at some point (all checkpoints when omitted)."""

    type: Literal[ContractType.WAYPOINT_COVERAGE] = ContractType.WAYPOINT_COVERAGE
    checkpoints: list[str] | None = None

    def default_name(self) -> str:
        return "coverage" if self.checkpoints is None else f"coverage({','.join(self.checkpoints)})"

    def summary(self) -> str:
        which = "every checkpoint" if self.checkpoints is None else "checkpoints " + ", ".join(self.checkpoints)
        return f"The drone inspects {which}."


class Sequencing(ContractBase):
    """Checkpoints must be inspected in the given order: order[i] before order[i+1].

    This is a precedence rule only; it does not require the checkpoints to be inspected at all
    (combine it with WaypointCoverage for that).
    """

    type: Literal[ContractType.SEQUENCING] = ContractType.SEQUENCING
    order: list[str] = Field(min_length=2)

    @model_validator(mode="after")
    def _distinct(self) -> "Sequencing":
        if len(set(self.order)) != len(self.order):
            raise ValueError("sequencing 'order' must not repeat a checkpoint")
        return self

    def default_name(self) -> str:
        return "sequence(" + "<".join(self.order) + ")"

    def summary(self) -> str:
        return "Checkpoints are inspected in the order " + " -> ".join(self.order) + "."


class ReturnToBase(ContractBase):
    """The plan ends with the drone at base."""

    type: Literal[ContractType.RETURN_TO_BASE] = ContractType.RETURN_TO_BASE

    def default_name(self) -> str:
        return "return_to_base"

    def summary(self) -> str:
        return "The drone ends the mission at base."


ALL_TEMPLATES = (NoFlyZone, ObstacleAvoidance, BatteryReserve, WaypointCoverage, Sequencing, ReturnToBase)
