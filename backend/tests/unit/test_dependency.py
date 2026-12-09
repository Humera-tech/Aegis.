"""Unit tests: repair region and locked steps."""

from __future__ import annotations

import pytest

from aegis.contracts.templates import (
    BatteryReserve,
    NoFlyZone,
    ObstacleAvoidance,
    ReturnToBase,
    Sequencing,
    WaypointCoverage,
)
from aegis.core.errors import RepairWindowError
from aegis.core.grid import Grid
from aegis.core.state import DroneConfig
from aegis.repair.dependency import analyze
from aegis.repair.router import LLM, SEARCH, next_violation, repair_method
from aegis.verifier.propositions import SafetyRules
from aegis.verifier.verifier import verify
from tests.helpers import inspect, move, plan, rtb


def window_for(grid, p, contracts, drone=None, widen=0, pick=None):
    drone = drone or DroneConfig()
    result = verify(p, grid, contracts, drone)
    v = pick(result) if pick else next_violation(result)
    return v, analyze(p, result, v, grid, contracts, SafetyRules(grid, drone, contracts), widen=widen)


# R1 is crossed by step 3 only.
EIGHT = plan(inspect("C1", 1, 6), move(4, 6), move(4, 2), move(7, 5), inspect("C2", 6, 6), move(7, 6), move(7, 0), rtb())


def test_zone_violation_window_is_the_bad_move(grid):
    v, w = window_for(grid, EIGHT, [NoFlyZone()])
    assert repair_method(v) == SEARCH
    assert (w.start, w.end, w.unlocked) == (3, 4, [3])
    assert w.locked == [0, 1, 2, 4, 5, 6, 7]
    assert w.from_position == (4, 2) and w.required == [move(7, 5)] and w.continues_with == 4
    assert "starts where step 2 ended, (4,2), and must still arrive at (7,5)" in w.reason


def test_move_into_a_forbidden_cell_extends_to_the_next_usable_waypoint(grid):
    p = plan(move(4, 0), move(5, 3), move(7, 3), rtb())   # (5,3) is inside R1
    _, w = window_for(grid, p, [NoFlyZone()])
    assert (w.start, w.end) == (1, 3) and w.required == [move(7, 3)]


def test_battery_window_runs_to_the_end_and_explains_why(grid):
    p = plan(inspect("C1", 1, 6), move(7, 7), move(1, 7), inspect("C2", 6, 6), move(0, 6), rtb())
    v, w = window_for(grid, p, [BatteryReserve(min_percent=20)], DroneConfig(battery_capacity=36))
    assert v.contract_type == "battery_reserve" and v.step_index == 1
    assert (w.start, w.end, w.unlocked, w.locked) == (1, 6, [1, 2, 3, 4, 5], [0])
    assert w.required == [inspect("C2", 6, 6), rtb()]  # the route changes, the goals stay
    assert "every later step's battery depends on what the earlier steps use" in w.reason


def test_return_to_base_is_an_append(grid):
    p = plan(inspect("C1", 1, 6), inspect("C2", 6, 6))
    v, w = window_for(grid, p, [ReturnToBase()])
    assert repair_method(v) == SEARCH
    assert (w.start, w.end, w.unlocked, w.locked) == (2, 2, [], [0, 1]) and w.is_insertion
    assert w.required == [rtb()] and w.continues_with is None


def test_wrong_return_waypoint_is_redirected(grid):
    p = plan(move(1, 0), rtb(0, 1))
    _, w = window_for(grid, p, [ReturnToBase()])
    assert (w.start, w.end) == (1, 2) and w.required == [rtb(0, 0)]


def _three_checkpoints(grid) -> Grid:
    return Grid.from_dict({**grid.model_dump(), "checkpoints": [
        {"id": "C1", "pos": [1, 6]}, {"id": "C2", "pos": [6, 6]}, {"id": "C3", "pos": [4, 7]}]})


