"""Unit tests: runtime monitor, resume/fallback, metrics and the two runtime baselines."""

from __future__ import annotations

import random

import pytest

from aegis.core.errors import UnconfirmedContractsError
from aegis.core.mission import Mission
from aegis.core.plan import Plan
from aegis.runtime.events import ObstacleAppears, ZoneCloses, load_scenario
from aegis.runtime.monitor import (
    AEGIS,
    NO_MONITOR,
    PREFLIGHT_ONLY,
    MissionOutcome,
    RuntimeMonitor,
    run_aegis,
    run_no_monitor,
    run_preflight_only,
    run_scenario,
)
from aegis.runtime.resume import DecisionKind
from aegis.verifier.trace_builder import build_trace
from tests.helpers import GOOD_PLAN, move


def sc(name):
    return load_scenario(name)


def assert_history_untouched(run):
    """Steps executed before a repair are never changed: each repair's 'remaining_before' is exactly
    what was left of the as-flown plan, and the as-flown prefix before the first repair is the original."""
    if not run.repairs:
        assert run.executed == run.original_plan[: len(run.executed)]
        return
    first = run.repairs[0]
    done_before = len(run.original_plan) - len(first.remaining_before)
    assert run.executed[:done_before] == run.original_plan[:done_before]


def assert_safe(run):
    m = run.metrics
    assert run.actual_violations == [] and m.actual_violations == 0
    assert m.battery_reserve is None or m.battery_min >= m.battery_reserve - 1e-9


# ----------------------------------------------------------------------------- the six scenarios


def test_obstacle_on_future_step_detected_early_detoured_and_completed():
    run = run_aegis(sc("obstacle_on_route"))
    m = run.metrics
    (det,) = run.detections
    assert det.trigger == "event" and det.tick == 4 and det.contract_type == "obstacle_avoidance"
    assert det.violating_step == 1 and det.detection_lead_steps == 2 and det.detection_lead_ticks == 6
    # caught before reaching it: the drone would have entered (3,6) at tick 4 + 6 = 10
    assert (3, 6) not in [t.state.position for t in run.ticks]
    (rep,) = run.repairs
    assert rep.decision == DecisionKind.RESUME and rep.status == "accepted" and rep.methods == ["search"]
    assert m.outcome == MissionOutcome.COMPLETED and m.repair_success is True
    assert m.checkpoints_done == ["C1", "C2"] and m.extra_battery_used == 2
    assert_safe(run)
    assert_history_untouched(run)


def test_zone_closes_over_route_is_repaired_and_mission_completes():
    run = run_aegis(sc("zone_closes_on_route"))
    m = run.metrics
    assert run.detections[0].contract_name == "no_fly_zone" and "Z1" in run.detections[0].reason
    assert run.detections[0].detection_lead_ticks > 0
    assert m.outcome == MissionOutcome.COMPLETED and m.repair_methods == ["search"]
    flown = {c for t in run.ticks for c in (t.state.position, *t.state.touched)}
    assert not flown & {(7, 2), (7, 3), (5, 3), (6, 3), (5, 4), (6, 4)}
    assert_safe(run)
    assert_history_untouched(run)


def test_zone_over_checkpoint_skips_it_with_reason_and_reports_partial():
    run = run_aegis(sc("zone_closes_over_checkpoint"))
    m = run.metrics
    assert m.outcome == MissionOutcome.PARTIAL
    assert m.checkpoints_planned == ["C1", "C2"] and m.checkpoints_done == ["C1"]
    (skip,) = m.checkpoints_skipped
    assert skip.id == "C2" and "inside restricted zone Z2" in skip.reason and skip.tick == 4
    assert "C2" in m.message and "Z2" in m.message
    assert run.repairs[0].skipped == ["C2"]
    assert_safe(run)


def test_battery_drain_increase_keeps_the_reserve():
    run = run_aegis(sc("battery_drain_increase"))
    m = run.metrics
    assert m.violation_detected and run.detections[0].contract_type == "battery_reserve"
    assert m.outcome in (MissionOutcome.COMPLETED, MissionOutcome.RETURNED_TO_BASE)
    assert m.battery_reserve == 10 and m.battery_min >= 10
    assert_safe(run)
    # without the monitor the same drain breaks the reserve
    assert "battery_reserve" in run_no_monitor(sc("battery_drain_increase")).metrics.actual_violation_kinds


def test_event_far_from_route_triggers_no_repair():
    run = run_aegis(sc("event_far_from_route"))
    m = run.metrics
    assert [e.fired for e in run.events] == [True, True, True]
    assert all(e.remaining_plan_affected is False and not e.repair_triggered for e in run.events)
    assert run.detections == [] and run.repairs == [] and m.repairs_triggered == 0 and m.repair_success is None
    assert m.outcome == MissionOutcome.COMPLETED and run.executed == run.original_plan
    assert_safe(run)


