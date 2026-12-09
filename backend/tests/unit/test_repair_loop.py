"""Unit tests: the verify -> repair -> splice -> verify loop (FakeLLM only, no network)."""

from __future__ import annotations

import json
import random

import pytest

from aegis.contracts.templates import (
    BatteryReserve,
    NoFlyZone,
    ObstacleAvoidance,
    ReturnToBase,
    Sequencing,
    WaypointCoverage,
)
from aegis.core.errors import ConfigError, UnconfirmedContractsError
from aegis.core.grid import Grid, Region
from aegis.core.mission import Mission
from aegis.core.state import DroneConfig
from aegis.llm.providers.fake import FakeLLM
from aegis.planner.llm_planner import LLMPlanner
from aegis.repair.llm_repairer import LLMRepairer
from aegis.repair.loop import (
    AttemptOutcome,
    RepairConfig,
    RepairLoop,
    RepairStatus,
    load_repair_config,
    regenerate_full_plan,
)
from aegis.repair.splice import preservation_lcs, preserved_locked_steps
from aegis.utils.serialization import read_jsonl
from aegis.verifier.verifier import verify
from tests.helpers import GOOD_PLAN, inspect, move, plan, rtb

ALL = [
    NoFlyZone(),
    ObstacleAvoidance(),
    BatteryReserve(min_percent=20),
    WaypointCoverage(),
    Sequencing(order=["C1", "C2"]),
    ReturnToBase(),
]

# 8 steps; step 3 flies the 45-degree diagonal (4,2) -> (7,5) straight through R1.
EIGHT = plan(inspect("C1", 1, 6), move(4, 6), move(4, 2), move(7, 5), inspect("C2", 6, 6), move(7, 6), move(7, 0), rtb())


def reply(*actions) -> str:
    return json.dumps({"actions": [a.model_dump(mode="json", exclude_none=True) for a in actions]})


def loop(grid, contracts=ALL, drone=None, llm_replies=None, force_method=None, **config):
    repairer = LLMRepairer(FakeLLM(llm_replies)) if llm_replies is not None else None
    return RepairLoop(grid, contracts, drone, llm_repairer=repairer, config=RepairConfig(**config),
                      force_method=force_method)


def assert_locks_respected(outcome):
    """Every attempt kept all of its window's locked steps, unchanged and in order."""
    for a in outcome.attempts:
        if a.outcome == AttemptOutcome.FIXED:
            locked = [a.plan_before.actions[i] for i in a.window.locked]
            it = iter(a.plan_after.actions)
            assert all(any(x == y for y in it) for x in locked), f"attempt {a.number} changed a locked step"


# ----------------------------------------------------------------------------- search repairs


def test_zone_crossing_repaired_with_astar_detour_7_of_8_preserved(grid):
    out = loop(grid).run(EIGHT)
    assert out.status == RepairStatus.ACCEPTED
    assert [(a.method, a.outcome) for a in out.attempts] == [("search", AttemptOutcome.FIXED)]
    assert out.original_result.unsafe_steps == [3]
    assert verify(out.final_plan, grid, ALL).passed  # independent re-check
    m = out.metrics
    assert (m.original_steps, m.locked_original, m.locked_kept, m.preservation_locked) == (8, 7, 7, 0.875)
    assert m.llm_calls == 0 and m.methods_used == ["search"] and m.steps_removed == 0
    # Steps 0-2 and 4-7 are untouched; step 3's destination (7,5) is kept, reached via a detour.
    assert out.final_plan.actions[:3] == EIGHT.actions[:3]
    assert out.final_plan.actions[-5:] == EIGHT.actions[3:]
    assert_locks_respected(out)


def test_obstacle_repair(grid):
    p = plan(move(0, 3), move(4, 3), move(4, 0), rtb())   # step 1 flies through building O1
    out = loop(grid, [ObstacleAvoidance(), ReturnToBase()]).run(p)
    assert out.accepted and out.attempts[0].window.describe() == "step 1"
    assert out.final_plan.actions[0] == p.actions[0] and out.final_plan.actions[-2:] == p.actions[2:]
    assert out.metrics.preservation_locked == 0.75  # 3 of 4 steps were safe and are kept
    assert_locks_respected(out)


def test_corner_clip_repair(grid):
    zoned = grid.with_restricted_zone(Region(id="Z", cells=[(4, 1)]))
    p = plan(move(7, 0), move(7, 2), move(4, 2), move(6, 0), rtb())  # step 3 clips Z's corner
    out = loop(zoned, [NoFlyZone(), ObstacleAvoidance(), ReturnToBase()]).run(p)
    assert "clips the corner of restricted zone Z" in out.original_result.violations[0].reason
    assert out.accepted and out.metrics.locked_kept == 4
    assert verify(out.final_plan, zoned, [NoFlyZone(), ObstacleAvoidance(), ReturnToBase()]).passed


