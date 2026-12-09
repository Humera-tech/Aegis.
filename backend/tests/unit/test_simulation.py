"""Unit tests: the grid simulator and runtime event / scenario files."""

from __future__ import annotations

import json
import random

import pytest

from aegis.contracts.templates import NoFlyZone, Sequencing, WaypointCoverage
from aegis.core.errors import ScenarioError
from aegis.core.grid import Region
from aegis.core.state import DroneConfig
from aegis.runtime.events import (
    BatteryDrainChange,
    ObstacleAppears,
    Scenario,
    ZoneCloses,
    ZoneOpens,
    apply_event,
    list_scenarios,
    load_scenario,
)
from aegis.runtime.resume import RUNTIME_NO_FLY, runtime_contracts
from aegis.simulation.base import Simulator, World
from aegis.simulation.grid_sim import GridSimulator
from aegis.verifier.trace_builder import build_trace
from tests.helpers import GOOD_PLAN, inspect, move, plan, rtb

EIGHT = plan(inspect("C1", 1, 6), move(4, 6), move(4, 2), move(7, 5), inspect("C2", 6, 6), move(7, 6), move(7, 0), rtb())


def sim_states(grid, p, drone=None, **kw):
    sim = GridSimulator(World(grid=grid), drone, p, **kw)
    return [sim.state, *(r.state for r in sim.run_to_end())]


def fields(s):
    return (s.index, s.step, s.position, s.touched, round(s.battery, 6), s.inspected, s.status, s.inspecting)


# ----------------------------------------------------------------------------- simulator


def test_simulator_is_a_simulator(grid):
    assert isinstance(GridSimulator(World(grid=grid)), Simulator)


@pytest.mark.parametrize("p", [GOOD_PLAN, EIGHT, plan(move(0, 0), inspect("C1", 1, 6), inspect("C1", 1, 6))])
def test_simulator_reproduces_the_verifier_trace_exactly(grid, p):
    """Same movement rules (shared line_sweep): with no events the simulated states ARE the trace."""
    assert [fields(s) for s in sim_states(grid, p)] == [fields(s) for s in build_trace(p, grid)]


def test_simulator_matches_trace_on_random_plans(grid):
    rng = random.Random(3)
    for _ in range(60):
        acts = []
        for _ in range(rng.randint(1, 6)):
            x, y = rng.randrange(grid.width), rng.randrange(grid.height)
            acts.append(rng.choice([move(x, y), inspect("C1", 1, 6), inspect("C2", 6, 6)]))
        p = plan(*acts)
        assert [fields(s) for s in sim_states(grid, p)] == [fields(s) for s in build_trace(p, grid)]


def test_drain_multiplier_scales_every_cost(grid):
    sim = GridSimulator(World(grid=grid, drain_multiplier=1.5), DroneConfig(), GOOD_PLAN)
    sim.run_to_end()
    assert sim.state.battery == 100 - 1.5 * 30  # GOOD_PLAN costs 30 at the nominal rate
    assert World(grid=grid, drain_multiplier=2).drone_model(DroneConfig()).inspect_cost == 4


def test_battery_noise_is_deterministic_by_seed(grid):
    a = [s.battery for s in sim_states(grid, GOOD_PLAN, seed=4, battery_noise=0.1)]
    b = [s.battery for s in sim_states(grid, GOOD_PLAN, seed=4, battery_noise=0.1)]
    c = [s.battery for s in sim_states(grid, GOOD_PLAN, seed=5, battery_noise=0.1)]
    assert a == b and a != c
    assert [s.battery for s in sim_states(grid, GOOD_PLAN, seed=4)] == [s.battery for s in build_trace(GOOD_PLAN, grid)]


def test_load_plan_restarts_the_leg_from_the_current_cell_and_keeps_history(grid):
    sim = GridSimulator(World(grid=grid), plan=GOOD_PLAN)
    for _ in range(10):  # step 0 done (8 ticks), 2 cells into step 1
        sim.tick()
    assert sim.executed == [GOOD_PLAN.actions[0]] and sim.state.position == (3, 6)
    sim.load_plan([move(3, 7), *GOOD_PLAN.actions[1:]])
    rec = sim.tick()
    assert rec.state.position == (3, 7) and rec.step == 1 and rec.completed_step
    assert sim.executed[0] == GOOD_PLAN.actions[0]  # history unchanged
    sim.run_to_end()
    assert sim.done and sim.state.position == (0, 0) and sim.state.inspected == ("C1", "C2")
    with pytest.raises(RuntimeError):
        sim.tick()


