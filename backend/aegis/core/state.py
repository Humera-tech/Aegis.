"""State: position, battery, visited checkpoints, status."""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from aegis.core.grid import Position


class StateStatus(str, Enum):
    START = "start"            # initial state, before any action
    MOVING = "moving"          # one cell moved, waypoint not reached yet
    ARRIVED = "arrived"        # waypoint of the current action reached
    INSPECTING = "inspecting"  # inspection performed at the current cell


class DroneConfig(BaseModel):
    """Battery model. One move (one cell) costs `move_cost`, one inspection costs `inspect_cost`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    battery_capacity: float = Field(default=100.0, gt=0)
    initial_battery: float | None = Field(default=None, ge=0, description="Defaults to full capacity.")
    move_cost: float = Field(default=1.0, ge=0)
    inspect_cost: float = Field(default=2.0, ge=0)

    @model_validator(mode="after")
    def _initial_fits(self) -> "DroneConfig":
        if self.initial_battery is not None and self.initial_battery > self.battery_capacity:
            raise ValueError("initial_battery cannot exceed battery_capacity")
        return self

    @property
    def start_battery(self) -> float:
        return self.battery_capacity if self.initial_battery is None else self.initial_battery


class State(BaseModel):
    """The drone's situation at one point of a trace."""

    model_config = ConfigDict(frozen=True)

    index: int = Field(description="Position of this state in the trace (0 = initial state).")
    step: int | None = Field(description="Plan step (action index) that produced this state; None for the initial state.")
    position: Position
    touched: tuple[Position, ...] = Field(
        default=(),
        description="Other cells the straight flight line touched on the way into this state (it passed "
        "exactly through a cell corner). Safety checks treat them like `position`.",
    )
    battery: float
    inspected: tuple[str, ...] = Field(default=(), description="Checkpoints inspected so far, in order.")
    status: StateStatus
    inspecting: str | None = Field(default=None, description="Checkpoint inspected in this very state, if any.")
