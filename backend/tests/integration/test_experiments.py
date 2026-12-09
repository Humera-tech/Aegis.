"""Every experiment CLI runs end to end in fake mode on a tiny slice and writes its three outputs."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]
EXP = BACKEND / "evaluation" / "experiments"


def _run(script: str, *args: str, out: Path) -> dict:
    proc = subprocess.run([sys.executable, str(EXP / script), *args, "--out", str(out)], cwd=BACKEND,
                          capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    run_dir = next((out / script.removesuffix(".py")).iterdir())
    for f in ("rows.csv", "summary.json", "snapshot.json"):
        assert (run_dir / f).exists(), f
    snap = json.loads((run_dir / "snapshot.json").read_text(encoding="utf-8"))
    assert snap["requirements_lock_sha256"] and "git" not in json.dumps(snap).lower()
    return json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))


LLM_SCRIPTS = ["run_motivation.py", "run_llm_only.py", "run_verify_reject.py", "run_regenerate.py",
               "run_aegis_full.py", "run_aegis_search_repair.py", "run_aegis_llm_repair.py",
               "run_extraction_accuracy.py"]


@pytest.mark.parametrize("script", LLM_SCRIPTS)
def test_llm_experiments_run_in_fake_mode(script, tmp_path):
    s = _run(script, "--provider", "fake", "--tier", "medium", "--limit", "1", out=tmp_path)
    assert s.get("provider", "fake") == "fake"


def test_comparison_methods_share_one_initial_plan(tmp_path):
    _run("run_verify_reject.py", "--provider", "fake", "--tier", "hard", "--limit", "1", out=tmp_path)
    cache = tmp_path / "initial_plans"
    files = list(cache.rglob("*.json"))
    assert len(files) == 1
    before = files[0].read_text(encoding="utf-8")
    _run("run_aegis_full.py", "--provider", "fake", "--tier", "hard", "--limit", "1", out=tmp_path)
    assert list(cache.rglob("*.json")) == files and files[0].read_text(encoding="utf-8") == before
    rows = (next((tmp_path / "run_aegis_full").iterdir()) / "rows.csv").read_text(encoding="utf-8")
    assert "True" in rows.splitlines()[1].split(",")[5]  # initial_plan_cached


def test_verification_and_runtime_experiments(tmp_path):
    v = _run("run_verification_accuracy.py", "--plans", "40", out=tmp_path)
    assert v["plans"] == 40 and v["plan_disagreements"] == 0
    r = _run("run_runtime.py", "--limit", "1", "--events-per-mission", "1", "--skip-scenarios", out=tmp_path)
    assert r["runs"] == 4 and set(r["overall"]) == {"aegis", "no_monitor", "preflight_only"}


def test_make_plots_writes_pngs(tmp_path):
    _run("run_runtime.py", "--limit", "1", "--events-per-mission", "2", out=tmp_path)
    from evaluation.make_plots import make_all
    made = make_all(tmp_path, tmp_path / "plots")
    assert {p.name for p in made} == {"runtime_violations_by_method.png", "detection_lead_histogram.png"}