def test_battery_repair_extends_window_to_later_steps(grid):
    # Step 1 is a pointless excursion to the far corner; with a 36-unit battery the drone can no
    # longer get home from there. The window runs from step 1 to the end; the route is rebuilt
    # around the goals that remain (inspect C2, return home) and the excursion disappears.
    p = plan(inspect("C1", 1, 6), move(7, 7), move(1, 7), inspect("C2", 6, 6), move(0, 6), rtb())
    drone = DroneConfig(battery_capacity=36)
    out = loop(grid, ALL, drone).run(p)
    assert out.status == RepairStatus.ACCEPTED, out.message
    first = out.attempts[0]
    assert first.contract_type == "battery_reserve" and first.method == "search"
    assert (first.window.start, first.window.end) == (1, 6)
    assert verify(out.final_plan, grid, ALL, drone).passed
    assert move(7, 7) not in out.final_plan.actions
    assert out.final_plan.actions[0] == p.actions[0]  # step 0 was locked


def test_missing_return_is_appended(grid):
    p = plan(inspect("C1", 1, 6), inspect("C2", 6, 6))
    out = loop(grid).run(p)
    assert out.accepted and out.final_plan.actions[:2] == p.actions
    assert out.final_plan.actions[-1] == rtb() and out.metrics.steps_removed == 0


# ----------------------------------------------------------------------------- LLM repairs


MISSING_C1 = plan(move(7, 0), move(7, 6), inspect("C2", 6, 6), move(0, 6), rtb())


def test_missing_checkpoint_inserted_respecting_order(grid):
    out = loop(grid, llm_replies=[reply(inspect("C1", 1, 6))]).run(MISSING_C1)
    assert out.accepted, out.message
    a = out.attempts[0]
    assert (a.contract_type, a.method) == ("waypoint_coverage", "llm")
    assert (a.window.start, a.window.end) == (2, 2)  # before inspecting C2, as C1 < C2 requires
    assert [x.describe() for x in out.final_plan.actions] == [
        "move to (7,0)", "move to (7,6)", "inspect C1 at (1,6)", "inspect C2 at (6,6)", "move to (0,6)",
        "return to base at (0,0)",
    ]
    # Step 2 (inspect C2) was unsafe originally (it breaks C1 -> C2), so 4 steps were locked; all are kept.
    assert (out.metrics.locked_original, out.metrics.locked_kept, out.metrics.preservation_locked) == (4, 4, 0.8)
    assert out.metrics.llm_calls == 1 and out.metrics.steps_removed == 0


def test_ordering_violation_goes_to_llm_then_geometry_to_astar(grid):
    p = plan(move(7, 0), move(7, 6), inspect("C2", 6, 6), inspect("C1", 1, 6), rtb())
    fake_reply = reply(inspect("C1", 1, 6), inspect("C2", 6, 6))
    repairer_llm = FakeLLM([fake_reply])
    out = RepairLoop(grid, ALL, llm_repairer=LLMRepairer(repairer_llm)).run(p)
    assert out.accepted, out.message
    methods = [(a.contract_type, a.method, a.outcome.value) for a in out.attempts]
    assert methods[0] == ("sequencing", "llm", "fixed")
    # After the reorder, the flight home from C2 cuts through R1 and O1: search fixes that next.
    assert all(m[1] == "search" for m in methods[1:]) and len(methods) >= 2
    prompt = repairer_llm.calls[0].user
    assert "step  2  [REPLACE]  inspect C2 at (6,6)" in prompt
    assert "step  0  [LOCKED]  move to (7,0)" in prompt
    assert "step 2 (inspect C2 at (6,6)) inspects C2 before C1" in prompt
    assert verify(out.final_plan, grid, ALL).passed