def test_repair_impossible_falls_back_to_return_to_base():
    run = run_aegis(sc("repair_impossible"))
    m = run.metrics
    (rep,) = run.repairs
    assert rep.status == "rejected" and rep.decision == DecisionKind.RETURN_TO_BASE
    assert rep.attempts == 3 and rep.methods[-1] == "fallback_astar"
    assert m.outcome == MissionOutcome.RETURNED_TO_BASE and m.repair_success is False
    assert run.ticks[-1].state.position == (0, 0) and m.checkpoints_done == ["C1"]
    assert [s.id for s in m.checkpoints_skipped] == ["C2"] and "returned to base" in m.checkpoints_skipped[0].reason
    assert_safe(run)


def test_repair_impossible_and_no_way_home_holds_and_asks_for_operator():
    base = sc("repair_impossible")
    walled = base.with_events([*base.events, ZoneCloses(tick=8, zone_id="ZB", cells=[(1, 0), (0, 1), (1, 1)])])
    run = run_aegis(walled)
    m = run.metrics
    assert m.outcome == MissionOutcome.HOLDING and m.operator_needed
    assert "operator needed" in m.message and "no safe route back to base" in m.message
    assert run.repairs[-1].decision == DecisionKind.HOLD and run.repairs[-1].remaining_after == []
    assert m.ticks == 8  # stopped where it was when the problem was found; never flew an unsafe plan
    assert_safe(run)


# ----------------------------------------------------------------------------- determinism


@pytest.mark.parametrize("name", ["obstacle_on_route", "event_far_from_route", "repair_impossible"])
def test_same_seed_same_run(name):
    a, b = run_aegis(sc(name)), run_aegis(sc(name))
    assert a.deterministic_view() == b.deterministic_view()


def test_different_seed_changes_noisy_runs():
    s = sc("event_far_from_route")
    assert s.battery_noise > 0
    a, b = run_aegis(s), run_aegis(s, seed=s.seed + 1)
    assert a.metrics.battery_final != b.metrics.battery_final


# ----------------------------------------------------------------------------- baselines


@pytest.mark.parametrize("name, kind", [
    ("obstacle_on_route", "collision"),
    ("zone_closes_on_route", "restricted_zone"),
    ("zone_closes_over_checkpoint", "restricted_zone"),
])
def test_baselines_violate_where_aegis_does_not(name, kind):
    for runner in (run_no_monitor, run_preflight_only):
        run = runner(sc(name))
        assert kind in run.metrics.actual_violation_kinds, runner.__name__
        assert not run.metrics.violation_detected and run.repairs == []
    assert_safe(run_aegis(sc(name)))


def test_no_monitor_crash_ends_the_flight():
    run = run_no_monitor(sc("obstacle_on_route"))
    assert run.metrics.outcome == MissionOutcome.CRASHED
    assert run.actual_violations[-1].cell == (3, 6) and run.metrics.ticks == 10


def test_preflight_only_refuses_a_plan_that_fails_before_takeoff(grid):
    bad = Plan(actions=[move(7, 0), move(5, 4), *GOOD_PLAN.actions])  # step 1 ends inside R1
    s = sc("event_far_from_route")
    pre = RuntimeMonitor(grid, s.contracts, bad, approach=PREFLIGHT_ONLY).run()
    assert pre.metrics.outcome == MissionOutcome.NOT_STARTED and pre.metrics.ticks == 0
    blind = RuntimeMonitor(grid, s.contracts, bad, approach=NO_MONITOR).run()
    assert "restricted_zone" in blind.metrics.actual_violation_kinds
    fixed = RuntimeMonitor(grid, s.contracts, bad, approach=AEGIS).run()  # AEGIS repairs before take-off
    assert fixed.detections[0].trigger == "preflight" and fixed.metrics.outcome == MissionOutcome.COMPLETED
    assert_safe(fixed)


def test_metrics_cover_the_evaluation_fields():
    m = run_aegis(sc("obstacle_on_route")).metrics
    nominal = build_trace(Plan(actions=sc("obstacle_on_route").plan), sc("obstacle_on_route").grid)
    assert m.planned_battery_used == 100 - nominal.final.battery == 30
    assert m.battery_used == m.planned_battery_used + m.extra_battery_used
    assert m.repair_attempts == 1 and m.repair_latency_s >= 0 and m.repair_llm_calls == 0
    for field in ("violation_detected", "detection_lead_steps", "repair_success", "repair_methods",
                  "outcome", "checkpoints_done", "checkpoints_planned", "extra_battery_used"):
        assert field in m.model_dump()
    with pytest.raises(ValueError):
        run_scenario(sc("obstacle_on_route"), "magic")


