"""Optional integration test: a real local model plans a mission, the verifier judges it.

Runs only with a local Ollama server that has the configured model pulled; otherwise skipped:
    ollama serve            # in another terminal
    ollama pull llama3.1:8b # or the model set in configs/llm.yaml / OLLAMA_MODEL
    pytest -m ollama -s
"""

from __future__ import annotations

import pytest

from aegis.contracts.templates import (
    BatteryReserve,
    NoFlyZone,
    ObstacleAvoidance,
    ReturnToBase,
    WaypointCoverage,
)
from aegis.core.grid import load_map
from aegis.core.errors import PlanGenerationError
from aegis.llm.client import create_provider, load_llm_config
from aegis.llm.providers.ollama import OllamaProvider
from aegis.planner.llm_planner import LLMPlanner
from aegis.verifier.verifier import verify

pytestmark = pytest.mark.ollama


@pytest.fixture(scope="module")
def ollama() -> OllamaProvider:
    config = load_llm_config()
    provider = create_provider(config, name="ollama")
    if not provider.is_available():
        pytest.skip(f"Ollama not running at {provider.host} or model {provider.model!r} not pulled")
    return provider


def test_real_plan_goes_through_the_verifier(ollama, tmp_path):
    grid = load_map("small_field")
    contracts = [NoFlyZone(), ObstacleAvoidance(), BatteryReserve(min_percent=20), WaypointCoverage(), ReturnToBase()]
    planner = LLMPlanner(ollama, record_path=tmp_path / "planner.jsonl")

    try:
        result = planner.plan("Inspect checkpoints C1 and C2, then return to base.", grid, contracts)
    except PlanGenerationError as exc:  # a small model may fail the format 3 times: that is data, not a bug
        pytest.xfail(f"model produced no well-formed plan in {len(exc.attempts)} attempts")

    report = verify(result.plan, grid, contracts)
    print(f"\nmodel={result.attempts[-1].model} attempts={len(result.attempts)} passed={report.passed}")
    for v in report.violations:
        print("  -", v.reason)

    # Whatever the model wrote, the verifier must give a definite, well-formed verdict.
    assert len(report.steps) == len(result.plan)
    assert set(report.safe_steps) | set(report.unsafe_steps) == set(range(len(result.plan)))
    assert all(v.reason for v in report.violations)
    assert (tmp_path / "planner.jsonl").exists()