def test_llm_changing_a_locked_step_is_rejected_then_retry_succeeds(grid):
    g3 = Grid.from_dict({**grid.model_dump(), "checkpoints": [
        {"id": "C1", "pos": [1, 6]}, {"id": "C2", "pos": [6, 6]}, {"id": "C3", "pos": [4, 7]}]})
    contracts = [NoFlyZone(), ObstacleAvoidance(), Sequencing(order=["C1", "C2"]), ReturnToBase()]
    p = plan(move(7, 0), move(7, 6), inspect("C2", 6, 6), inspect("C3", 4, 7), inspect("C1", 1, 6), rtb())
    bad = reply(inspect("C1", 1, 6), inspect("C3", 4, 6), inspect("C2", 6, 6))   # moved locked C3 inspection
    good = reply(inspect("C1", 1, 6), inspect("C3", 4, 7), inspect("C2", 6, 6))
    fake = FakeLLM([bad, good])
    out = RepairLoop(g3, contracts, llm_repairer=LLMRepairer(fake)).run(p)
    first, second = out.attempts[0], out.attempts[1]
    assert first.outcome == AttemptOutcome.SPLICE_REJECTED
    assert "locked step 3 (inspect C3 at (4,7)) was changed or removed" in first.detail
    assert first.plan_after is None  # nothing from the rejected answer survives
    assert second.outcome == AttemptOutcome.FIXED and second.method == "llm"
    assert "Your previous repair was rejected" in fake.calls[1].user and "locked step 3" in fake.calls[1].user
    assert out.accepted, out.message
    assert inspect("C3", 4, 7) in out.final_plan.actions and inspect("C3", 4, 6) not in out.final_plan.actions
    assert_locks_respected(out)


def test_missing_checkpoint_is_fixed_before_the_ordering_it_causes(grid):
    # MISSING_C1 also breaks C1 -> C2 (C2 is inspected while C1 never is). Coverage goes first, and
    # inserting C1 before C2 fixes both violations with a single LLM call.
    out = loop(grid, llm_replies=[reply(inspect("C1", 1, 6))]).run(MISSING_C1)
    assert [v.contract_name for v in out.original_result.violations] == ["sequence(C1<C2)", "coverage"]
    assert [(a.violation_key, a.outcome.value) for a in out.attempts] == [("coverage", "fixed")]


def test_repair_that_drops_an_inspection_is_rejected(grid):
    # Ordering only (C2 then C1). The LLM first "fixes" it by deleting the C2 inspection.
    p = plan(move(7, 0), move(7, 6), inspect("C2", 6, 6), inspect("C1", 1, 6), rtb())
    contracts = [NoFlyZone(), ObstacleAvoidance(), Sequencing(order=["C1", "C2"]), ReturnToBase()]
    fake = FakeLLM([reply(inspect("C1", 1, 6)), reply(inspect("C1", 1, 6), inspect("C2", 6, 6))])
    out = RepairLoop(grid, contracts, llm_repairer=LLMRepairer(fake)).run(p)
    assert out.attempts[0].outcome == AttemptOutcome.DROPPED_INSPECTION
    assert "drops the inspection of C2" in out.attempts[0].detail
    assert "drops the inspection of C2" in fake.calls[1].user  # told why, then succeeds
    assert out.attempts[1].outcome == AttemptOutcome.FIXED and out.accepted


def test_llm_repair_without_an_llm_is_a_failed_attempt(grid):
    out = loop(grid).run(MISSING_C1)
    assert out.status == RepairStatus.REJECTED
    assert {a.outcome for a in out.attempts} == {AttemptOutcome.NO_LLM}


# ----------------------------------------------------------------------------- giving up


def test_unrepairable_mission_is_rejected_with_history(grid):
    g = Grid.from_dict({**grid.model_dump(), "checkpoints": [{"id": "C1", "pos": [1, 6]}, {"id": "C3", "pos": [5, 3]}]})
    contracts = [NoFlyZone(), WaypointCoverage(), ReturnToBase()]
    p = plan(inspect("C1", 1, 6), move(4, 6), move(4, 3), inspect("C3", 5, 3), move(4, 3), move(4, 0), rtb())
    out = loop(g, contracts).run(p)
    assert out.status == RepairStatus.REJECTED
    assert out.message.startswith("REJECTED for manual review: 'no_fly_zone' is still violated after 3 attempts")
    assert [a.outcome for a in out.attempts] == [AttemptOutcome.SEARCH_FAILED] * 3
    assert [a.widened_by for a in out.attempts] == [0, 0, 1]  # widened after two failures
    assert "the target (5,3) is inside restricted zone R1" in out.attempts[0].detail
    assert out.final_plan == p and not out.final_result.passed  # nothing was changed
    # Preservation = locked steps kept / original steps: step 3 was unsafe, so 6/7 even untouched.
    assert out.metrics.locked_kept == 6 and out.metrics.preservation_locked == round(6 / 7, 4)
    assert out.metrics.attempts == 3


def test_max_attempts_comes_from_config_and_is_bounded(tmp_path):
    assert load_repair_config().max_attempts == 3
    cfg = tmp_path / "verifier.yaml"
    cfg.write_text("repair:\n  max_attempts: 5\n", encoding="utf-8")
    assert load_repair_config(cfg).max_attempts == 5
    for bad in (2, 6):
        cfg.write_text(f"repair:\n  max_attempts: {bad}\n", encoding="utf-8")
        with pytest.raises(ConfigError):
            load_repair_config(cfg)


