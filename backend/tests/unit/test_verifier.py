"""Unit tests: verifier and counterexamples."""

from __future__ import annotations

import json

import pytest

from aegis.contracts.templates import (
    BatteryReserve,
    NoFlyZone,
    ObstacleAvoidance,
    ReturnToBase,
    Sequencing,
    WaypointCoverage,
)
from aegis.core.errors import ContractCompileError
from aegis.core.grid import Region
from aegis.core.state import DroneConfig, State, StateStatus
from aegis.verifier.result import VerificationResult
from aegis.verifier.verifier import Verifier, verify
from tests.helpers import GOOD_PLAN, inspect, move, plan, rtb

ALL_CONTRACTS = [
    NoFlyZone(),
    ObstacleAvoidance(),
    BatteryReserve(min_percent=20),
    WaypointCoverage(),
    Sequencing(order=["C1", "C2"]),
    ReturnToBase(),
]


def only_violation(result: VerificationResult):
    assert not result.passed
    assert len(result.violations) == 1, [v.reason for v in result.violations]
    return result.violations[0]


# ----------------------------------------------------------------------------- whole contract set


def test_good_plan_passes_every_contract(grid):
    r = verify(GOOD_PLAN, grid, ALL_CONTRACTS)
    assert r.passed, [v.reason for v in r.violations]
    assert all(c.passed for c in r.checks) and len(r.checks) == 6
    assert r.safe_steps == [0, 1, 2, 3, 4] and r.unsafe_steps == []
    assert r.first_violation is None


# ----------------------------------------------------------------------------- NoFlyZone


def test_no_fly_zone_pass(grid):
    assert verify(GOOD_PLAN, grid, [NoFlyZone(zones=["R1"])]).passed


def test_no_fly_zone_fail(grid):
    # step 2 flies straight up column x=6 and crosses R1 at (6,4) then (6,3)
    p = plan(inspect("C1", 1, 6), inspect("C2", 6, 6), move(6, 0), rtb())
    cex = only_violation(verify(p, grid, [NoFlyZone(zones=["R1"])]))
    assert cex.contract_name == "no_fly_zone(R1)"
    assert cex.step_index == 2
    assert cex.state.position == (6, 4)
    assert cex.reason == "step 2 (move to (6,0)) enters restricted zone R1 at (6,4)"
    assert cex.blamed_action == p.actions[2]
    assert cex.trace_prefix[0] == (0, 0) and cex.trace_prefix[-1] == (6, 4)
    assert cex.formula == "G(!in_zone:R1)"


# ----------------------------------------------------------------------------- ObstacleAvoidance


def test_obstacle_pass(grid):
    assert verify(GOOD_PLAN, grid, [ObstacleAvoidance()]).passed


def test_obstacle_fail(grid):
    # step 2 flies diagonally home from (6,6) and clips building O1 at (3,3)
    p = plan(inspect("C1", 1, 6), inspect("C2", 6, 6), rtb())
    r = verify(p, grid, [ObstacleAvoidance()])
    cex = only_violation(r)
    assert (cex.contract_name, cex.step_index, cex.state.position) == ("obstacle_avoidance", 2, (3, 3))
    assert cex.reason == "step 2 (return to base at (0,0)) flies into obstacle O1 at (3,3)"
    assert r.safe_steps == [0, 1] and r.unsafe_steps == [2]


def test_leaving_the_map_breaks_obstacle_avoidance(grid):
    r = verify(plan(move(7, 0), move(9, 0), rtb()), grid, [ObstacleAvoidance()])
    cex = r.violation_for("obstacle_avoidance")
    assert cex.step_index == 1 and cex.state.position == (8, 0)
    assert cex.reason == "step 1 (move to (9,0)) leaves the 8x8 map at (8,0)"
    # the off-map waypoint is also a structural problem
    assert r.violation_for("well_formed").reason == "step 1 (move to (9,0)): waypoint (9,0) is outside the 8x8 map"
    assert r.unsafe_steps == [1, 2]  # step 2 starts off the map at (9,0) too


# ----------------------------------------------------------------------------- BatteryReserve


def test_battery_pass(grid):
    assert verify(GOOD_PLAN, grid, [BatteryReserve(min_percent=20)]).passed


