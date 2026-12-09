"""Unit tests: plan replay and battery model."""

from __future__ import annotations

import itertools

import pytest

from aegis.core.state import DroneConfig, State, StateStatus
from aegis.verifier.trace_builder import build_trace, line_cells, line_sweep
from tests.helpers import GOOD_PLAN, inspect, move, plan, rtb


@pytest.mark.parametrize(
    "start, end",
    [((0, 0), (0, 0)), ((0, 0), (5, 0)), ((0, 0), (0, -3)), ((2, 3), (7, 5)), ((6, 6), (0, 0)), ((3, 1), (0, 7))],
)
def test_line_is_4_connected_and_ends_at_waypoint(start, end):
    cells = line_cells(start, end)
    assert len(cells) == abs(end[0] - start[0]) + abs(end[1] - start[1])
    prev = start
    for c in cells:
        assert abs(c[0] - prev[0]) + abs(c[1] - prev[1]) == 1  # one orthogonal step, never diagonal
        prev = c
    assert prev == end


def test_line_stays_close_to_the_straight_segment():
    for (x0, y0), (x1, y1) in itertools.product(itertools.product(range(-3, 4), repeat=2), repeat=2):
        for cx, cy in line_cells((x0, y0), (x1, y1)):
            # distance from cell centre to the infinite line through the two endpoints
            num = abs((y1 - y0) * cx - (x1 - x0) * cy + x1 * y0 - y1 * x0)
            den = max(((y1 - y0) ** 2 + (x1 - x0) ** 2) ** 0.5, 1)
            assert num / den <= 1.0


def _segment_hits_cell(a, b, cell) -> bool:
    """Exact test: does the closed segment a-b (cell centres) intersect the closed unit square of `cell`?
    Liang-Barsky clipping with rationals, so touching a corner at a single point counts."""
    from fractions import Fraction as Fr

    t0, t1 = Fr(0), Fr(1)
    for p0, d, lo, hi in ((a[0], b[0] - a[0], cell[0] - Fr(1, 2), cell[0] + Fr(1, 2)),
                          (a[1], b[1] - a[1], cell[1] - Fr(1, 2), cell[1] + Fr(1, 2))):
        if d == 0:
            if not lo <= p0 <= hi:
                return False
            continue
        ta, tb = (lo - p0) / Fr(d), (hi - p0) / Fr(d)
        t0, t1 = max(t0, min(ta, tb)), min(t1, max(ta, tb))
        if t0 > t1:
            return False
    return True


def test_sweep_is_an_exact_supercover():
    """Every grid cell the straight line touches (even at one corner point) is reported, and no other."""
    a = (0, 0)  # the traversal is translation-invariant, so one start point covers every case
    for b in itertools.product(range(-7, 8), repeat=2):
        swept = {a}
        for cell, touched in line_sweep(a, b):
            swept.add(cell)
            swept.update(touched)
        box = itertools.product(range(min(a[0], b[0]) - 1, max(a[0], b[0]) + 2),
                                range(min(a[1], b[1]) - 1, max(a[1], b[1]) + 2))
        expected = {c for c in box if _segment_hits_cell(a, b, c)}
        assert swept == expected, (a, b)


def test_diagonal_reports_the_skipped_corner_cell():
    assert line_sweep((0, 0), (2, 2)) == [((1, 0), ()), ((1, 1), ((0, 1),)), ((2, 1), ()), ((2, 2), ((1, 2),))]
    assert line_sweep((4, 2), (6, 0)) == [((5, 2), ()), ((5, 1), ((4, 1),)), ((6, 1), ()), ((6, 0), ((5, 0),))]


def test_trace_states_carry_touched_cells(grid):
    t = build_trace(plan(move(2, 2)), grid)
    assert [s.touched for s in t.states[1:]] == [(), ((0, 1),), (), ((1, 2),)]


def test_line_is_deterministic_and_known():
    assert line_cells((6, 6), (0, 0))[:6] == [(5, 6), (5, 5), (4, 5), (4, 4), (3, 4), (3, 3)]
    assert line_cells((0, 0), (1, 6)) == [(0, 1), (0, 2), (0, 3), (1, 3), (1, 4), (1, 5), (1, 6)]


def test_good_plan_trace(grid):
    t = build_trace(GOOD_PLAN, grid)
    s0 = t[0]
    assert (s0.position, s0.step, s0.status, s0.battery) == ((0, 0), None, StateStatus.START, 100)
    # step 0: 7 moves then 1 inspection
    step0 = t.states_for_step(0)
    assert len(step0) == 8
    assert [s.status for s in step0[-2:]] == [StateStatus.ARRIVED, StateStatus.INSPECTING]
    assert step0[-1].inspecting == "C1" and step0[-1].inspected == ("C1",)
    # total: 7+5+1+6+7 = 26 moves, 2 inspections; battery 100 - 26 - 4 = 70
    assert len(t) == 1 + 26 + 2
    assert t.final.battery == pytest.approx(70)
    assert t.final.position == (0, 0) and t.final.inspected == ("C1", "C2")
    assert all(t[i].index == i for i in range(len(t)))


def test_battery_costs_are_configurable(grid):
    drone = DroneConfig(battery_capacity=50, move_cost=2, inspect_cost=5)
    t = build_trace(plan(inspect("C1", 1, 6)), grid, drone)
    assert t.final.battery == pytest.approx(50 - 7 * 2 - 5)


def test_battery_may_go_negative_replay_does_not_stop(grid):
    t = build_trace(GOOD_PLAN, grid, DroneConfig(battery_capacity=10))
    assert t.final.battery < 0 and t.final.position == (0, 0)


def test_inspection_off_the_checkpoint_does_not_count(grid):
    t = build_trace(plan(inspect("C1", 1, 5)), grid)
    assert t.final.status == StateStatus.INSPECTING
    assert t.final.inspecting is None and t.final.inspected == ()


def test_inspecting_twice_records_once(grid):
    t = build_trace(plan(inspect("C1", 1, 6), inspect("C1", 1, 6)), grid)
    assert t.final.inspected == ("C1",)
    assert len(t.states_for_step(1)) == 2  # zero-move ARRIVED + INSPECTING


def test_zero_length_move_still_produces_a_state(grid):
    t = build_trace(plan(move(0, 0)), grid)
    assert len(t) == 2 and t[1].status == StateStatus.ARRIVED and t[1].step == 0
    assert t[1].battery == 100


def test_replay_goes_through_obstacles_and_off_the_map(grid):
    t = build_trace(plan(move(3, 3), move(9, 3)), grid)
    assert (3, 3) in t.positions and (9, 3) in t.positions


def test_empty_plan_is_just_the_initial_state(grid):
    t = build_trace(plan(), grid)
    assert len(t) == 1 and t[0].status == StateStatus.START


def test_replay_from_mid_mission_state(grid):
    mid = State(index=17, step=1, position=(6, 6), battery=14, inspected=("C1", "C2"), status=StateStatus.INSPECTING, inspecting="C2")
    t = build_trace(plan(move(7, 6), rtb()), grid, initial=mid, first_step=2)
    assert t[0].index == 0 and t[0].inspecting is None and t[0].battery == 14
    assert {s.step for s in t.states[1:]} == {2, 3}
    assert t.final.inspected == ("C1", "C2")