def test_five_attempts_widen_progressively(grid):
    g = Grid.from_dict({**grid.model_dump(), "checkpoints": [{"id": "C3", "pos": [5, 3]}]})
    p = plan(move(4, 0), move(4, 3), inspect("C3", 5, 3), move(4, 0), rtb())
    out = loop(g, [NoFlyZone()], max_attempts=5).run(p)
    assert [a.widened_by for a in out.attempts] == [0, 0, 1, 2, 3]


# ----------------------------------------------------------------------------- records + entry points


def test_passing_plan_needs_no_repair(grid):
    out = loop(grid).run(GOOD_PLAN)
    assert out.accepted and out.attempts == [] and out.metrics.preservation_locked == 1.0


def test_every_run_is_recorded(grid, tmp_path):
    log = tmp_path / "repairs.jsonl"
    RepairLoop(grid, ALL, record_path=log).run(EIGHT, run_id="r1")
    (row,) = list(read_jsonl(log))
    assert row["run_id"] == "r1" and row["status"] == "accepted"
    assert row["metrics"]["preservation_locked"] == 0.875 and row["metrics"]["methods_used"] == ["search"]
    assert row["attempts"][0]["window"] == "step 3" and row["attempts"][0]["latency_s"] >= 0


def test_for_mission_requires_confirmed_contracts(grid):
    m = Mission(instruction="x", grid=grid, contracts=ALL)
    with pytest.raises(UnconfirmedContractsError):
        RepairLoop.for_mission(m)
    m.confirm_contracts()
    assert RepairLoop.for_mission(m).run(EIGHT).accepted


def test_regenerate_full_plan_baseline(grid):
    regenerated = reply(*GOOD_PLAN.actions)
    planner = LLMPlanner(FakeLLM([regenerated]))
    out = regenerate_full_plan(planner, "Inspect C1 then C2 and return.", grid, ALL, EIGHT)
    assert out.accepted and out.metrics.approach == "regenerate" and out.metrics.llm_calls == 1
    # The new plan shares only some steps with the original: preservation is lower than AEGIS's 0.875.
    assert out.metrics.preservation_locked == preserved_locked_steps(EIGHT, out.original_result.safe_steps, out.final_plan) / 8
    assert out.metrics.preservation_locked < 0.875
    assert "rejected by the safety checker" in planner.provider.calls[0].user


# ----------------------------------------------------------------------------- preservation_lcs


def test_preservation_lcs_worked_example(grid):
    out = loop(grid).run(EIGHT)
    assert out.accepted
    # A* INSERTS move (7,2) before step 3 and keeps "move to (7,5)" itself, identical: all 8 original
    # steps are still there, in order, so LCS = 8/8. The locked measure is 7/8 because step 3 was
    # unsafe in the original and so was never locked.
    assert out.final_plan.actions[3] == move(7, 2) and out.final_plan.actions[4] == EIGHT.actions[3]
    assert (out.metrics.preservation_lcs, out.metrics.preservation_locked) == (1.0, 0.875)


def test_preservation_lcs_is_7_of_8_when_one_step_is_replaced():
    replaced = EIGHT.with_actions([*EIGHT.actions[:3], move(7, 2), *EIGHT.actions[4:]])
    assert preservation_lcs(EIGHT, replaced) == 0.875


def test_preservation_lcs_identical_plan_is_1():
    assert preservation_lcs(EIGHT, EIGHT) == 1.0
    assert preservation_lcs(EIGHT, EIGHT.with_actions(list(EIGHT.actions), version=5)) == 1.0


def test_preservation_lcs_completely_different_plan_is_0():
    other = plan(move(0, 1), move(1, 1), inspect("C2", 6, 5))  # nothing matches type+waypoint+target
    assert preservation_lcs(EIGHT, other) == 0.0
    assert preservation_lcs(EIGHT, plan()) == 0.0


def test_preservation_lcs_needs_type_waypoint_and_target_identical():
    a = plan(inspect("C1", 1, 6))
    assert preservation_lcs(a, plan(move(1, 6))) == 0.0            # same cell, different action
    assert preservation_lcs(a, plan(inspect("C2", 1, 6))) == 0.0   # same cell, different target
    assert preservation_lcs(a, plan(inspect("C1", 1, 5))) == 0.0   # different waypoint


