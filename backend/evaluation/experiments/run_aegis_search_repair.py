"""Ablation: AEGIS repair loop with every violation sent to search (A*), never the LLM.

Starts from the SAME cached initial LLM plan as every other comparison experiment (see
evaluation/common.py: get_initial_plan, and docs/experiments.md "Fairness").

    python evaluation/experiments/run_aegis_search_repair.py --provider ollama [--tier hard] [--limit 10] [--seed 0] [--out DIR]
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from evaluation.common import run_repair_experiment  # noqa: E402

if __name__ == "__main__":
    run_repair_experiment("run_aegis_search_repair", __doc__.splitlines()[0], "aegis_search")
