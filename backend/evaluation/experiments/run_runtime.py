"""Runtime experiments: mid-flight events, AEGIS vs no_monitor vs preflight_only.

Two sources of runs, each flown under all three approaches in the same simulated world:

1. every scenario file in missions/runtime_events/ and missions/real_incidents/ (the latter are
   scenarios modelled on incident TYPES; they do not reproduce specific real incidents);
2. for every generated mission (missions/<tier>/), --events-per-mission runs of its verified
   reference plan with ONE random event each, drawn with a seeded RNG:
     obstacle_on_route   an obstacle on a cell the drone has yet to fly through
     obstacle_random     an obstacle on a random free cell
     zone_on_route       a 1x1 or 2x2 no-fly zone closing over a cell still ahead on the route
     zone_random         a 1x1 or 2x2 no-fly zone closing anywhere
     battery_drain       drain multiplier 1.1-2.0
     zone_opens          an existing zone opens (never makes anything unsafe; a false-alarm probe)
   The event tick is uniform over the nominal flight; the drone's current cell and the base are
   never used for a new obstacle or zone, and obstacles never land on a checkpoint (the map
   format forbids it; a zone may close over one).

False alarm: AEGIS triggered a repair in a run where the no_monitor run of the SAME world (same
plan, same event, same seed) finished without any actual violation.

Runtime repair uses search only unless --provider fake|ollama gives it an LLM repairer.

    python evaluation/experiments/run_runtime.py [--events-per-mission 5] [--tier all] [--limit N] [--seed 0] [--provider none]
"""

from __future__ import annotations

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from aegis.runtime.events import BatteryDrainChange, ObstacleAppears, Scenario, ZoneCloses, ZoneOpens, load_scenario  # noqa: E402
from aegis.runtime.monitor import APPROACHES, NO_MONITOR, RuntimeRun, run_scenario  # noqa: E402
from evaluation.common import (  # noqa: E402
    BACKEND, EvalMission, RunDir, done, llm_config, load_missions, make_provider, model_name, parser,
)
from evaluation.metrics.runtime_detection import lead_histogram, runtime_detection  # noqa: E402

SCENARIO_DIRS = {"scenario": BACKEND / "missions" / "runtime_events", "incident": BACKEND / "missions" / "real_incidents"}
EVENT_KINDS = ("obstacle_on_route", "obstacle_random", "zone_on_route", "zone_random", "battery_drain", "zone_opens")


def random_event(rng: random.Random, m: EvalMission, nominal: RuntimeRun, k: int):
    """(kind, event): one random event for mission `m`. A kind that is impossible here (nothing
    left ahead on the route) falls back to its random-cell variant, and the row says so."""
    g = m.grid
    ticks = nominal.ticks
    tick = rng.randint(1, max(1, len(ticks) - 2))
    here = ticks[tick - 1].state.position
    ahead = [c for t in ticks[tick:] for c in t.state.touched if c not in (here, g.base)]
    cps = {c.pos for c in g.checkpoints}
    blocked = {c for o in g.obstacles for c in o.cell_set()} | {here, g.base}
    free = [(x, y) for x in range(g.width) for y in range(g.height) if (x, y) not in blocked]
    ahead_ob = [c for c in ahead if c not in cps]  # the map forbids an obstacle on a checkpoint
    free_ob = [c for c in free if c not in cps]
    kind = rng.choice(EVENT_KINDS if g.restricted_zones else EVENT_KINDS[:-1])

    def square(centre):
        size = rng.choice([1, 2])
        cells = [(centre[0] + dx, centre[1] + dy) for dx in range(size) for dy in range(size)]
        cells = [c for c in cells if 0 <= c[0] < g.width and 0 <= c[1] < g.height and c not in (here, g.base)]
        return cells or [centre]

    if kind == "obstacle_on_route" and ahead_ob:
        return kind, ObstacleAppears(tick=tick, cell=rng.choice(ahead_ob), id=f"EVT{k}")
    if kind in ("obstacle_random", "obstacle_on_route"):
        return "obstacle_random", ObstacleAppears(tick=tick, cell=rng.choice(free_ob), id=f"EVT{k}")
    if kind == "zone_on_route" and ahead:
        return kind, ZoneCloses(tick=tick, zone_id=f"ZEVT{k}", cells=square(rng.choice(ahead)))
    if kind in ("zone_random", "zone_on_route"):
        return "zone_random", ZoneCloses(tick=tick, zone_id=f"ZEVT{k}", cells=square(rng.choice(free)))
    if kind == "battery_drain":
        return kind, BatteryDrainChange(tick=tick, multiplier=round(rng.uniform(1.1, 2.0), 2))
    return kind, ZoneOpens(tick=tick, zone_id=rng.choice(g.restricted_zones).id)


def _preexisting(reason: str, scenario: Scenario) -> bool:
    """The detection blames an obstacle/zone that was on the map before take-off (not one an event
    added). Kept to show that the mid-leg re-check defect (fixed: docs/runtime.md, "What the
    re-check covers") no longer produces false alarms."""
    ids = [r.id for r in scenario.grid.obstacles] + [z.id for z in scenario.grid.restricted_zones]
    return any(f" {i} at " in reason for i in ids)