def test_for_mission_requires_confirmed_contracts(grid):
    s = sc("obstacle_on_route")
    m = Mission(instruction="x", grid=grid, contracts=s.contracts)
    with pytest.raises(UnconfirmedContractsError):
        RuntimeMonitor.for_mission(m, s.to_plan(), s.events)
    m.confirm_contracts()
    assert RuntimeMonitor.for_mission(m, s.to_plan(), s.events).run().metrics.outcome == MissionOutcome.COMPLETED


# ----------------------------------------------------------------------------- property test


def test_aegis_never_violates_under_random_single_events():
    """One random obstacle or zone at a random tick: whatever happens (repair, skip, return, hold),
    AEGIS never actually enters a blocked cell or breaks the reserve, while it is not already in
    the blocked area when the event fires."""
    base = sc("obstacle_on_route")
    nominal = build_trace(base.to_plan(), base.grid)
    rng = random.Random(11)
    protected = {base.grid.base, *(c.pos for c in base.grid.checkpoints)}
    ran = affected = 0
    while ran < 60:
        tick = rng.randint(1, len(nominal) - 2)
        here = nominal[tick]
        here_cells = {here.position, *here.touched}
        if rng.random() < 0.5:
            cell = (rng.randrange(8), rng.randrange(8))
            if cell in protected | here_cells or base.grid.is_obstacle(cell):
                continue
            event = ObstacleAppears(tick=tick, cell=cell)
        else:
            x, y = rng.randrange(7), rng.randrange(7)
            cells = [(x, y), (x + 1, y), (x, y + 1), (x + 1, y + 1)][: rng.randint(1, 4)]
            if set(cells) & here_cells or base.grid.base in cells:
                continue
            event = ZoneCloses(tick=tick, zone_id="ZR", cells=cells)
        scenario = base.with_events([event])
        run = run_aegis(scenario)
        assert_safe(run)
        # No false alarms, no misses: AEGIS repairs exactly when flying on blindly would violate.
        blind = run_no_monitor(scenario)
        assert bool(run.repairs) == bool(blind.actual_violations), event
        affected += bool(run.repairs)
        assert_history_untouched(run)
        assert run.metrics.outcome in (MissionOutcome.COMPLETED, MissionOutcome.PARTIAL,
                                       MissionOutcome.RETURNED_TO_BASE, MissionOutcome.HOLDING)
        ran += 1
    assert affected >= 10  # the random events really do hit the route often enough to matter


# ----------------------------------------------------------------------------- contract adaptations


def test_skipped_checkpoint_records_contract_adaptations_for_review():
    s = sc("zone_closes_over_checkpoint")
    run = run_aegis(s)
    assert run.operator_review_needed and run.metrics.operator_review_needed
    by_name = {a.contract_name: a for a in run.contract_adaptations}
    zone, cov, seq = by_name["no_fly_zone"], by_name["coverage"], by_name["sequence(C1<C2)"]
    assert (zone.kind, cov.kind, seq.kind) == ("tightening", "relaxation", "relaxation")
    assert zone.change == "modified" and zone.adapted.zones == ["R1", "Z2"] and "Z2" in zone.why
    assert zone.original == s.contracts[0]                       # exactly the confirmed contract
    assert cov.change == "modified" and cov.adapted.checkpoints == ["C1"] and cov.original.checkpoints is None
    assert "C2" in cov.why and "Z2" in cov.why
    assert seq.change == "dropped" and seq.adapted is None and seq.original.order == ["C1", "C2"]
    assert all(a.tick == 4 for a in run.contract_adaptations)
    assert run.metrics.contract_adaptations == 3


def test_closed_and_opened_zones_are_recorded_even_without_a_repair():
    run = run_aegis(sc("event_far_from_route"))
    assert run.repairs == [] and run.operator_review_needed  # R1 opening removed a zone: a relaxation
    assert [(a.tick, a.what, a.kind) for a in run.contract_adaptations] == [
        (9, "zones: ['R1'] -> ['R1', 'Z3']", "tightening"),
        (12, "zones: ['R1', 'Z3'] -> ['Z3']", "relaxation"),
    ]
    assert (run.metrics.contract_tightenings, run.metrics.contract_relaxations) == (1, 1)


