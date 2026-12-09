"""Shared plumbing for the experiment scripts: CLI arguments, mission loading, LLM set-up, the
cached initial plans (fairness), and the output folder (rows CSV, summary JSON, snapshot).

Output of every run: evaluation/results/<experiment>/<timestamp>/
    rows.csv        one row per mission (or per mission x condition)
    summary.json    aggregates, with 95% confidence intervals where they make sense
    snapshot.json   command line, config files, provider + model, seeds, date, requirements-lock hash
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import platform
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from pydantic import BaseModel, ConfigDict

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from aegis.contracts.schema import Contract, parse_contracts  # noqa: E402
from aegis.core.errors import LLMError  # noqa: E402
from aegis.core.grid import Grid  # noqa: E402
from aegis.core.plan import Action, Plan, PlanSource  # noqa: E402
from aegis.core.state import DroneConfig  # noqa: E402
from aegis.llm.client import LLMConfig, LLMProvider, create_provider, load_llm_config  # noqa: E402
from aegis.planner.llm_planner import LLMPlanner  # noqa: E402

MISSIONS_DIR = BACKEND / "missions"
RESULTS_DIR = BACKEND / "evaluation" / "results"
TIERS = ("easy", "medium", "hard", "adversarial")


# --------------------------------------------------------------------------- missions


class EvalMission(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    id: str
    tier: str
    instruction: str
    adversarial_kind: str | None
    grid: Grid
    drone: DroneConfig
    contracts: list[Contract]
    reference_plan: Plan

    @classmethod
    def load(cls, path: Path) -> "EvalMission":
        d = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            id=d["id"], tier=d["tier"], instruction=d["instruction"], adversarial_kind=d.get("adversarial_kind"),
            grid=Grid.from_dict(d["map"]), drone=DroneConfig.model_validate(d["drone"]),
            contracts=parse_contracts(d["ground_truth_contracts"]).contracts,
            reference_plan=Plan(actions=[Action.model_validate(a) for a in d["reference_plan"]]),
        )


def load_missions(tier: str = "all", limit: int | None = None) -> list[EvalMission]:
    """Missions of one tier (or all), sorted by id; `limit` applies per tier."""
    tiers = TIERS if tier == "all" else (tier,)
    out: list[EvalMission] = []
    for t in tiers:
        files = sorted((MISSIONS_DIR / t).glob(f"{t}_*.json"))
        if not files:
            raise SystemExit(f"no missions in {MISSIONS_DIR / t}; run: python scripts/generate_missions.py")
        out += [EvalMission.load(f) for f in files[:limit]]
    return out


# --------------------------------------------------------------------------- CLI


def parser(description: str, llm: bool = True) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=description)
    ap.add_argument("--tier", default="all", choices=["all", *TIERS])
    ap.add_argument("--limit", type=int, default=None, help="missions per tier (default: all)")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", type=Path, default=RESULTS_DIR, help="results root (default evaluation/results)")
    if llm:
        ap.add_argument("--provider", default="fake", choices=["fake", "ollama"],
                        help="fake = built-in canned replies (smoke tests); ollama = the real model in configs/llm.yaml")
        ap.add_argument("--model", default=None, help="override the Ollama model (default: configs/llm.yaml)")
    return ap


def llm_config(provider: str, model: str | None = None, use_json_schema: bool = True, log_dir: Path | None = None) -> LLMConfig:
    # configs/llm.yaml only: experiments never depend on a local .env or environment variables
    data = load_llm_config(env={}).model_dump()
    data.update(provider=provider, use_json_schema=use_json_schema, log_dir=str(log_dir) if log_dir else None)
    if model:
        data["ollama"] = {**data.get("ollama", {}), "model": model}
    return LLMConfig.model_validate(data)


def model_name(cfg: LLMConfig) -> str:
    return "fake-canned" if cfg.provider == "fake" else str(cfg.section(cfg.provider).get("model", "?"))


def make_provider(cfg: LLMConfig) -> LLMProvider:
    provider = create_provider(cfg)
    if cfg.provider != "fake" and not provider.is_available():
        raise SystemExit(f"{cfg.provider} is not reachable ({cfg.section(cfg.provider)}); start it or use --provider fake")
    return provider


# --------------------------------------------------------------------------- output


def _sha256(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


class RunDir:
    def __init__(self, root: Path, experiment: str):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.path = root / experiment / stamp
        n = 1
        while self.path.exists():
            n += 1
            self.path = root / experiment / f"{stamp}-{n}"
        self.path.mkdir(parents=True)
        self.experiment = experiment
        self.t0 = time.perf_counter()

    def write_rows(self, rows: list[dict], name: str = "rows.csv") -> Path:
        p = self.path / name
        fields: list[str] = []
        for r in rows:
            fields += [k for k in r if k not in fields]
        with p.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            for r in rows:
                w.writerow({k: json.dumps(v) if isinstance(v, (list, dict)) else v for k, v in r.items()})
        return p

    def write_summary(self, summary: dict) -> Path:
        p = self.path / "summary.json"
        summary = {"experiment": self.experiment, "wall_time_s": round(time.perf_counter() - self.t0, 2), **summary}
        p.write_text(json.dumps(summary, indent=2, default=str) + "\n", encoding="utf-8")
        return p

    def write_snapshot(self, args: argparse.Namespace, cfg: LLMConfig | None = None, extra: dict | None = None) -> Path:
        configs = {p.name: p.read_text(encoding="utf-8") for p in sorted((BACKEND / "configs").glob("*.yaml"))}
        missions = sorted(MISSIONS_DIR.glob("*/*.json"))
        digest = hashlib.sha256(b"".join(m.read_bytes() for m in missions)).hexdigest()
        snap = {
            "date_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "command": [Path(sys.argv[0]).name, *sys.argv[1:]],
            "args": {k: str(v) for k, v in vars(args).items()},
            "seed": getattr(args, "seed", None),
            "provider": cfg.provider if cfg else None,
            "model": model_name(cfg) if cfg else None,
            "llm_settings": cfg.model_dump() if cfg else None,
            "requirements_lock_sha256": _sha256(BACKEND / "requirements-lock.txt"),
            "missions_sha256": digest,
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "configs": configs,
            **(extra or {}),
        }
        p = self.path / "snapshot.json"
        p.write_text(json.dumps(snap, indent=2, default=str) + "\n", encoding="utf-8")
        return p


# --------------------------------------------------------------------------- fairness: the initial plans


def initial_plan_dir(root: Path, cfg: LLMConfig) -> Path:
    tag = f"{cfg.provider}-{model_name(cfg)}-schema{int(cfg.use_json_schema)}".replace(":", "_").replace("/", "_")
    return root / "initial_plans" / tag


def get_initial_plan(mission: EvalMission, planner: LLMPlanner, cache: Path) -> dict:
    """The ONE initial LLM plan for this mission and model, generated once and saved; every
    comparison (verify-reject, regenerate, AEGIS and its ablations) starts from this same plan.
    Returns {"ok", "plan" (list of actions) | "error", "llm_calls", "latency_s", "cached"}."""
    path = cache / f"{mission.id}.json"
    if path.exists():
        return {**json.loads(path.read_text(encoding="utf-8")), "cached": True}
    t0 = time.perf_counter()
    try:
        res = planner.plan(mission.instruction, mission.grid, mission.contracts, mission.drone, run_id=mission.id)
        rec = {"mission_id": mission.id, "ok": True,
               "plan": [a.model_dump(mode="json", exclude_none=True) for a in res.plan.actions],
               "llm_calls": len(res.attempts), "first_attempt_ok": res.attempts[0].ok if res.attempts else True,
               "error_kinds": [a.error_kind for a in res.attempts if not a.ok]}
    except LLMError as exc:
        attempts = getattr(exc, "attempts", []) or []
        rec = {"mission_id": mission.id, "ok": False, "error": str(exc)[:500], "llm_calls": len(attempts) or 1,
               "first_attempt_ok": False, "error_kinds": [a.error_kind for a in attempts]}
    rec["latency_s"] = round(time.perf_counter() - t0, 4)
    cache.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rec, indent=1) + "\n", encoding="utf-8")
    return {**rec, "cached": False}


def plan_of(rec: dict) -> Plan | None:
    return Plan(actions=[Action.model_validate(a) for a in rec["plan"]], source=PlanSource.LLM) if rec.get("ok") else None


def by_tier(rows: Iterable[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["tier"], []).append(r)
    return out


def done(run: RunDir) -> None:
    print(f"results: {run.path}")


# --------------------------------------------------------------------------- planning / repair experiments


def make_planner(cfg: LLMConfig, provider: LLMProvider) -> LLMPlanner:
    return LLMPlanner(provider, max_retries=cfg.max_retries, temperature=cfg.temperature,
                      use_json_schema=cfg.use_json_schema)


def violated_types(result) -> list[str]:
    return sorted({v.contract_type for v in result.violations})


def repair_row(mission: EvalMission, method: str, rec: dict, outcome=None, success: bool | None = None,
               initial_result=None, latency_s: float | None = None) -> dict:
    """One CSV row for a planning/repair method on one mission. `outcome` is a RepairOutcome
    (aegis / regenerate); verify-reject passes success + initial_result instead."""
    row = {"mission_id": mission.id, "tier": mission.tier, "adversarial_kind": mission.adversarial_kind or "",
           "method": method, "initial_parse_ok": bool(rec.get("ok")), "initial_plan_cached": rec.get("cached")}
    if outcome is None:
        res = initial_result
        row.update(initially_valid=bool(res and res.passed), success=bool(success), status="accepted" if success else "rejected",
                   attempts=0, llm_calls=0, latency_s=latency_s, initial_violations=violated_types(res) if res else [],
                   final_violations=violated_types(res) if res else [])
        return row
    m = outcome.metrics
    row.update(
        initially_valid=outcome.original_result.passed, success=outcome.accepted, status=outcome.status.value,
        attempts=m.attempts, llm_calls=m.llm_calls, latency_s=round(m.latency_s, 4),
        original_steps=m.original_steps, final_steps=m.final_steps, steps_added=m.steps_added,
        steps_removed=m.steps_removed, preservation_lcs=round(m.preservation_lcs, 4),
        preservation_locked=round(m.preservation_locked, 4), methods_used=m.methods_used,
        initial_violations=violated_types(outcome.original_result), final_violations=violated_types(outcome.final_result),
    )
    return row


def summarize_repair_rows(rows: list[dict]) -> dict:
    from evaluation.metrics.efficiency import efficiency
    from evaluation.metrics.preservation import preservation
    from evaluation.metrics.repair_success import repair_success

    def block(rs: list[dict]) -> dict:
        return {"repair_success": repair_success(rs), "efficiency": efficiency(rs), "preservation": preservation(rs),
                "initial_parse_failures": sum(not r["initial_parse_ok"] for r in rs)}

    return {"overall": block(rows), "by_tier": {t: block(rs) for t, rs in by_tier(rows).items()}}


def run_repair_experiment(experiment: str, description: str, method: str) -> None:
    """CLI for the comparison experiments that start from the shared initial plan:
    method = verify_reject | regenerate | aegis | aegis_search | aegis_llm."""
    from aegis.repair.llm_repairer import LLMRepairer
    from aegis.repair.loop import RepairConfig, RepairLoop, load_repair_config, regenerate_full_plan
    from aegis.verifier.verifier import Verifier

    ap = parser(description)
    if method == "regenerate":
        ap.add_argument("--max-attempts", type=int, default=3, help="regenerations after the initial plan (default 3)")
    args = ap.parse_args()
    cfg = llm_config(args.provider, args.model)
    provider = make_provider(cfg)
    planner = make_planner(cfg, provider)
    cache = initial_plan_dir(args.out, cfg)
    repair_cfg: RepairConfig = load_repair_config().model_copy(update={"record_path": None})
    repairer = LLMRepairer(provider, max_retries=cfg.max_retries, temperature=cfg.temperature,
                           use_json_schema=cfg.use_json_schema)
    force = {"aegis": None, "aegis_search": "search", "aegis_llm": "llm"}.get(method)

    run = RunDir(args.out, experiment)
    rows = []
    for mission in load_missions(args.tier, args.limit):
        rec = get_initial_plan(mission, planner, cache)
        plan = plan_of(rec)
        if plan is None:  # no well-formed initial plan: a failure for every method alike
            rows.append(repair_row(mission, method, rec, success=False))
            continue
        if method == "verify_reject":
            t0 = time.perf_counter()
            res = Verifier(mission.grid, mission.contracts, mission.drone).verify(plan)
            rows.append(repair_row(mission, method, rec, success=res.passed, initial_result=res,
                                   latency_s=round(time.perf_counter() - t0, 4)))
        elif method == "regenerate":
            out = regenerate_full_plan(planner, mission.instruction, mission.grid, mission.contracts, plan,
                                       mission.drone, max_attempts=args.max_attempts, run_id=mission.id)
            rows.append(repair_row(mission, method, rec, out))
        else:
            loop = RepairLoop(mission.grid, mission.contracts, mission.drone,
                              llm_repairer=None if force == "search" else repairer,
                              config=repair_cfg, force_method=force)
            rows.append(repair_row(mission, method, rec, loop.run(plan, run_id=mission.id)))
        r = rows[-1]
        print(f"{mission.id:16s} {r['status']:9s} attempts={r['attempts']} llm_calls={r['llm_calls']}", flush=True)
    run.write_rows(rows)
    run.write_summary({"method": method, "provider": cfg.provider, "model": model_name(cfg),
                       "initial_plans": str(cache), **summarize_repair_rows(rows)})
    run.write_snapshot(args, cfg, {"initial_plan_cache": str(cache), "repair_config": repair_cfg.model_dump(),
                                   "max_attempts": getattr(args, "max_attempts", None)})
    done(run)
