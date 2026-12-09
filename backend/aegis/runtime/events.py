"""Mid-mission events and runtime scenarios.

Events (each fires at a trigger tick: once `tick` ticks have been executed, before the drone's
next move, i.e. while the drone is in state number `tick`):

    obstacle_appears      {"type": "obstacle_appears", "tick": 5, "cell": [3, 6]}
    zone_closes           {"type": "zone_closes", "tick": 9, "zone_id": "Z1", "cells": [[7, 2], [7, 3]]}
    zone_opens            {"type": "zone_opens", "tick": 12, "zone_id": "R1"}
    battery_drain_change  {"type": "battery_drain_change", "tick": 9, "multiplier": 1.5}

A scenario (missions/runtime_events/*.json) bundles a map, a drone, the mission's confirmed
contracts, the plan that will be flown, a seed and the events. Unknown keys are rejected, as in the
map files. See docs/runtime.md.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, field_validator

from aegis.contracts.schema import Contract, ContractSet
from aegis.core.errors import MapFormatError, ScenarioError
from aegis.core.grid import Grid, Position, Region, load_map
from aegis.core.plan import Action, Plan, PlanSource
from aegis.core.state import DroneConfig
from aegis.simulation.base import World

SCENARIOS_DIR = Path(__file__).resolve().parents[2] / "missions" / "runtime_events"


class _EventBase(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tick: int = Field(ge=1, description="Fires once this many ticks have been executed (1 = after the first tick).")


class ObstacleAppears(_EventBase):
    type: Literal["obstacle_appears"] = "obstacle_appears"
    cell: Position
    id: str | None = Field(default=None, description="Obstacle id; default 'X<tick>_<x>_<y>'.")

    @property
    def obstacle_id(self) -> str:
        return self.id or f"X{self.tick}_{self.cell[0]}_{self.cell[1]}"

    def apply(self, world: World) -> World:
        region = Region(id=self.obstacle_id, cells=[self.cell])
        return world.model_copy(update={"grid": world.grid.with_obstacle(region)})

    def describe(self) -> str:
        return f"obstacle {self.obstacle_id} appears at ({self.cell[0]},{self.cell[1]})"


class ZoneCloses(_EventBase):
    type: Literal["zone_closes"] = "zone_closes"
    zone_id: str
    cells: list[Position] = Field(min_length=1)

    def apply(self, world: World) -> World:
        region = Region(id=self.zone_id, cells=list(self.cells))
        return world.model_copy(update={"grid": world.grid.with_restricted_zone(region)})

    def describe(self) -> str:
        cells = ", ".join(f"({x},{y})" for x, y in self.cells)
        return f"restricted zone {self.zone_id} closes over {cells}"


class ZoneOpens(_EventBase):
    type: Literal["zone_opens"] = "zone_opens"
    zone_id: str

    def apply(self, world: World) -> World:
        return world.model_copy(update={"grid": world.grid.without_restricted_zone(self.zone_id)})

    def describe(self) -> str:
        return f"restricted zone {self.zone_id} opens (removed)"


class BatteryDrainChange(_EventBase):
    type: Literal["battery_drain_change"] = "battery_drain_change"
    multiplier: float = Field(gt=0, description="New drain multiplier (1.0 = as the drone model assumes).")

    def apply(self, world: World) -> World:
        return world.model_copy(update={"drain_multiplier": self.multiplier})

    def describe(self) -> str:
        return f"battery now drains x{self.multiplier:g} as fast as planned"


RuntimeEvent = Annotated[
    Union[ObstacleAppears, ZoneCloses, ZoneOpens, BatteryDrainChange], Field(discriminator="type")
]


def apply_event(event: RuntimeEvent, world: World) -> World:
    """The world after `event`. Raises ScenarioError if the event does not fit the world (e.g. an
    obstacle on the base or a checkpoint, a zone id that already exists, opening an unknown zone)."""
    try:
        return event.apply(world)
    except (ValueError, ValidationError, MapFormatError) as exc:
        raise ScenarioError(f"event at tick {event.tick} ({event.type}) does not fit the map: {exc}") from exc


class Scenario(BaseModel):
    """One runtime test case: map + drone + confirmed contracts + plan + seed + timed events."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    description: str = ""
    map: str | Grid = Field(description="Map name in missions/maps, or a full map object (inline).")
    drone: DroneConfig = Field(default_factory=DroneConfig)
    contracts: list[Contract]
    plan: list[Action] = Field(min_length=1)
    seed: int = 0
    battery_noise: float = Field(default=0.0, ge=0.0, lt=1.0)
    events: list[RuntimeEvent] = Field(default_factory=list)

    _grid: Grid | None = PrivateAttr(default=None)

    @field_validator("events")
    @classmethod
    def _sorted(cls, events: list) -> list:
        return sorted(events, key=lambda e: e.tick)  # stable: same-tick events keep file order

    def model_post_init(self, __context) -> None:
        ContractSet(contracts=self.contracts)  # unique contract names
        try:
            self._grid = self.map if isinstance(self.map, Grid) else load_map(self.map)
        except (OSError, ValueError) as exc:
            raise ScenarioError(f"scenario {self.name!r}: cannot load map {self.map!r}: {exc}") from exc
        world = self.initial_world()
        for event in self.events:  # every event must fit the world as it will be when it fires
            world = apply_event(event, world)

    @property
    def map_name(self) -> str:
        return self.map if isinstance(self.map, str) else self.map.name

    @property
    def grid(self) -> Grid:
        assert self._grid is not None
        return self._grid

    def initial_world(self) -> World:
        return World(grid=self.grid)

    def to_plan(self) -> Plan:
        return Plan(actions=list(self.plan), source=PlanSource.MANUAL)

    def events_at(self, tick: int) -> list[RuntimeEvent]:
        return [e for e in self.events if e.tick == tick]

    def with_events(self, events: list) -> "Scenario":
        """A copy with different events (re-validated)."""
        data = self.model_dump(mode="json")
        data["events"] = [e if isinstance(e, dict) else e.model_dump(mode="json") for e in events]
        return Scenario.model_validate(data)


def load_scenario(name_or_path: str | Path, directory: Path | None = None) -> Scenario:
    """Load a scenario by path, or by name from `directory` (default missions/runtime_events)."""
    p = Path(name_or_path)
    if not p.exists():
        p = (directory or SCENARIOS_DIR) / (p.name if p.suffix == ".json" else f"{p.name}.json")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ScenarioError(f"cannot read scenario {p}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ScenarioError(f"{p}: invalid JSON: {exc}") from exc
    try:
        return Scenario.model_validate(data)
    except ValidationError as exc:
        raise ScenarioError(f"{p}: invalid scenario: {exc}") from exc


def list_scenarios(directory: Path | None = None) -> list[str]:
    return sorted(p.stem for p in (directory or SCENARIOS_DIR).glob("*.json"))