def test_inspection_counts_only_on_the_checkpoint_cell(grid):
    sim = GridSimulator(World(grid=grid), plan=plan(inspect("C1", 2, 6)))
    sim.run_to_end()
    assert sim.state.inspected == ()


# ----------------------------------------------------------------------------- events


def test_events_change_the_world(grid):
    w = World(grid=grid)
    w = apply_event(ObstacleAppears(tick=1, cell=(4, 4)), w)
    assert w.grid.is_obstacle((4, 4)) and w.grid.obstacle_at((4, 4)) == "X1_4_4"
    w = apply_event(ZoneCloses(tick=2, zone_id="Z", cells=[(7, 7)]), w)
    assert "Z" in w.grid.zones_at((7, 7))
    w = apply_event(ZoneOpens(tick=3, zone_id="R1"), w)
    assert w.grid.zone_ids == ["Z"] and not w.grid.is_restricted((5, 3))
    w = apply_event(BatteryDrainChange(tick=4, multiplier=1.5), w)
    assert w.drain_multiplier == 1.5


@pytest.mark.parametrize(
    "event",
    [
        ObstacleAppears(tick=1, cell=(1, 6)),            # on checkpoint C1
        ObstacleAppears(tick=1, cell=(0, 0)),            # on the base
        ObstacleAppears(tick=1, cell=(9, 9)),            # off the map
        ZoneCloses(tick=1, zone_id="R1", cells=[(0, 5)]),  # id already used
        ZoneOpens(tick=1, zone_id="NOPE"),
    ],
)
def test_events_that_do_not_fit_the_map_are_rejected(grid, event):
    with pytest.raises(ScenarioError):
        apply_event(event, World(grid=grid))


def test_runtime_contracts_follow_the_world(grid):
    closed = grid.with_restricted_zone(Region(id="Z", cells=[(7, 7)]))
    explicit = runtime_contracts([NoFlyZone(zones=["R1"])], grid, closed)
    assert explicit[0].zones == ["R1", "Z"]
    added = runtime_contracts([WaypointCoverage()], grid, closed)
    assert added[-1].name == RUNTIME_NO_FLY and added[-1].zones == ["Z"]
    opened = runtime_contracts([NoFlyZone(zones=["R1"])], grid, grid.without_restricted_zone("R1"))
    assert opened == []
    skipped = runtime_contracts([WaypointCoverage(), Sequencing(order=["C1", "C2"])], grid, grid, ["C2"])
    assert len(skipped) == 1 and skipped[0].checkpoints == ["C1"] and skipped[0].name == WaypointCoverage().name
    assert runtime_contracts([NoFlyZone()], grid, closed) == [NoFlyZone()]  # all zones, new ones included


# ----------------------------------------------------------------------------- scenario files


def test_six_scenario_files_load():
    names = list_scenarios()
    assert len(names) == 6
    for name in names:
        sc = load_scenario(name)
        assert sc.name == name and sc.events and sc.contracts


def _scenario_dict():
    return json.loads(json.dumps(load_scenario("obstacle_on_route").model_dump(mode="json")))


def test_scenario_unknown_keys_are_rejected(tmp_path):
    for where in ("top", "event", "drone"):
        data = _scenario_dict()
        {"top": data, "event": data["events"][0], "drone": data["drone"]}[where]["surprise"] = 1
        p = tmp_path / f"{where}.json"
        p.write_text(json.dumps(data))
        with pytest.raises(ScenarioError):
            load_scenario(p)


def test_scenario_events_must_fit_the_map(tmp_path):
    data = _scenario_dict()
    data["events"].append({"type": "zone_opens", "tick": 3, "zone_id": "Z9"})
    p = tmp_path / "bad.json"
    p.write_text(json.dumps(data))
    with pytest.raises(ScenarioError, match="Z9"):
        load_scenario(p)
    data["events"] = [{"type": "obstacle_appears", "tick": 0, "cell": [3, 6]}]  # ticks start at 1
    p.write_text(json.dumps(data))
    with pytest.raises(ScenarioError):
        load_scenario(p)


def test_scenario_events_are_sorted_by_tick():
    sc = load_scenario("event_far_from_route")
    shuffled = sc.with_events(list(reversed(sc.events)))
    assert [e.tick for e in shuffled.events] == sorted(e.tick for e in sc.events)
    assert isinstance(shuffled, Scenario) and shuffled.events_at(9)[0].type == "zone_closes"
