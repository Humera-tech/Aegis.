"""Unit tests: A* repair."""

from __future__ import annotations

import random

import pytest

from aegis.contracts.templates import BatteryReserve, NoFlyZone, ObstacleAvoidance
from aegis.core.grid import Grid, Region
from aegis.core.plan import Action, ActionType, Plan
from aegis.core.state import DroneConfig, State, StateStatus
from aegis.repair.astar import astar, path_to_waypoints
from aegis.verifier.propositions import SafetyRules
from aegis.verifier.verifier import verify

SAFE = [NoFlyZone(), ObstacleAvoidance()]


def rules_for(grid, contracts=SAFE, drone=None) -> SafetyRules:
    return SafetyRules(grid, drone or DroneConfig(), contracts)


def test_shortest_route_around_the_zone(grid):
    r = astar((4, 2), (7, 5), rules_for(grid), start_battery=100)
    assert r.found and r.path[0] == (4, 2) and r.path[-1] == (7, 5)
    assert len(r.path) - 1 == 6 and r.battery_used == 6  # Manhattan distance: the zone costs nothing extra here
    assert not any(grid.is_restricted(c) or grid.is_obstacle(c) for c in r.path)


def test_route_goes_around_the_obstacle(grid):
    r = astar((0, 3), (4, 3), rules_for(grid), start_battery=100)
    assert r.found and len(r.path) - 1 == 6  # 4 straight would cross O1; the detour costs 2 more
    assert all(abs(a[0] - b[0]) + abs(a[1] - b[1]) == 1 for a, b in zip(r.path, r.path[1:]))


def test_battery_is_part_of_the_cost_and_the_constraint(grid):
    drone = DroneConfig(battery_capacity=100, move_cost=2)
    rules = rules_for(grid, [*SAFE, BatteryReserve(min_percent=20)], drone)
    r = astar((0, 0), (7, 0), rules, start_battery=100)
    assert r.found and r.battery_used == 14
    # Reaching (7,7) costs 28; coming back costs another 28 (14 moves): 100 - 28 - 28 = 44 >= 20.
    assert astar((0, 0), (7, 7), rules, start_battery=100).found
    # With 50 left there is a safe route, but not one that keeps the reserve AND the way home.
    r = astar((0, 0), (7, 7), rules, start_battery=50)
    assert not r.found and r.path == ()
    assert "none keeps the battery contract" in r.reason


def test_no_partial_path_when_target_is_forbidden(grid):
    r = astar((0, 0), (5, 3), rules_for(grid), start_battery=100)
    assert not r.found and r.path == () and r.reason == "the target (5,3) is inside restricted zone R1"
    assert astar((0, 0), (2, 2), rules_for(grid), 100).reason == "the target (2,2) is inside obstacle O1"
    assert "outside the map" in astar((0, 0), (8, 0), rules_for(grid), 100).reason


def test_unreachable_target_says_so():
    g = Grid.from_dict({"width": 5, "height": 3, "base": [0, 1], "obstacles": [{"id": "W", "rect": [2, 0, 2, 2]}]})
    r = astar((0, 1), (4, 1), rules_for(g), 100)
    assert not r.found and "cannot be reached" in r.reason


def test_zones_without_a_no_fly_contract_are_not_avoided(grid):
    r = astar((4, 2), (7, 5), rules_for(grid, [ObstacleAvoidance()]), 100)
    assert r.found and len(r.path) == 7


def test_inspection_cost_at_the_goal_must_be_affordable(grid):
    drone = DroneConfig(battery_capacity=10, inspect_cost=5)
    rules = rules_for(grid, [BatteryReserve(min_percent=0, require_return=False)], drone)
    assert astar((0, 0), (0, 4), rules, 10, goal_extra_cost=5).found          # 10 - 4 - 5 = 1
    assert not astar((0, 0), (0, 6), rules, 10, goal_extra_cost=5).found      # 10 - 6 - 5 < 0


# ----------------------------------------------------------------------------- legs agree with the verifier


def _legs_plan(start, waypoints):
    return Plan(actions=[Action(type=ActionType.MOVE, waypoint=w) for w in waypoints])


def test_waypoints_are_few_and_verified_by_the_replay(grid):
    rules = rules_for(grid)
    r = astar((4, 2), (7, 5), rules, 100)
    wps = path_to_waypoints(r.path, rules, 100)
    assert wps[-1] == (7, 5) and len(wps) <= 2
    start = State(index=0, step=None, position=(4, 2), battery=100, status=StateStatus.START)
    assert verify(_legs_plan((4, 2), wps), grid, SAFE, initial=start).passed


def test_corner_clipping_rule_is_shared_with_the_verifier(grid):
    zoned = grid.with_restricted_zone(Region(id="Z", cells=[(4, 1)]))
    rules = rules_for(zoned)
    assert not rules.segment_clear((4, 2), (6, 0))  # same sweep the verifier uses: it clips (4,1)
    r = astar((4, 2), (6, 0), rules, 100)
    wps = path_to_waypoints(r.path, rules, 100)
    start = State(index=0, step=None, position=(4, 2), battery=100, status=StateStatus.START)
    assert verify(_legs_plan((4, 2), wps), zoned, SAFE, initial=start).passed


def test_random_routes_always_verify():
    """Every route A* finds, after shortening to straight legs, passes the verifier: no rule mismatch."""
    rng = random.Random(7)
    checked = 0
    for _ in range(150):
        w, h = rng.randint(4, 10), rng.randint(4, 10)
        cells = [(x, y) for x in range(w) for y in range(h)]
        rng.shuffle(cells)
        base, goal = cells[0], cells[1]
        obstacles = [{"id": f"O{i}", "cells": [list(c)]} for i, c in enumerate(cells[2 : 2 + rng.randint(0, w * h // 5)])]
        zones = [{"id": f"Z{i}", "cells": [list(c)]} for i, c in enumerate(cells[30 : 30 + rng.randint(0, w * h // 6)])]
        g = Grid.from_dict({"width": w, "height": h, "base": list(base), "obstacles": obstacles, "restricted_zones": zones})
        drone = DroneConfig(battery_capacity=rng.choice([30, 60, 200]))
        contracts = [NoFlyZone(), ObstacleAvoidance(), BatteryReserve(min_percent=rng.choice([0, 10, 20]))]
        rules = rules_for(g, contracts, drone)
        if rules.cell_blocked(goal):
            continue
        r = astar(base, goal, rules, drone.battery_capacity)
        if not r.found:
            assert r.path == () and r.reason
            continue
        wps = path_to_waypoints(r.path, rules, drone.battery_capacity)
        result = verify(_legs_plan(base, wps), g, contracts, drone)
        assert result.passed, (g.render(r.path), wps, [v.reason for v in result.violations])
        checked += 1
    assert checked > 50