def test_battery_fail_below_reserve(grid):
    # Capacity 30, reserve 20% = 6. Battery is 7 after step 3 and hits 5 during step 4.
    drone = DroneConfig(battery_capacity=30)
    r = verify(GOOD_PLAN, grid, [BatteryReserve(min_percent=20, require_return=False)], drone)
    cex = only_violation(r)
    assert cex.contract_name == "battery_reserve(20%)"
    assert cex.step_index == 4 and cex.state.battery == 5
    assert cex.reason == "step 4 (return to base at (0,0)): battery 5 drops below the 20% reserve (6)"
    assert r.safe_steps == [0, 1, 2, 3] and r.unsafe_steps == [4]


def test_battery_fail_cannot_return(grid):
    # Same drone, but the reserve must also cover the flight home. At C2 (6,6) battery is 16 before
    # the inspection; the way home is 12 moves, 16 - 12 = 4 < 6. Arriving at (6,6) already breaks it.
    drone = DroneConfig(battery_capacity=30)
    r = verify(GOOD_PLAN, grid, [BatteryReserve(min_percent=20)], drone)
    cex = only_violation(r)
    assert cex.step_index == 1 and cex.state.position == (6, 6) and cex.state.battery == 16
    assert cex.reason == (
        "step 1 (inspect C2 at (6,6)): at (6,6) battery 16 cannot cover the return to base (12) "
        "plus the 20% reserve (6)"
    )
    assert r.safe_steps == [0] and r.unsafe_steps == [1, 2, 3, 4]


def test_battery_violated_by_initial_state_has_no_step(grid):
    drone = DroneConfig(battery_capacity=100, initial_battery=10)
    r = verify(plan(move(1, 0)), grid, [BatteryReserve(min_percent=20)], drone)
    cex = r.first_violation
    assert cex.step_index is None and cex.trace_index == 0 and cex.blamed_action is None
    assert cex.reason.startswith("the initial state: battery 10 drops below")


# ----------------------------------------------------------------------------- WaypointCoverage


def test_coverage_pass(grid):
    assert verify(GOOD_PLAN, grid, [WaypointCoverage()]).passed


def test_coverage_fail(grid):
    p = plan(inspect("C1", 1, 6), rtb())
    r = verify(p, grid, [WaypointCoverage()])
    cex = only_violation(r)
    assert cex.contract_name == "coverage"
    assert cex.step_index is None            # a missing step, not a wrong one
    assert cex.trace_index == len(r.trace) - 1
    assert cex.state == r.trace.final
    assert cex.reason == "checkpoint C2 never inspected (the plan ends after step 1)"
    assert r.safe_steps == [0, 1]            # nothing to unlock: repair must insert a step


def test_coverage_fail_empty_plan(grid):
    cex = only_violation(verify(plan(), grid, [WaypointCoverage()]))
    assert cex.reason == "checkpoints C1, C2 never inspected (the plan has no steps)"


# ----------------------------------------------------------------------------- Sequencing


def test_sequencing_pass(grid):
    assert verify(GOOD_PLAN, grid, [Sequencing(order=["C1", "C2"])]).passed


def test_sequencing_pass_with_reversed_order_and_reversed_plan(grid):
    p = plan(move(7, 0), move(7, 6), inspect("C2", 6, 6), inspect("C1", 1, 6), rtb())
    contracts = [c for c in ALL_CONTRACTS if not isinstance(c, Sequencing)] + [Sequencing(order=["C2", "C1"])]
    r = verify(p, grid, contracts)
    assert r.passed, [v.reason for v in r.violations]


def test_sequencing_fail(grid):
    r = verify(GOOD_PLAN, grid, [Sequencing(order=["C2", "C1"])])
    cex = only_violation(r)
    assert cex.contract_name == "sequence(C2<C1)"
    assert cex.step_index == 0 and cex.state.status == StateStatus.INSPECTING
    assert cex.reason == "step 0 (inspect C1 at (1,6)) inspects C1 before C2 (required order: C2 -> C1)"
    assert r.unsafe_steps == [0]


# ----------------------------------------------------------------------------- ReturnToBase


def test_return_to_base_pass(grid):
    assert verify(GOOD_PLAN, grid, [ReturnToBase()]).passed


