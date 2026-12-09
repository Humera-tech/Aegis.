"""The independent by-definition checker agrees with the verifier (small sample; the full run is
evaluation/experiments/run_verification_accuracy.py)."""

import random

from aegis.verifier.cross_check import occupied_cells, touched_cells
from aegis.verifier.trace_builder import line_sweep
from evaluation.common import load_missions
from evaluation.experiments.run_verification_accuracy import compare, random_contracts, random_plan


def test_exact_geometry_matches_the_supercover_sweep():
    rng = random.Random(7)
    for _ in range(1500):
        a = (rng.randint(-3, 9), rng.randint(-3, 9))
        b = (rng.randint(-3, 9), rng.randint(-3, 9))
        sweep = line_sweep(a, b)
        assert [c for c, _ in sweep] == occupied_cells(a, b)
        assert {a} | {c for c, _ in sweep} | {t for _, ts in sweep for t in ts} == touched_cells(a, b)


def test_verifier_and_independent_checker_agree_on_random_plans():
    missions = load_missions(limit=3)
    rng = random.Random("test-cross-check")
    unsafe = safe = 0
    for _ in range(300):
        m = rng.choice(missions)
        _, plan = random_plan(rng, m)
        _, contracts = random_contracts(rng, m)
        r = compare(m, plan, contracts)
        assert r["agree"] and r["contracts_agree"] and r["well_formed_agree"] and r["steps_agree"], (m.id, plan)
        unsafe += not r["reference_passed"]
        safe += r["reference_passed"]
    assert unsafe > 50 and safe > 10  # both sides of the decision were exercised