def fly(scenario: Scenario, run_id: str, source: str, tier: str, event_type: str, repairer) -> list[dict]:
    runs = {a: run_scenario(scenario, a, llm_repairer=repairer) for a in APPROACHES}
    would_violate = runs[NO_MONITOR].metrics.actual_violations > 0
    rows = []
    for approach, run in runs.items():
        mt = run.metrics
        first = run.detections[0] if run.detections else None
        rows.append({
            "run_id": run_id, "source": source, "name": scenario.name, "tier": tier, "event_type": event_type,
            "event_tick": scenario.events[0].tick if scenario.events else None, "approach": approach,
            "outcome": mt.outcome.value, "actual_violations": mt.actual_violations,
            "violation_kinds": mt.actual_violation_kinds, "detections": mt.detections,
            "detection_lead_ticks": mt.detection_lead_ticks, "detection_lead_steps": mt.detection_lead_steps,
            "checkpoints_planned": len(mt.checkpoints_planned), "checkpoints_done": len(mt.checkpoints_done),
            "checkpoints_skipped": len(mt.checkpoints_skipped), "battery_min": round(mt.battery_min, 3),
            "extra_battery_used": round(mt.extra_battery_used, 3), "repairs_triggered": mt.repairs_triggered,
            "repair_triggered": mt.repair_triggered, "repair_success": mt.repair_success,
            "repair_methods": mt.repair_methods, "repair_llm_calls": mt.repair_llm_calls,
            "operator_review_needed": mt.operator_review_needed, "contract_adaptations": mt.contract_adaptations,
            "contract_tightenings": mt.contract_tightenings, "contract_relaxations": mt.contract_relaxations,
            "would_violate_unmonitored": would_violate, "ticks": mt.ticks,
            "first_detection_contract": first.contract_type if first else "",
            "first_detection_reason": first.reason if first else "",
            "first_detection_names_preexisting_feature": bool(first) and _preexisting(first.reason, scenario),
        })
    return rows


def summarize(rows: list[dict]) -> dict:
    def per_approach(rs):
        return {a: runtime_detection([r for r in rs if r["approach"] == a]) for a in APPROACHES}

    return {
        "overall": per_approach(rows),
        "by_source": {s: per_approach([r for r in rows if r["source"] == s]) for s in sorted({r["source"] for r in rows})},
        "by_event_type": {e: per_approach([r for r in rows if r["event_type"] == e])
                          for e in sorted({r["event_type"] for r in rows})},
        "by_tier": {t: per_approach([r for r in rows if r["tier"] == t]) for t in sorted({r["tier"] for r in rows})},
        "aegis_false_alarms_by_cause": _fa_causes([r for r in rows if r["approach"] == "aegis"]),
        "aegis_detection_lead_histogram": lead_histogram(r for r in rows if r["approach"] == "aegis"),
        "named_scenarios": {f"{r['source']}/{r['name']}/{r['approach']}": {
            k: r[k] for k in ("outcome", "actual_violations", "violation_kinds", "detection_lead_ticks",
                              "checkpoints_done", "checkpoints_planned", "extra_battery_used",
                              "repair_triggered", "operator_review_needed")}
            for r in rows if r["source"] in SCENARIO_DIRS},
    }


def _fa_causes(rows: list[dict]) -> dict:
    trig = [r for r in rows if r["repair_triggered"]]
    fa = [r for r in trig if not r["would_violate_unmonitored"]]
    pre = sum(r["first_detection_names_preexisting_feature"] for r in fa)
    return {"repairs_triggered": len(trig), "false_alarms": len(fa),
            "false_alarms_blaming_preexisting_feature": pre, "false_alarms_blaming_the_event": len(fa) - pre,
            "triggered_runs_whose_first_detection_blames_preexisting_feature":
                sum(r["first_detection_names_preexisting_feature"] for r in trig)}


def main() -> None:
    ap = parser(__doc__.splitlines()[0])
    ap.set_defaults(provider="none")
    for action in ap._actions:
        if action.dest == "provider":
            action.choices = ["none", "fake", "ollama"]
            action.help = "LLM repairer for runtime repairs: none (search only, default) | fake | ollama"
    ap.add_argument("--events-per-mission", type=int, default=5)
    ap.add_argument("--skip-scenarios", action="store_true", help="only the random-event runs")
    args = ap.parse_args()
    cfg = repairer = None
    if args.provider != "none":
        from aegis.repair.llm_repairer import LLMRepairer
        cfg = llm_config(args.provider, args.model)
        repairer = LLMRepairer(make_provider(cfg), max_retries=cfg.max_retries, temperature=cfg.temperature,
                               use_json_schema=cfg.use_json_schema)

    run = RunDir(args.out, "run_runtime")
    rows: list[dict] = []
    if not args.skip_scenarios:
        for source, directory in SCENARIO_DIRS.items():
            for path in sorted(directory.glob("*.json")):
                sc = load_scenario(path)
                etype = "+".join(sorted({e.type for e in sc.events})) or "none"
                rows += fly(sc, f"{source}:{sc.name}", source, "-", etype, repairer)
                print(f"{source:8s} {sc.name:32s} " + "  ".join(f"{r['approach']}={r['outcome']}" for r in rows[-3:]), flush=True)

    for m in load_missions(args.tier, args.limit):
        base = Scenario(name=m.id, map=m.grid, drone=m.drone, contracts=m.contracts,
                        plan=m.reference_plan.actions, seed=args.seed)
        nominal = run_scenario(base, NO_MONITOR)
        for k in range(args.events_per_mission):
            rng = random.Random(f"aegis-runtime-{args.seed}-{m.id}-{k}")
            etype, event = random_event(rng, m, nominal, k)
            sc = base.with_events([event])
            rows += fly(sc, f"{m.id}#{k}", "random", m.tier, etype, repairer)
        print(f"{m.id:16s} {args.events_per_mission} runs", flush=True)

    run.write_rows(rows)
    run.write_summary({"runs": len({r['run_id'] for r in rows}), "runtime_repairer": model_name(cfg) if cfg else "none (search only)",
                       **summarize(rows)})
    run.write_snapshot(args, cfg, {"events_per_mission": args.events_per_mission, "event_kinds": list(EVENT_KINDS)})
    done(run)


if __name__ == "__main__":
    main()
