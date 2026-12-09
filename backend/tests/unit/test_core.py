"""Unit tests: core models (grid + map format, plan, state, trace, mission)."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from aegis.contracts.templates import NoFlyZone
from aegis.core.errors import MapFormatError
from aegis.core.grid import INF, MAPS_DIR, CellType, Grid, Region, load_map
from aegis.core.mission import Mission, MissionStatus
from aegis.core.plan import Action, ActionType, Plan, PlanSource
from aegis.core.state import DroneConfig, State, StateStatus
from aegis.core.trace import ExecutionTrace

MINIMAL = {"width": 4, "height": 3, "base": [0, 0]}


# ----------------------------------------------------------------------------- maps


@pytest.mark.parametrize("path", sorted(MAPS_DIR.glob("*.json")), ids=lambda p: p.stem)
def test_every_sample_map_loads(path):
    g = Grid.from_json_file(path)
    assert g.name == path.stem
    assert g.cell_type(g.base) == CellType.BASE
    for cp in g.checkpoints:  # every checkpoint can be reached from base
        assert g.return_distance(cp.pos) < INF


def test_there_are_at_least_three_sample_maps():
    assert len(list(MAPS_DIR.glob("*.json"))) >= 3


def test_load_map_by_name_with_or_without_extension():
    assert load_map("small_field") == load_map("small_field.json")


def test_cell_types(grid):
    assert grid.cell_type((0, 0)) == CellType.BASE
    assert grid.cell_type((2, 2)) == CellType.OBSTACLE
    assert grid.cell_type((6, 4)) == CellType.RESTRICTED
    assert grid.cell_type((1, 6)) == CellType.CHECKPOINT
    assert grid.cell_type((4, 4)) == CellType.FREE
    assert grid.cell_type((8, 0)) == CellType.OUT_OF_BOUNDS
    assert grid.cell_type((-1, 3)) == CellType.OUT_OF_BOUNDS


def test_lookups(grid):
    assert grid.obstacle_at((3, 3)) == "O1"
    assert grid.zones_at((5, 3)) == ("R1",)
    assert grid.zones_at((0, 0)) == ()
    assert grid.checkpoint_at((6, 6)) == "C2"
    assert grid.checkpoint("C1").pos == (1, 6)
    assert grid.checkpoint("nope") is None
    assert grid.zone_ids == ["R1"] and grid.checkpoint_ids == ["C1", "C2"]
    assert grid.start_position == grid.base


def test_neighbors_are_4_connected_and_in_bounds(grid):
    assert sorted(grid.neighbors((0, 0))) == [(0, 1), (1, 0)]
    assert len(grid.neighbors((4, 4))) == 4


def test_region_rect_and_cells():
    assert Region(id="A", rect=(1, 1, 2, 2)).cell_set() == {(1, 1), (1, 2), (2, 1), (2, 2)}
    assert Region(id="B", cells=[(0, 0), (3, 3)]).cell_set() == {(0, 0), (3, 3)}


@pytest.mark.parametrize(
    "region",
    [
        {"id": "A"},                                        # no shape
        {"id": "A", "rect": [0, 0, 1, 1], "cells": [[0, 0]]},  # both shapes
        {"id": "A", "rect": [2, 0, 1, 1]},                  # x_min > x_max
        {"id": "A", "cells": []},
    ],
)
def test_bad_regions_are_rejected(region):
    with pytest.raises(ValidationError):
        Region.model_validate(region)


@pytest.mark.parametrize(
    "extra, message",
    [
        ({"base": [4, 0]}, "outside"),
        ({"obstacles": [{"id": "O", "cells": [[0, 0]]}]}, "inside obstacle"),
        ({"obstacles": [{"id": "O", "rect": [3, 0, 4, 0]}]}, "outside"),
        ({"checkpoints": [{"id": "C", "pos": [1, 1]}], "restricted_zones": [{"id": "C", "cells": [[2, 2]]}]}, "duplicate id"),
        ({"checkpoints": [{"id": "C", "pos": [1, 1]}, {"id": "D", "pos": [1, 1]}]}, "share the same cell"),
        ({"obstacle": []}, "Extra inputs"),  # typo in a key is an error, not silently ignored
    ],
)
def test_invalid_maps_raise_map_format_error(extra, message):
    with pytest.raises(MapFormatError, match=message):
        Grid.from_dict({**MINIMAL, **extra})


def test_missing_and_malformed_map_files(tmp_path):
    with pytest.raises(MapFormatError, match="not found"):
        Grid.from_json_file(tmp_path / "nope.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(MapFormatError, match="not valid JSON"):
        Grid.from_json_file(bad)


def test_map_round_trips_through_json(grid):
    again = Grid.from_dict(json.loads(grid.model_dump_json()))
    assert again == grid
    assert again.cell_type((2, 3)) == CellType.OBSTACLE


def test_return_distance_avoids_obstacles_and_zones(grid):
    assert grid.return_distance((0, 0)) == 0
    assert grid.return_distance((6, 6)) == 12
    # (4,3) sits between the obstacle and the zone; Manhattan distance is 7 and a safe path exists.
    assert grid.return_distance((4, 3)) == 7
    # Inside the zone: falls back to the obstacle-free distance instead of "unreachable".
    assert grid.return_distance((5, 3)) == 8
    assert grid.return_distance((2, 2)) == INF   # obstacle
    assert grid.return_distance((9, 9)) == INF   # off the map


def test_walled_off_cell_cannot_return():
    g = Grid.from_dict({**MINIMAL, "obstacles": [{"id": "W", "cells": [[2, 0], [2, 1], [2, 2]]}]})
    assert g.return_distance((3, 1)) == INF
    assert g.return_distance((1, 2)) == 3


def test_with_obstacle_and_zone_return_new_grids(grid):
    g2 = grid.with_obstacle(Region(id="NEW", cells=[(4, 4)]))
    assert g2.is_obstacle((4, 4)) and not grid.is_obstacle((4, 4))
    g3 = grid.with_restricted_zone(Region(id="R2", rect=(0, 5, 1, 5)))
    assert g3.zones_at((1, 5)) == ("R2",) and grid.zones_at((1, 5)) == ()
    with pytest.raises(MapFormatError):
        grid.with_obstacle(Region(id="BAD", cells=[(0, 0)]))  # on the base


def test_render_shows_layout(grid):
    rows = grid.render(path=[(1, 0), (2, 2)]).splitlines()
    assert rows[0] == "B*......"
    assert rows[2] == "..!#...."
    assert rows[3][5] == "R" and rows[6][1] == "C"


# ----------------------------------------------------------------------------- plan / state / trace


def test_action_validation():
    with pytest.raises(ValidationError, match="needs a 'target'"):
        Action(type=ActionType.INSPECT, waypoint=(1, 1))
    with pytest.raises(ValidationError, match="must not have a 'target'"):
        Action(type=ActionType.MOVE, waypoint=(1, 1), target="C1")
    with pytest.raises(ValidationError):
        Action(type="fly", waypoint=(1, 1))


def test_plan_parses_from_json_like_llm_output():
    p = Plan.model_validate(
        {"actions": [{"type": "inspect", "waypoint": [1, 6], "target": "C1"}, {"type": "return_to_base", "waypoint": [0, 0]}]}
    )
    assert p.waypoints == [(1, 6), (0, 0)]
    assert p.actions[0].describe() == "inspect C1 at (1,6)"
    assert len(p) == 2 and p.source == PlanSource.MANUAL


def test_drone_config():
    assert DroneConfig().start_battery == 100
    assert DroneConfig(battery_capacity=50, initial_battery=20).start_battery == 20
    with pytest.raises(ValidationError):
        DroneConfig(battery_capacity=10, initial_battery=20)


def _state(i, step=None):
    return State(index=i, step=step, position=(0, i), battery=10, status=StateStatus.MOVING)


def test_trace_requires_states_in_order():
    t = ExecutionTrace(states=[_state(0), _state(1, 0), _state(2, 0), _state(3, 1)])
    assert len(t) == 4 and t.final.index == 3
    assert [s.index for s in t.states_for_step(0)] == [1, 2]
    assert t.positions[:2] == [(0, 0), (0, 1)] and len(t.prefix(1)) == 2
    with pytest.raises(ValidationError):
        ExecutionTrace(states=[])
    with pytest.raises(ValidationError):
        ExecutionTrace(states=[_state(0), _state(2)])


# ----------------------------------------------------------------------------- mission


def test_mission_versions_and_status(grid):
    m = Mission(instruction="Inspect C1 and C2, then come home.", grid=grid, contracts=[NoFlyZone()])
    assert m.status == MissionStatus.DRAFT and m.current_plan is None
    m.confirm_contracts()
    assert m.status == MissionStatus.CONTRACTS_CONFIRMED
    v1 = m.add_plan(Plan(actions=[Action(type="move", waypoint=(1, 0))], source=PlanSource.LLM))
    v2 = m.add_plan(Plan(actions=[Action(type="move", waypoint=(2, 0))], source=PlanSource.REPAIR))
    assert (v1.version, v1.parent_version) == (1, None)
    assert (v2.version, v2.parent_version) == (2, 1)
    assert m.current_plan == v2 and m.status == MissionStatus.PLANNED


def test_mission_round_trips_through_json(grid):
    m = Mission(instruction="x", grid=grid, contracts=[NoFlyZone(zones=["R1"])])
    again = Mission.model_validate_json(m.model_dump_json())
    assert again.contracts[0].name == "no_fly_zone(R1)" and again.grid == grid