def test_return_to_base_fail(grid):
    r = verify(plan(inspect("C1", 1, 6), inspect("C2", 6, 6)), grid, [ReturnToBase()])
    cex = only_violation(r)
    assert cex.step_index == 1 and cex.state.position == (6, 6)
    assert cex.reason == "the plan ends after step 1 (inspect C2 at (6,6)) at (6,6), not at base (0,0)"
    assert r.safe_steps == [0] and r.unsafe_steps == [1]


# ----------------------------------------------------------------------------- structural checks


@pytest.mark.parametrize(
    "bad_plan, step, reason",
    [
        (plan(inspect("C1", 1, 5), rtb()), 0, "step 0 inspects C1 at (1,5), but C1 is at (1,6)"),
        (plan(inspect("C9", 1, 6), rtb()), 0, "step 0 inspects unknown checkpoint 'C9'"),
        (plan(move(1, 0), rtb(0, 1)), 1, "step 1 returns to (0,1), but base is at (0,0)"),
    ],
)
def test_well_formed_problems(grid, bad_plan, step, reason):
    r = verify(bad_plan, grid, [])  # no contracts: structure is always checked
    cex = only_violation(r)
    assert (cex.contract_name, cex.step_index, cex.reason) == ("well_formed", step, reason)
    assert step in r.unsafe_steps


# ----------------------------------------------------------------------------- combined + API shape


def test_several_violations_are_sorted_and_steps_marked(grid):
    # step 2 crosses R1; the plan flies over C2 without inspecting it and never returns.
    p = plan(inspect("C1", 1, 6), move(6, 6), move(6, 1))
    r = verify(p, grid, ALL_CONTRACTS)
    names = [v.contract_name for v in r.violations]
    assert names == ["no_fly_zone", "coverage", "return_to_base"]
    assert [v.trace_index for v in r.violations] == sorted(v.trace_index for v in r.violations)
    assert r.steps[2].violated_by == ["no_fly_zone", "return_to_base"]
    assert r.safe_steps == [0, 1] and r.unsafe_steps == [2]
    assert {c.name: c.passed for c in r.checks}["obstacle_avoidance"] is True


def test_result_is_json_serialisable_with_safe_steps(grid):
    r = verify(plan(inspect("C1", 1, 6), inspect("C2", 6, 6), rtb()), grid, ALL_CONTRACTS)
    data = json.loads(r.model_dump_json())
    assert data["passed"] is False
    assert data["safe_steps"] == [0, 1] and data["unsafe_steps"] == [2]
    v = data["violations"][0]
    assert {"contract_name", "step_index", "state", "reason", "trace_index", "blamed_action"} <= v.keys()
    # The diagonal flight home passes exactly through the corner of R1 at (5,4) before it hits O1.
    assert v["contract_name"] == "no_fly_zone"
    assert v["state"]["position"] == [4, 4] and v["state"]["touched"] == [[5, 4]]
    # then O1; inside O1 there is also no way home, so the battery reserve breaks as well
    assert [x["contract_name"] for x in data["violations"]] == ["no_fly_zone", "obstacle_avoidance", "battery_reserve(20%)"]


# ----------------------------------------------------------------------------- corner clipping


def test_diagonal_move_clipping_a_zone_corner_fails(grid):
    # (4,2) -> (6,0) is an exact 45-degree line through the corners at (4.5,1.5) and (5.5,0.5).
    # It touches cell (4,1) at a single point; a zone there must be reported.
    zoned = grid.with_restricted_zone(Region(id="Z", cells=[(4, 1)]))
    p = plan(move(7, 0), move(7, 2), move(4, 2), move(6, 0))
    r = verify(p, zoned, [NoFlyZone(zones=["Z"]), ObstacleAvoidance()])
    cex = only_violation(r)
    assert cex.step_index == 3
    assert cex.state.position == (5, 1) and cex.state.touched == ((4, 1),)
    assert cex.reason == "step 3 (move to (6,0)) clips the corner of restricted zone Z at (4,1)"
    assert r.safe_steps == [0, 1, 2] and r.unsafe_steps == [3]