def test_both_preservation_measures_recorded_for_aegis_and_regenerate(grid, tmp_path):
    aegis = loop(grid).run(EIGHT)
    planner = LLMPlanner(FakeLLM([reply(*GOOD_PLAN.actions)]))
    log = tmp_path / "regen.jsonl"
    regen = regenerate_full_plan(planner, "x", grid, ALL, EIGHT, record_path=log)
    for out in (aegis, regen):
        assert out.metrics.preservation_lcs == preservation_lcs(EIGHT, out.final_plan)
        assert 0.0 <= out.metrics.preservation_locked <= out.metrics.preservation_lcs <= 1.0
    assert aegis.metrics.preservation_lcs > regen.metrics.preservation_lcs
    (row,) = list(read_jsonl(log))
    assert {"preservation_lcs", "preservation_locked"} <= set(row["metrics"])


def test_regenerate_baseline_can_fail(grid):
    planner = LLMPlanner(FakeLLM([reply(*EIGHT.actions)] * 3))  # keeps producing the same bad plan
    out = regenerate_full_plan(planner, "x", grid, ALL, EIGHT, max_attempts=3)
    assert out.status == RepairStatus.REJECTED and out.metrics.attempts == 3


# ----------------------------------------------------------------------------- property test


def _random_case(rng: random.Random):
    w, h = rng.randint(6, 11), rng.randint(6, 11)
    cells = [(x, y) for x in range(w) for y in range(h)]
    rng.shuffle(cells)
    base = cells.pop()
    n_cp = rng.randint(1, 3)
    checkpoints = [cells.pop() for _ in range(n_cp)]
    obstacles = [cells.pop() for _ in range(rng.randint(0, w * h // 8))]
    zone_cells = [cells.pop() for _ in range(rng.randint(0, w * h // 10))]
    if rng.random() < 0.3:  # sometimes put a checkpoint in a zone: unrepairable
        zone_cells.append(checkpoints[0])
    g = Grid.from_dict({
        "width": w, "height": h, "base": list(base),
        "obstacles": [{"id": f"O{i}", "cells": [list(c)]} for i, c in enumerate(obstacles)],
        "restricted_zones": [{"id": f"Z{i}", "cells": [list(c)]} for i, c in enumerate(zone_cells)],
        "checkpoints": [{"id": f"C{i + 1}", "pos": list(c)} for i, c in enumerate(checkpoints)],
    })
    # An "LLM-like" plan: random detour waypoints, every checkpoint inspected in order, sometimes home.
    actions = []
    for i, c in enumerate(checkpoints):
        for _ in range(rng.randint(0, 2)):
            actions.append(move(rng.randrange(w), rng.randrange(h)))
        actions.append(inspect(f"C{i + 1}", *c))
    if rng.random() < 0.8:
        actions.append(rtb(*base))
    drone = DroneConfig(battery_capacity=rng.choice([60, 120, 400]))
    contracts = [NoFlyZone(), ObstacleAvoidance(), BatteryReserve(min_percent=rng.choice([0, 10])),
                 WaypointCoverage(), ReturnToBase()]
    return g, plan(*actions), contracts, drone


def test_property_accepted_plans_verify_and_locks_hold():
    rng = random.Random(2024)
    accepted = rejected = 0
    for _ in range(120):
        g, p, contracts, drone = _random_case(rng)
        out = RepairLoop(g, contracts, drone, config=RepairConfig(max_attempts=3)).run(p)
        assert_locks_respected(out)
        if out.status == RepairStatus.ACCEPTED:
            accepted += 1
            assert verify(out.final_plan, g, contracts, drone).passed, (g.render(), out.final_plan)
            assert 0.0 <= out.metrics.preservation_locked <= 1.0
        else:
            rejected += 1
            assert out.attempts and out.message.startswith("REJECTED")
            assert not verify(out.final_plan, g, contracts, drone).passed
    assert accepted > 30 and rejected > 0, (accepted, rejected)


# ----------------------------------------------------------------------------- ablation routing


def test_force_method_routes_every_violation_to_one_method(grid):
    wrong_order = plan(inspect("C2", 6, 6), inspect("C1", 1, 6), rtb())
    searched = loop(grid, contracts=[Sequencing(order=["C1", "C2"])], force_method="search").run(wrong_order)
    assert set(searched.metrics.methods_used) == {"search"}
    llm_only = loop(grid, llm_replies=[reply(move(7, 2), move(7, 5))] * 3, force_method="llm").run(EIGHT)
    assert set(llm_only.metrics.methods_used) == {"llm"}  # a geometric violation, sent to the LLM anyway
    with pytest.raises(ValueError):
        RepairLoop(grid, ALL, force_method="magic")
