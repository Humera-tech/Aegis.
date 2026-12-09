"""Baseline: LLM planning only (no verifier). Same measurement as run_motivation.py with the JSON
schema on: how many of the plans an LLM-only system would fly are malformed or unsafe.

    python evaluation/experiments/run_llm_only.py --provider ollama [--tier hard] [--limit 10]
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from evaluation.experiments.run_motivation import main  # noqa: E402

if __name__ == "__main__":
    main(experiment="run_llm_only", schema_modes=(True,))
