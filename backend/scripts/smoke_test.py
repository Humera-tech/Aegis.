"""Quick check that the core pipeline runs: one fake-mode mission through every stage.

    python scripts/smoke_test.py

No Ollama, no API key, no network: the LLM is the built-in canned fake (aegis/llm/providers/canned.py).
Nothing is written to data/ (LLM and repair logging are switched off for this run).
Prints PASS / FAIL per stage and exits with status 1 if any stage fails.

Stages: extract -> (planning refused before confirmation) -> confirm -> plan -> verify -> repair
(if needed) -> ready -> execute with a mid-flight event (obstacle_on_route) -> results
(+ the independent checker agrees with the verifier on the flown plan).
"""

from __future__ import annotations

import sys
import time
import traceback
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from aegis.core.errors import UnconfirmedContractsError  # noqa: E402
from aegis.pipeline.config import load_settings  # noqa: E402
from aegis.pipeline.orchestrator import Orchestrator  # noqa: E402
from aegis.runtime.events import load_scenario  # noqa: E402
from aegis.verifier.cross_check import independent_check  # noqa: E402

INSTRUCTION = "Inspect C1, then C2, and return to base. Keep at least 20% battery. Avoid restricted zones."
SCENARIO = "obstacle_on_route"


class Smoke:
    def __init__(self) -> None:
        self.results: list[tuple[str, bool, str]] = []

    def stage(self, name: str, fn) -> object:
        t0 = time.perf_counter()
        try:
            detail = fn()
            ok = True
        except Exception as exc:  # report every failure, keep going where possible
            ok, detail = False, f"{type(exc).__name__}: {exc}"
            traceback.print_exc(limit=3)
        self.results.append((name, ok, detail if isinstance(detail, str) else ""))
        print(f"{'PASS' if ok else 'FAIL'}  {name:28s} {time.perf_counter() - t0:6.2f}s  "
              f"{detail if isinstance(detail, str) else ''}", flush=True)
        return ok


def main() -> int:
    settings = load_settings(env={}, use_dotenv=False)
    settings = settings.model_copy(update={
        "llm": settings.llm.model_copy(update={"provider": "fake", "log_dir": None}),
        "repair": settings.repair.model_copy(update={"record_path": None}),
    })
    orch = Orchestrator(settings)
    scenario = load_scenario(SCENARIO)
    mission = orch.create_mission(scenario.map_name, INSTRUCTION)
    s = Smoke()
    st: dict = {}

    def extract():
        res = orch.extract(mission)
        assert res.proposal.proposed and not mission.contracts_confirmed
        return f"{len(res.proposal.proposed)} contracts proposed: {', '.join(c.name for c in res.proposal.proposed)}"

    def refused():
        try:
            orch.plan(mission)
        except UnconfirmedContractsError:
            return "planning refused while contracts are unconfirmed"
        raise AssertionError("planning was allowed before the operator confirmed the contracts")

    def confirm():
        orch.confirm(mission)
        assert mission.contracts_confirmed and mission.confirmed_contracts_hash
        return f"hash {mission.confirmed_contracts_hash[:12]}"

    def plan():
        res = orch.plan(mission)
        assert len(res.plan) > 0
        return f"plan v{res.plan.version}: {len(res.plan)} steps"

    def verify():
        st["verification"] = res = orch.verify(mission)
        return "passed" if res.passed else f"{len(res.violations)} violation(s), e.g. {res.violations[0].reason}"

    def repair():
        if st["verification"].passed:
            return "not needed"
        out = orch.repair(mission)
        assert out.accepted, out.message
        return f"{out.status.value} after {len(out.attempts)} attempt(s), preservation_lcs {out.metrics.preservation_lcs:.2f}"

    def ready():
        p = orch.require_ready(mission)
        return f"plan v{p.version} passes every contract"

    def execute():
        st["run"] = run = orch.execute(mission, scenario=scenario)
        m = run.metrics
        assert m.actual_violations == 0, m.actual_violation_kinds
        assert m.outcome.value in ("completed", "partial"), m.outcome
        return (f"{m.outcome.value}, {m.detections} detection(s), repair_triggered={m.repair_triggered}, "
                f"review={m.operator_review_needed}, {len(m.checkpoints_done)}/{len(m.checkpoints_planned)} checkpoints")

    def results():
        run = st["run"]
        assert run.ticks and run.executed and run.metrics.ticks == len(run.ticks)
        ref = independent_check(mission.current_plan, mission.grid, mission.contracts, mission.drone)
        assert ref.passed, "independent checker disagrees with the verifier on the flown plan"
        return f"{len(run.ticks)} ticks, {len(run.detections)} detection(s), {len(run.repairs)} repair(s); cross-check agrees"

    for name, fn in [("extract", extract), ("confirmation required", refused), ("confirm", confirm),
                     ("plan", plan), ("verify", verify), ("repair", repair), ("ready", ready),
                     ("execute (with event)", execute), ("results", results)]:
        if not s.stage(name, fn) and name in ("extract", "confirm", "plan", "verify", "repair", "ready", "execute (with event)"):
            break  # later stages depend on this one

    failed = [n for n, ok, _ in s.results if not ok]
    print()
    print("SMOKE TEST: " + ("PASS" if not failed and len(s.results) == 9 else f"FAIL ({', '.join(failed) or 'stopped early'})"))
    return 0 if not failed and len(s.results) == 9 else 1


if __name__ == "__main__":
    sys.exit(main())
