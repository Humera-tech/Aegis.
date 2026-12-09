"""Simulator interface.

A simulator holds the TRUE world (the map as it really is right now, and how fast the battery
really drains) and executes a plan one tick at a time. The runtime monitor never reads the true
world directly; it keeps its own world model, updated from the events it observes. Any simulator
that implements `Simulator` can be plugged into the runtime (runtime/monitor.py) unchanged.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Sequence

from pydantic import BaseModel, ConfigDict, Field

from aegis.core.grid import Grid, Position
from aegis.core.plan import Action
from aegis.core.state import DroneConfig, State


class World(BaseModel):
    """The world at one moment: the map plus the battery drain multiplier.

    `drain_multiplier` scales every battery cost (moves and inspections) relative to what the
    drone model (DroneConfig) assumes: 1.0 = as planned, 1.5 = 50% faster drain.
    """

    model_config = ConfigDict(frozen=True)

    grid: Grid
    drain_multiplier: float = Field(default=1.0, gt=0)

    def drone_model(self, drone: DroneConfig) -> DroneConfig:
        """The drone model with costs scaled by the current drain multiplier."""
        if self.drain_multiplier == 1.0:
            return drone
        return drone.model_copy(
            update={
                "move_cost": drone.move_cost * self.drain_multiplier,
                "inspect_cost": drone.inspect_cost * self.drain_multiplier,
            }
        )


class TickRecord(BaseModel):
    """What happened in one tick: the action being executed and the state it produced."""

    model_config = ConfigDict(frozen=True)

    tick: int = Field(description="1-based; the state after this tick is state number `tick` of the run.")
    step: int = Field(description="Index of the action in the as-flown plan (executed + remaining).")
    action: Action
    state: State
    completed_step: bool = Field(description="This tick finished the action.")


from aegis.verifier.trace_builder import HeadProgress  # noqa: E402


class Simulator(ABC):
    """Executes a plan step by step. One tick = one cell flown, one inspection, or one
    zero-length arrival (the same states the verifier's trace builder produces)."""

    @property
    @abstractmethod
    def world(self) -> World: ...

    @property
    @abstractmethod
    def state(self) -> State:
        """The drone's current state. Its `index` is the number of ticks executed so far."""

    @property
    @abstractmethod
    def tick_count(self) -> int: ...

    @property
    @abstractmethod
    def executed(self) -> list[Action]:
        """Actions fully completed, in order. History: never changed by later plan changes."""

    @property
    @abstractmethod
    def remaining(self) -> list[Action]:
        """Actions not completed yet; the first one may be in progress."""

    @property
    def done(self) -> bool:
        return not self.remaining

    @property
    def history(self) -> list[TickRecord]:
        return []

    @property
    def head_progress(self) -> "HeadProgress | None":
        """How far the drone is through the first remaining action (None: not started / nothing left).
        The runtime monitor passes this to the verifier, so it checks the leg the drone is really on."""
        return None

    @abstractmethod
    def load_plan(self, actions: Sequence[Action]) -> None:
        """Replace the remaining actions (after a repair). The first one is flown in a straight line
        from the drone's current cell; a re-verification of the new plan from here (no head
        progress) checks exactly that line."""

    @abstractmethod
    def set_world(self, world: World) -> None:
        """Change the true world (applied by runtime events)."""

    @abstractmethod
    def tick(self) -> TickRecord:
        """Execute one tick. Raises RuntimeError if there is nothing left to execute."""

    def position(self) -> Position:
        return self.state.position
