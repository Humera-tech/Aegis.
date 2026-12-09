"""Verification accuracy: the LTLf verifier vs an independent by-definition checker.

The reference (aegis/verifier/cross_check.py) shares no code with the verifier: exact rational
geometry instead of the supercover sweep, plain loops instead of LTLf formulas, its own BFS for the
return-home reachability. Plans and contracts are random, on the generated mission maps:

- plans: 15% are the mission's verified reference plan unchanged (so the "safe" side is
  exercised too), 45% are perturbations of the mission's verified reference plan (a waypoint nudged by
  1-3 cells, a step dropped / duplicated / swapped, a detour inserted, the final return removed):
  near-misses are where geometry bugs hide. The other 40% are random waypoint lists, including
  cells off the map, wrong inspection cells and unknown checkpoint ids.
- contracts: the mission's ground truth, or a random variant (reserve 0-90%, a subset or all of
  the zones / checkpoints, a random visiting order).

No LLM. Deterministic for a given --seed.

    python evaluation/experiments/run_verification_accuracy.py [--plans 5000] [--tier all] [--seed 0]
"""

from __future__ import annotations

import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from aegis.contracts.templates import (  # noqa: E402
    BatteryReserve, NoFlyZone, ObstacleAvoidance, ReturnToBase, Sequencing, WaypointCoverage,
)
from aegis.core.plan import Action, Plan  # noqa: E402
from aegis.verifier.cross_check import independent_check  # noqa: E402
from aegis.verifier.verifier import Verifier  # noqa: E402
from evaluation.common import EvalMission, RunDir, done, load_missions, parser  # noqa: E402
from evaluation.metrics.verification_accuracy import verification_accuracy  # noqa: E402

GEOMETRIC = ("obstacle_avoidance", "no_fly_zone")


def _rand_cell(rng: random.Random, m: EvalMission, off_map: float = 0.08):
    g = m.grid
    if rng.random() < off_map:
        return (rng.randint(-2, g.width + 1), rng.randint(-2, g.height + 1))
    return (rng.randrange(g.width), rng.randrange(g.height))


def _rand_action(rng: random.Random, m: EvalMission) -> Action:
    cps = m.grid.checkpoints
    r = rng.random()
    if r < 0.55:
        return Action(type="move", waypoint=_rand_cell(rng, m))
    if r < 0.85 and cps:
        cp = rng.choice(cps)
        if rng.random() < 0.8:
            return Action(type="inspect", waypoint=cp.pos, target=cp.id)
        target = rng.choice([cp.id, "NOPE"])
        return Action(type="inspect", waypoint=_rand_cell(rng, m), target=target)
    wp = m.grid.base if rng.random() < 0.8 else _rand_cell(rng, m)
    return Action(type="return_to_base", waypoint=wp)


def random_plan(rng: random.Random, m: EvalMission) -> tuple[str, Plan]:
    r = rng.random()
    if r < 0.4:
        return "random", Plan(actions=[_rand_action(rng, m) for _ in range(rng.randint(1, 9))])
    if r < 0.55:
        return "reference", m.reference_plan
    acts = list(m.reference_plan.actions)
    kind = rng.choice(["nudge", "drop", "duplicate", "swap", "detour", "no_return", "nudge2"])
    for _ in range(2 if kind == "nudge2" else 1):
        i = rng.randrange(len(acts))
        if kind.startswith("nudge"):
            x, y = acts[i].waypoint
            d = rng.randint(1, 3)
            wp = (x + rng.randint(-d, d), y + rng.randint(-d, d))
            acts[i] = acts[i].model_copy(update={"waypoint": wp})
        elif kind == "drop" and len(acts) > 1:
            del acts[i]
        elif kind == "duplicate":
            acts.insert(i, acts[i])
        elif kind == "swap" and len(acts) > 1:
            j = rng.randrange(len(acts))
            acts[i], acts[j] = acts[j], acts[i]
        elif kind == "detour":
            acts.insert(i, Action(type="move", waypoint=_rand_cell(rng, m, off_map=0.02)))
        elif kind == "no_return" and acts[-1].type.value == "return_to_base" and len(acts) > 1:
            acts.pop()
    return f"perturbed_{kind}", Plan(actions=acts)