# Inspects C2 and leaves; flies right past C1 at (1,6) on the way home without inspecting it.
MISSING_C1 = plan(move(7, 0), move(7, 6), inspect("C2", 6, 6), move(0, 6), rtb())


def test_missing_checkpoint_insertion_at_cheapest_detour(grid):
    v, w = window_for(grid, MISSING_C1, [WaypointCoverage()])
    assert repair_method(v) == LLM and v.step_index is None
    assert (w.start, w.end, w.unlocked) == (3, 3, []) and w.locked == [0, 1, 2, 3, 4]
    assert w.required == [inspect("C1", 1, 6)]
    assert "between step 2 and step 3" in w.reason and "about 0 extra moves" in w.reason


def test_missing_checkpoint_insertion_respects_ordering(grid):
    v, w = window_for(grid, MISSING_C1, [WaypointCoverage(), Sequencing(order=["C1", "C2"])],
                      pick=lambda r: r.violation_for("coverage"))
    assert (w.start, w.end) == (2, 2)  # must come before the inspection of C2 (step 2)
    assert "sequencing contracts allow it here (before C2)" in w.reason


def test_missing_checkpoint_with_no_allowed_place(grid):
    p = plan(inspect("C2", 6, 6), move(7, 6), move(7, 0), rtb())
    contracts = [WaypointCoverage(checkpoints=["C1"]), Sequencing(order=["C1", "C2"])]
    result = verify(p, grid, contracts)
    v = result.violation_for("coverage(C1)")
    w = analyze(p, result, v, grid, contracts, SafetyRules(grid, DroneConfig(), contracts))
    assert w.start == 0  # before step 0 is still allowed
    p2 = plan(inspect("C2", 6, 6), rtb())
    contracts2 = [*contracts, Sequencing(order=["C2", "C1"], name="reverse")]
    r2 = verify(p2, grid, contracts2)
    with pytest.raises(RepairWindowError, match="leave no place"):
        analyze(p2, r2, r2.violation_for("coverage(C1)"), grid, contracts2, SafetyRules(grid, DroneConfig(), contracts2))


def test_ordering_window_covers_out_of_order_steps_and_keeps_others_locked(grid):
    g3 = _three_checkpoints(grid)
    p = plan(move(7, 0), move(7, 6), inspect("C2", 6, 6), inspect("C3", 4, 7), inspect("C1", 1, 6), rtb())
    v, w = window_for(g3, p, [Sequencing(order=["C1", "C2"])])
    assert repair_method(v) == LLM
    assert (w.start, w.end) == (2, 5)
    assert w.unlocked == [2, 4] and w.locked == [0, 1, 3, 5]  # step 3 (C3) is inside but locked
    assert "Steps [3] inspect other checkpoints and stay LOCKED" in w.reason


def test_widening_adds_one_step_each_side(grid):
    _, w = window_for(grid, EIGHT, [NoFlyZone()], widen=1)
    assert (w.start, w.end, w.unlocked) == (2, 5, [2, 3, 4]) and w.widened_by == 1
    assert w.required == [move(7, 5), inspect("C2", 6, 6)] and w.from_position == (4, 6)
    assert "widened by 1 step(s) on each side: steps 2..4" in w.reason


def test_initial_state_violation_has_no_window(grid):
    with pytest.raises(RepairWindowError, match="before the first step"):
        window_for(grid, plan(move(1, 0)), [BatteryReserve()], DroneConfig(initial_battery=5))


def test_geometric_violations_are_fixed_first(grid):
    # C2 is never inspected (an LLM repair) and step 3 crosses R1 (a search repair): search goes first.
    p = plan(inspect("C1", 1, 6), move(4, 6), move(4, 2), move(7, 5), rtb(7, 0), rtb())
    r = verify(p, grid, [WaypointCoverage(), NoFlyZone(), ReturnToBase()])
    assert next_violation(r).contract_name == "no_fly_zone"
