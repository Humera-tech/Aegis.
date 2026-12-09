"""The runtime monitor checks EXACTLY the cells the simulator will fly (trace_builder.remaining_path).

Regression for the mid-leg false alarms found by evaluation/experiments/run_runtime.py: an event
arriving mid-leg made the monitor re-check the rest of the leg as a NEW straight line from the
drone's current cell, which can clip a corner the drone's actual (original) line never touches.
"""

from __future__ import annotations

import csv
import random
from pathlib import Path

import pytest

from aegis.contracts.templates import ObstacleAvoidance
from aegis.core.grid import Grid
from aegis.core.plan import Action, Plan
from aegis.runtime.events import BatteryDrainChange, Scenario, ZoneOpens
from aegis.runtime.monitor import RuntimeMonitor, run_scenario
from aegis.simulation.base import World
from aegis.simulation.grid_sim import GridSimulator
from aegis.verifier.trace_builder import HeadProgress, build_trace, remaining_path
from aegis.verifier.verifier import Verifier
from evaluation.common import load_missions
from evaluation.experiments.run_runtime import random_event
from evaluation.experiments.run_verification_accuracy import random_plan

BACKEND = Path(__file__).resolve().parents[2]

# Leg (0,0) -> (1,2) flies (0,1), (1,1), (1,2): it never touches (0,2). From (0,1) a NEW line to
# (1,2) is a 45-degree diagonal and clips the corner of (0,2).
CORNER = Grid.from_dict({"name": "corner", "width": 4, "height": 4, "base": [0, 0],
                         "obstacles": [{"id": "O1", "cells": [[0, 2]]}], "restricted_zones": [], "checkpoints": []})
LEG = [Action(type="move", waypoint=(1, 2))]


def _flown(run):
    return [(t.state.position, t.state.touched) for t in run.ticks]


def test_minimal_reproduction_no_longer_triggers_a_repair():
    # The original plan is safe, and the drone really flies past the obstacle.
    assert Verifier(CORNER, [ObstacleAvoidance()]).verify(Plan(actions=LEG)).passed
    sim = GridSimulator(World(grid=CORNER), plan=LEG)
    sim.tick()
    assert sim.state.position == (0, 1)
    # The old re-check (a new line from the current cell) fails; the check of the real leg passes.
    v = Verifier(CORNER, [ObstacleAvoidance()])
    assert not v.verify(Plan(actions=sim.remaining), initial=sim.state).passed
    assert v.verify(Plan(actions=sim.remaining), initial=sim.state, head=sim.head_progress).passed

    # Through the monitor: a harmless event at tick 1 forces a re-check mid-leg.
    events = [BatteryDrainChange(tick=1, multiplier=1.0)]
    run = RuntimeMonitor(CORNER, [ObstacleAvoidance()], LEG, events).run()
    assert not run.repair_triggered and not run.detections and run.metrics.actual_violations == 0
    blind = RuntimeMonitor(CORNER, [ObstacleAvoidance()], LEG, events, approach="no_monitor").run()
    assert _flown(run) == _flown(blind) == [((0, 1), ()), ((1, 1), ()), ((1, 2), ())]


def _former_false_alarms() -> list[str]:
    """The 17 runs the pre-fix runtime experiment flagged as false alarms blaming a pre-existing
    map feature (plus the one that blamed its event), taken from its saved rows when present."""
    ids = ["easy_014#3", "easy_018#0", "easy_018#1", "easy_022#3", "medium_001#1", "medium_011#1",
           "medium_022#3", "hard_010#2", "hard_019#0", "hard_020#3", "hard_023#0", "hard_029#2",
           "hard_029#3", "adversarial_005#4", "adversarial_024#2", "adversarial_026#1",
           "adversarial_026#3", "adversarial_026#4"]
    saved = sorted((BACKEND / "evaluation/results/run_runtime/before_monitor_fix").glob("*/rows.csv"))
    if saved:
        rows = list(csv.DictReader(saved[-1].open(encoding="utf-8")))
        found = [r["run_id"] for r in rows if r["approach"] == "aegis" and r["repair_triggered"] == "True"
                 and r["would_violate_unmonitored"] == "False"]
        assert sorted(found) == sorted(ids)
    return ids


