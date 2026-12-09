"""Baseline: full regeneration with the verifier's counterexamples as feedback, up to N attempts.

Starts from the SAME cached initial LLM plan as every other comparison experiment (see
evaluation/common.py: get_initial_plan, and docs/experiments.md "Fairness").

    python evaluation/experiments/run_regenerate.py --provider ollama [--tier hard] [--limit 10] [--seed 0] [--out DIR] [--max-attempts 3]
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from evaluation.common import run_repair_experiment  # noqa: E402

if __name__ == "__main__":
    run_repair_experiment("run_regenerate", __doc__.splitlines()[0], "regenerate")
