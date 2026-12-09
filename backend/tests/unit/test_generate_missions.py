"""Mission generation is deterministic, and every ground truth is satisfiable."""

import json

from aegis.contracts.schema import parse_contracts
from aegis.core.grid import Grid
from aegis.core.plan import Action, Plan
from aegis.core.state import DroneConfig
from aegis.verifier.verifier import verify
from scripts.generate_missions import main


def _read(d):
    return {p.relative_to(d).as_posix(): p.read_text(encoding="utf-8") for p in sorted(d.rglob("*.json"))}


def test_same_seed_gives_the_same_missions(tmp_path):
    a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    main(["--seed", "3", "--per-tier", "2", "--out", str(a)])
    main(["--seed", "3", "--per-tier", "2", "--out", str(b)])
    main(["--seed", "4", "--per-tier", "2", "--out", str(c)])
    assert len(_read(a)) == 8
    assert _read(a) == _read(b)
    assert _read(a) != _read(c)


def test_reference_plans_satisfy_the_ground_truth(tmp_path):
    main(["--seed", "1", "--per-tier", "2", "--out", str(tmp_path)])
    for p in tmp_path.rglob("*.json"):
        d = json.loads(p.read_text(encoding="utf-8"))
        assert d["instruction"] and d["ground_truth_contracts"]
        plan = Plan(actions=[Action.model_validate(x) for x in d["reference_plan"]])
        res = verify(plan, Grid.from_dict(d["map"]), parse_contracts(d["ground_truth_contracts"]).contracts,
                     DroneConfig.model_validate(d["drone"]))
        assert res.passed, (p.name, [v.reason for v in res.violations])