def test_diagonal_move_clipping_an_obstacle_corner_fails(grid):
    blocked = grid.with_obstacle(Region(id="POLE", cells=[(4, 1)]))
    cex = only_violation(verify(plan(move(7, 0), move(7, 2), move(4, 2), move(6, 0)), blocked, [ObstacleAvoidance()]))
    assert cex.reason == "step 3 (move to (6,0)) clips the corner of obstacle POLE at (4,1)"


def test_line_that_passes_near_but_not_through_a_zone_corner_is_fine(grid):
    # Same zone cell (4,1), but (4,2) -> (7,0) crosses no grid corner and passes below it.
    zoned = grid.with_restricted_zone(Region(id="Z", cells=[(4, 1)]))
    assert verify(plan(move(7, 0), move(7, 2), move(4, 2), move(7, 0)), zoned, [NoFlyZone(zones=["Z"])]).passed


def test_verifier_compiles_once_and_rejects_bad_contracts(grid):
    v = Verifier(grid, ALL_CONTRACTS)
    assert v.verify(GOOD_PLAN).passed and v.verify(GOOD_PLAN).passed
    with pytest.raises(ContractCompileError):
        Verifier(grid, [NoFlyZone(zones=["NOPE"])])


def test_verify_remaining_plan_from_mid_mission(grid):
    # Drone is at C2 after steps 0-1; re-verify steps 2.. with the original step numbers.
    mid = State(index=0, step=1, position=(6, 6), battery=70, inspected=("C1", "C2"), status=StateStatus.INSPECTING)
    rest = plan(move(7, 6), move(7, 0), rtb())
    r = Verifier(grid, ALL_CONTRACTS).verify(rest, initial=mid, first_step=2)
    assert r.passed and r.safe_steps == [2, 3, 4]

    # A new obstacle appears on column x=7: the remaining plan now fails at step 3.
    blocked = grid.with_obstacle(Region(id="CRANE", cells=[(7, 3)]))
    r2 = Verifier(blocked, ALL_CONTRACTS).verify(rest, initial=mid, first_step=2)
    cex = r2.first_violation
    assert cex.step_index == 3 and cex.reason == "step 3 (move to (7,0)) flies into obstacle CRANE at (7,3)"
    assert r2.safe_steps == [2, 4] and r2.unsafe_steps == [3]


# ----------------------------------------------------------------------------- data the repair loop relies on


def test_well_formed_issue_codes(grid):
    r = verify(plan(inspect("C1", 1, 5), inspect("C9", 1, 6), move(9, 0), rtb(0, 1)), grid, [])
    assert [v.issue for v in r.violations] == [
        "inspect_wrong_cell", "unknown_checkpoint", "waypoint_out_of_bounds", "return_not_at_base"
    ]
    assert verify(GOOD_PLAN, grid, [ReturnToBase()]).checks[0].violation_count == 0


def test_violation_counts(grid):
    # step 2 crosses R1 in two states; coverage misses one checkpoint; never returns.
    p = plan(inspect("C1", 1, 6), move(6, 6), move(6, 1))
    counts = {c.name: c.violation_count for c in verify(p, grid, ALL_CONTRACTS).checks}
    assert counts == {
        "no_fly_zone": 2, "obstacle_avoidance": 0, "battery_reserve(20%)": 0,
        "coverage": 1, "sequence(C1<C2)": 0, "return_to_base": 1,
    }


def test_safety_rules_match_the_verifier(grid):
    from aegis.verifier.propositions import SafetyRules

    rules = SafetyRules(grid, DroneConfig(), [NoFlyZone(zones=["R1"]), BatteryReserve(min_percent=20)])
    assert rules.cell_blocked((5, 3)) and rules.cell_blocked((2, 2)) and rules.cell_blocked((8, 0))
    assert not rules.cell_blocked((4, 4))
    assert rules.blocking_reason((6, 4)) == "(6,4) is inside restricted zone R1"
    assert not rules.segment_clear((4, 5), (6, 3))   # 45-degree line clips R1 at a corner
    assert rules.segment_clear((0, 0), (7, 0))
    assert rules.battery_ok((6, 6), 12 + 20) and not rules.battery_ok((6, 6), 12 + 19)
    # Without a no_fly_zone contract, zones are not blocked (obstacles and the map edge always are).
    assert not SafetyRules(grid, DroneConfig(), []).cell_blocked((5, 3))