@pytest.mark.parametrize("run_id", _former_false_alarms())
def test_former_false_alarms_no_longer_trigger_a_repair(run_id):
    mission_id, k = run_id.split("#")
    m = next(x for x in load_missions(mission_id.split("_")[0]) if x.id == mission_id)
    base = Scenario(name=m.id, map=m.grid, drone=m.drone, contracts=m.contracts,
                    plan=m.reference_plan.actions, seed=0)
    nominal = run_scenario(base, "no_monitor")
    _, event = random_event(random.Random(f"aegis-runtime-0-{mission_id}-{k}"), m, nominal, int(k))
    sc = base.with_events([event])
    aegis, blind = run_scenario(sc, "aegis"), run_scenario(sc, "no_monitor")
    assert blind.metrics.actual_violations == 0          # flying on really was safe ...
    assert not aegis.repair_triggered                    # ... and AEGIS no longer thinks otherwise
    assert _flown(aegis) == _flown(blind)


def _state_view(s):
    return (s.position, s.touched, s.status, s.step, round(s.battery, 6), s.inspected)


def test_remaining_path_equals_what_the_simulator_then_flies():
    """Random plans, stopped at a random tick (mid-leg, on arrival or before an inspection): the
    trace the monitor checks from there is, state for state, what the simulator then executes."""
    missions = load_missions(limit=4)
    rng = random.Random("remaining-path")
    phases = set()
    for _ in range(400):
        m = rng.choice(missions)
        _, plan = random_plan(rng, m)
        total = len(GridSimulator(World(grid=m.grid), m.drone, plan).run_to_end())
        sim = GridSimulator(World(grid=m.grid), m.drone, plan)
        for _ in range(rng.randrange(total)):
            sim.tick()
        head = sim.head_progress
        phases.add(head.phase if head else None)
        k = len(sim.executed)
        trace = build_trace(Plan(actions=sim.remaining), m.grid, m.drone, initial=sim.state, first_step=k, head=head)
        paths = sim.remaining_path()
        rest = sim.run_to_end()
        assert [_state_view(s) for s in trace.states[1:]] == [_state_view(r.state) for r in rest]
        # and the shared ActionPaths themselves, tick for tick: arrive / (cell, touched) / inspect
        expected = []
        for p in paths:
            expected += [("arrive",)] * p.arrive_tick + list(p.cells) + [("inspect",)] * p.inspect
        actual, prev = [], trace.states[0].position
        for r in rest:
            s = r.state
            if s.status.value == "inspecting":
                actual.append(("inspect",))
            elif s.position == prev:
                actual.append(("arrive",))
            else:
                actual.append((s.position, s.touched))
            prev = s.position
        assert actual == expected
    assert {"fly", "arrive", "inspect"} <= phases  # every kind of mid-action stop was exercised


def test_monitor_with_random_mid_leg_events_flies_the_same_cells_as_no_monitor():
    """Safe reference plans + an event that changes nothing at a random tick: AEGIS must neither
    repair nor deviate from the drone's original path."""
    rng = random.Random("mid-leg-events")
    checked = 0
    for m in load_missions(limit=10):
        nominal = run_scenario(Scenario(name=m.id, map=m.grid, drone=m.drone, contracts=m.contracts,
                                        plan=m.reference_plan.actions), "no_monitor")
        for _ in range(3):
            tick = rng.randint(1, len(nominal.ticks) - 1)
            event = (BatteryDrainChange(tick=tick, multiplier=1.0) if rng.random() < 0.5 or not m.grid.restricted_zones
                     else ZoneOpens(tick=tick, zone_id=rng.choice(m.grid.restricted_zones).id))
            sc = Scenario(name=m.id, map=m.grid, drone=m.drone, contracts=m.contracts,
                          plan=m.reference_plan.actions, events=[event])
            aegis, blind = run_scenario(sc, "aegis"), run_scenario(sc, "no_monitor")
            assert not aegis.repair_triggered, (m.id, event)
            assert _flown(aegis) == _flown(blind)
            checked += 1
    assert checked == 120


def test_head_progress_is_validated():
    with pytest.raises(ValueError):
        HeadProgress(leg=(), phase="fly")
    with pytest.raises(ValueError):
        HeadProgress(leg=(((1, 1), ()),), phase="arrive")
    with pytest.raises(ValueError):
        HeadProgress(phase="done")
    # without head progress, remaining_path is plain straight lines from the given cell
    assert [p.cells for p in remaining_path((0, 0), LEG)] == [(((0, 1), ()), ((1, 1), ()), ((1, 2), ()))]