def random_contracts(rng: random.Random, m: EvalMission) -> tuple[str, list]:
    if rng.random() < 0.5:
        return "ground_truth", list(m.contracts)
    zones = [z.id for z in m.grid.restricted_zones]
    cps = [c.id for c in m.grid.checkpoints]
    cs = [ObstacleAvoidance()]
    if zones:
        cs.append(NoFlyZone() if rng.random() < 0.5 else NoFlyZone(zones=rng.sample(zones, rng.randint(1, len(zones)))))
    cs.append(BatteryReserve(min_percent=rng.choice([0, 10, 20, 25, 30, 50, 70, 90]), require_return=rng.random() < 0.8))
    if cps:
        sub = rng.sample(cps, rng.randint(1, len(cps)))
        cs.append(WaypointCoverage() if rng.random() < 0.3 else WaypointCoverage(checkpoints=sub))
        if len(sub) >= 2 and rng.random() < 0.6:
            cs.append(Sequencing(order=rng.sample(sub, len(sub))))
    if rng.random() < 0.8:
        cs.append(ReturnToBase())
    return "variant", cs


def compare(m: EvalMission, plan: Plan, contracts: list) -> dict:
    v = Verifier(m.grid, contracts, m.drone).verify(plan)
    ref = independent_check(plan, m.grid, contracts, m.drone)
    names = {c.name: c.type.value for c in contracts}
    per_contract: dict[str, list] = {}
    for check in v.checks:
        per_contract.setdefault(names.get(check.name, check.type), []).append([check.passed, ref.contracts.get(check.name)])
    v_wf = {x.issue for x in v.violations if x.contract_name == "well_formed"}
    steps_agree = True
    for name, t in names.items():
        if t in GEOMETRIC and name in ref.steps_violating:
            v_steps = {s.index for s in v.steps if name in s.violated_by}
            steps_agree &= v_steps == ref.steps_violating[name]
    return {"verifier_passed": v.passed, "reference_passed": ref.passed, "agree": v.passed == ref.passed,
            "contracts_agree": all(a == b for ps in per_contract.values() for a, b in ps),
            "well_formed_agree": v_wf == ref.well_formed, "steps_agree": steps_agree,
            "verifier_well_formed": sorted(v_wf), "reference_well_formed": sorted(ref.well_formed),
            "per_contract": per_contract}


def main() -> None:
    ap = parser(__doc__.splitlines()[0], llm=False)
    ap.add_argument("--plans", type=int, default=5000, help="number of random (plan, contracts) pairs")
    args = ap.parse_args()
    missions = load_missions(args.tier, args.limit)
    rng = random.Random(f"aegis-verification-accuracy-{args.seed}")
    run = RunDir(args.out, "run_verification_accuracy")
    rows, t0 = [], time.perf_counter()
    for i in range(args.plans):
        m = rng.choice(missions)
        plan_kind, plan = random_plan(rng, m)
        contract_kind, contracts = random_contracts(rng, m)
        r = compare(m, plan, contracts)
        rows.append({"i": i, "mission_id": m.id, "tier": m.tier, "plan_kind": plan_kind, "contract_kind": contract_kind,
                     "plan_steps": len(plan), "plan": [a.describe() for a in plan.actions], **r})
        if not (r["agree"] and r["contracts_agree"] and r["well_formed_agree"]):
            print(f"DISAGREEMENT #{i} {m.id} {plan_kind}: verifier={r['verifier_passed']} reference={r['reference_passed']}")
        if (i + 1) % 1000 == 0:
            print(f"{i + 1} plans, {time.perf_counter() - t0:.1f}s", flush=True)
    acc = verification_accuracy(rows)
    by_kind = {k: verification_accuracy([r for r in rows if r["plan_kind"].split("_")[0] == k])["plan_level"]
               for k in ("random", "reference", "perturbed")}
    run.write_rows(rows)
    run.write_summary({
        "plans": len(rows), "missions_used": len({r["mission_id"] for r in rows}),
        "unsafe_by_reference": sum(not r["reference_passed"] for r in rows),
        "plan_disagreements": sum(not r["agree"] for r in rows),
        "contract_disagreements": sum(not r["contracts_agree"] for r in rows),
        "well_formed_disagreements": sum(not r["well_formed_agree"] for r in rows),
        "step_blame_disagreements": sum(not r["steps_agree"] for r in rows),
        **acc, "plan_level_by_plan_kind": by_kind,
    })
    run.write_snapshot(args, None, {"plans": args.plans})
    done(run)


if __name__ == "__main__":
    main()