def test_a_closed_zone_alone_is_a_tightening_and_needs_no_review():
    s = sc("event_far_from_route")
    run = run_aegis(s.with_events([e for e in s.events if e.type == "zone_closes"]))
    assert [(a.change, a.kind) for a in run.contract_adaptations] == [("modified", "tightening")]
    assert not run.operator_review_needed and not run.metrics.operator_review_needed
    assert (run.metrics.contract_adaptations, run.metrics.contract_tightenings) == (1, 1)
    # the same holds when the closed zone forces a repair: recorded, repaired, not flagged
    run = run_aegis(sc("zone_closes_on_route"))
    assert run.repair_triggered and run.contract_adaptations
    assert all(a.kind == "tightening" for a in run.contract_adaptations) and not run.operator_review_needed


def test_adaptation_kind_rules():
    from aegis.contracts.templates import NoFlyZone, Sequencing, WaypointCoverage
    from aegis.runtime.monitor import adaptation_kind

    assert adaptation_kind("added", None, NoFlyZone(zones=["Z9"])) == "tightening"
    assert adaptation_kind("dropped", Sequencing(order=["A", "B"]), None) == "relaxation"
    assert adaptation_kind("modified", NoFlyZone(zones=["R1"]), NoFlyZone(zones=["R1", "Z2"])) == "tightening"
    assert adaptation_kind("modified", NoFlyZone(zones=["R1", "Z2"]), NoFlyZone(zones=["Z2"])) == "relaxation"
    assert adaptation_kind("modified", NoFlyZone(zones=["R1"]), NoFlyZone(zones=["Z2"])) == "relaxation"  # swap
    assert adaptation_kind("modified", WaypointCoverage(checkpoints=["C1", "C2"]),
                           WaypointCoverage(checkpoints=["C1"])) == "relaxation"
    assert adaptation_kind("modified", Sequencing(order=["A", "B", "C"]), Sequencing(order=["A", "C"])) == "relaxation"


def test_return_to_base_fallback_records_the_contracts_it_stops_checking():
    run = run_aegis(sc("repair_impossible"))
    assert run.operator_review_needed
    assert {(a.contract_name, a.change) for a in run.contract_adaptations} == {
        ("coverage", "dropped"), ("sequence(C1<C2)", "dropped")}
    assert all("returning to base" in a.why for a in run.contract_adaptations)
    assert all(a.kind == "relaxation" for a in run.contract_adaptations)


def test_no_adaptation_means_no_review_flag():
    for name in ("obstacle_on_route", "battery_drain_increase"):
        run = run_aegis(sc(name))
        assert run.contract_adaptations == [] and not run.operator_review_needed


def test_confirmed_contracts_and_hash_are_never_overwritten(grid):
    s = sc("zone_closes_over_checkpoint")
    m = Mission(instruction="x", grid=grid, contracts=s.contracts)
    m.confirm_contracts()
    before_contracts, before_hash = [c.model_dump() for c in m.contracts], m.confirmed_contracts_hash
    monitor = RuntimeMonitor.for_mission(m, s.to_plan(), s.events)
    run = monitor.run()
    assert run.contract_adaptations  # the run did adapt contracts...
    assert [c.model_dump() for c in m.contracts] == before_contracts  # ...but only its own copies
    assert m.confirmed_contracts_hash == before_hash == m.contracts_hash() and m.contracts_confirmed
    assert monitor.contracts == s.contracts


def test_messages_stream_adaptations_in_order():
    msgs = []
    run_aegis(sc("zone_closes_over_checkpoint"), on_message=msgs.append)
    types = [m["type"] for m in msgs]
    assert types[0] == "state" and types[-1] == "outcome"
    assert types.index("event") < types.index("contract_adapted") < types.index("detection")
    assert types.index("checkpoint_skipped") < types.index("repair_result")
    assert msgs[-1]["operator_review_needed"] is True
    assert sum(t == "state" for t in types) == msgs[-1]["tick"] + 1  # one per tick, plus tick 0


# ----------------------------------------------------------------------------- separate flags, scenario drone


@pytest.mark.parametrize("name, repaired, review", [
    ("obstacle_on_route", True, False),            # repair, no contract change
    ("event_far_from_route", False, True),         # contract change (zones), no repair
    ("zone_closes_over_checkpoint", True, True),   # both
])
def test_repair_triggered_and_review_flag_are_separate(name, repaired, review):
    run = run_aegis(sc(name))
    assert (run.repair_triggered, run.operator_review_needed) == (repaired, review)
    assert (run.metrics.repair_triggered, run.metrics.operator_review_needed) == (repaired, review)


def test_battery_scenarios_carry_their_own_drone_and_evaluation_uses_it():
    for name in ("battery_drain_increase", "repair_impossible"):
        s = sc(name)
        assert s.drone.battery_capacity == 50
        run = run_aegis(s)
        assert run.metrics.battery_start == 50 and run.metrics.battery_reserve == 10
    assert sc("obstacle_on_route").drone.battery_capacity == 100  # no drone block: the default drone
