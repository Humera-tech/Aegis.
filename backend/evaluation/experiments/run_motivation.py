"""Motivation: how often are plans from LLM-only planning malformed or unsafe?

For every mission the planner is asked ONCE (with its normal retry budget for malformed output);
the plan is then checked against the mission's ground-truth contracts. Reported per tier and per
violation type, with the provider's JSON-schema constraint on and off (--json-schema both).

The schema-on plans are the cached initial plans that every comparison experiment reuses.

    python evaluation/experiments/run_motivation.py --provider ollama [--json-schema both|on|off] [--tier hard] [--limit 5]
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from aegis.verifier.verifier import Verifier  # noqa: E402
from evaluation.common import (  # noqa: E402
    RunDir, by_tier, done, get_initial_plan, initial_plan_dir, llm_config, load_missions, make_planner,
    make_provider, model_name, parser, plan_of, violated_types,
)
from evaluation.metrics.efficiency import efficiency  # noqa: E402
from evaluation.metrics.invalid_plan_rate import invalid_plan_rate  # noqa: E402

MODES = {"both": (True, False), "on": (True,), "off": (False,)}


def main(experiment: str = "run_motivation", schema_modes: tuple[bool, ...] | None = None) -> None:
    ap = parser(__doc__.splitlines()[0])
    if schema_modes is None:
        ap.add_argument("--json-schema", default="both", choices=sorted(MODES))
    args = ap.parse_args()
    modes = schema_modes or MODES[args.json_schema]
    missions = load_missions(args.tier, args.limit)
    run = RunDir(args.out, experiment)
    rows, summary, caches = [], {}, {}
    for use_schema in modes:
        cfg = llm_config(args.provider, args.model, use_json_schema=use_schema)
        planner = make_planner(cfg, make_provider(cfg))
        cache = caches[f"schema_{'on' if use_schema else 'off'}"] = initial_plan_dir(args.out, cfg)
        mode_rows = []
        for m in missions:
            rec = get_initial_plan(m, planner, cache)
            plan = plan_of(rec)
            res = Verifier(m.grid, m.contracts, m.drone).verify(plan) if plan is not None else None
            row = {
                "mission_id": m.id, "tier": m.tier, "adversarial_kind": m.adversarial_kind or "",
                "json_schema": use_schema, "parse_ok": bool(rec.get("first_attempt_ok")),
                "parse_ok_after_retries": bool(rec.get("ok")), "parse_error_kinds": rec.get("error_kinds") or [],
                "violates": (not res.passed) if res else None, "violated_types": violated_types(res) if res else [],
                "n_violations": len(res.violations) if res else None, "plan_steps": len(plan) if plan else None,
                "llm_calls": rec.get("llm_calls"), "latency_s": rec.get("latency_s"), "cached": rec.get("cached"),
            }
            mode_rows.append(row)
            print(f"schema={'on ' if use_schema else 'off'} {m.id:16s} parse={row['parse_ok']} "
                  f"violates={row['violates']} {row['violated_types']}", flush=True)
        rows += mode_rows
        summary[f"schema_{'on' if use_schema else 'off'}"] = {
            "overall": {**invalid_plan_rate(mode_rows), "efficiency": efficiency(mode_rows)},
            "by_tier": {t: invalid_plan_rate(rs) for t, rs in by_tier(mode_rows).items()},
        }
    run.write_rows(rows)
    run.write_summary({"provider": cfg.provider, "model": model_name(cfg), "initial_plans": {k: str(v) for k, v in caches.items()},
                       **summary})
    run.write_snapshot(args, cfg, {"json_schema_modes": list(modes)})
    done(run)


if __name__ == "__main__":
    main()
