"""Unit tests: LLM planner and plan-output validation (FakeLLM only, no network)."""

from __future__ import annotations

import json

import pytest

from aegis.contracts.schema import ContractProposal
from aegis.contracts.templates import (
    BatteryReserve,
    NoFlyZone,
    ObstacleAvoidance,
    ReturnToBase,
    Sequencing,
    WaypointCoverage,
)
from aegis.core.errors import LLMUnavailableError, PlanGenerationError, UnconfirmedContractsError
from aegis.core.mission import Mission, MissionStatus
from aegis.core.plan import PlanSource
from aegis.llm.client import load_llm_config
from aegis.llm.providers.fake import FakeLLM
from aegis.llm.structured import OutputRejected
from aegis.planner.llm_planner import LLMPlanner
from aegis.planner.plan_schema import parse_plan_output, plan_output_json_schema
from aegis.utils.serialization import read_jsonl
from aegis.verifier.verifier import verify
from tests.helpers import GOOD_PLAN

CONTRACTS = [
    NoFlyZone(),
    ObstacleAvoidance(),
    BatteryReserve(min_percent=20),
    WaypointCoverage(),
    Sequencing(order=["C1", "C2"]),
    ReturnToBase(),
]
INSTRUCTION = "Inspect C1, then C2, and come back to base."

GOOD_JSON = json.dumps({"actions": [a.model_dump(mode="json", exclude_none=True) for a in GOOD_PLAN.actions]})

# Well-formed, but step 2 flies straight up column x=6 through no-fly zone R1.
UNSAFE_JSON = json.dumps(
    {
        "actions": [
            {"type": "inspect", "waypoint": [1, 6], "target": "C1"},
            {"type": "inspect", "waypoint": [6, 6], "target": "C2"},
            {"type": "move", "waypoint": [6, 0]},
            {"type": "return_to_base", "waypoint": [0, 0]},
        ],
        "notes": "shortest route",
    }
)


def planner(*responses, **kwargs) -> tuple[LLMPlanner, FakeLLM]:
    fake = FakeLLM(responses)
    return LLMPlanner(fake, **kwargs), fake


# ----------------------------------------------------------------------------- output validation


def test_parse_valid_plan():
    plan = parse_plan_output(GOOD_JSON)
    assert plan.source == PlanSource.LLM and plan.actions == GOOD_PLAN.actions


@pytest.mark.parametrize(
    "text, kind, fragment",
    [
        ("Sure! I will fly to C1.", "json", "not valid JSON"),
        ('{"actions": [{"type": "move", "waypoint": [1, 2]}', "json", "not valid JSON"),
        ('{"steps": []}', "schema", "actions: Field required"),
        ('{"actions": []}', "schema", "at least 1 item"),
        ('[{"type": "move", "waypoint": [1, 2]}]', "schema", "bare list"),
        ('{"actions": [{"type": "fly", "waypoint": [1, 2]}]}', "schema", "actions.0.type"),
        ('{"actions": [{"type": "move", "waypoint": [1]}]}', "schema", "actions.0.waypoint"),
        ('{"actions": [{"type": "move", "waypoint": "1,2"}]}', "schema", "actions.0.waypoint"),
        ('{"actions": [{"type": "inspect", "waypoint": [1, 6]}]}', "schema", "needs a 'target'"),
        ('{"actions": [{"type": "move", "waypoint": [1, 2], "speed": 3}]}', "schema", "actions.0.speed"),
        ('{"actions": [{"type": "move", "waypoint": [1, 2]}], "reasoning": "x"}', "schema", "reasoning"),
    ],
)
def test_parse_rejects_malformed_output(text, kind, fragment):
    with pytest.raises(OutputRejected) as info:
        parse_plan_output(text)
    assert info.value.kind == kind
    assert fragment in info.value.message


def test_format_check_does_not_judge_safety(grid):
    # Off the map, through a building, into a zone, never home: all fine *as a format*.
    text = '{"actions": [{"type": "move", "waypoint": [99, -5]}, {"type": "move", "waypoint": [3, 3]}]}'
    plan = parse_plan_output(text)
    assert plan.waypoints == [(99, -5), (3, 3)]


def test_json_schema_describes_the_plan_format():
    schema = plan_output_json_schema()
    assert schema["required"] == ["actions"]
    assert schema["additionalProperties"] is False
    assert "Action" in json.dumps(schema)


# ----------------------------------------------------------------------------- planner happy path


def test_valid_output_first_try(grid):
    p, fake = planner(GOOD_JSON)
    result = p.plan(INSTRUCTION, grid, CONTRACTS)
    assert result.plan.actions == GOOD_PLAN.actions and result.plan.source == PlanSource.LLM
    assert result.first_try_valid and len(result.attempts) == 1
    a = result.attempts[0]
    assert a.ok and a.raw_text == GOOD_JSON and a.provider == "fake" and a.model == "fake-model"
    assert len(fake.calls) == 1
    assert fake.calls[0].json_schema == plan_output_json_schema() and fake.calls[0].temperature == 0.0


def test_prompt_contains_map_instruction_contracts_and_format(grid):
    p, fake = planner(GOOD_JSON)
    p.plan(INSTRUCTION, grid, CONTRACTS)
    system, user = fake.calls[0].system, fake.calls[0].user
    assert "JSON" in system
    assert "Grid: 8 columns (x = 0..7) by 8 rows (y = 0..7)" in user
    assert "Base (take-off and landing): [0, 0]" in user
    assert "O1: every cell with 2 <= x <= 3 and 2 <= y <= 3" in user
    assert "R1: every cell with 5 <= x <= 6 and 3 <= y <= 4" in user
    assert "C1 at [1, 6]" in user and "C2 at [6, 6]" in user
    assert INSTRUCTION in user
    for c in CONTRACTS:
        assert f"- {c.name}: {c.summary()}" in user
    assert '"type" is one of: "move", "inspect", "return_to_base"' in user
    assert "$" not in user  # every placeholder was filled


def test_json_schema_can_be_turned_off(grid):
    p, fake = planner(GOOD_JSON, use_json_schema=False, temperature=0.7)
    p.plan(INSTRUCTION, grid, CONTRACTS)
    assert fake.calls[0].json_schema is None and fake.calls[0].temperature == 0.7


# ----------------------------------------------------------------------------- retries


def test_broken_json_then_fixed_on_retry(grid):
    p, fake = planner('{"actions": [{"type": "move", "waypoint": [1, 2]', GOOD_JSON)
    result = p.plan(INSTRUCTION, grid, CONTRACTS)
    assert result.plan.actions == GOOD_PLAN.actions
    assert [(a.ok, a.error_kind) for a in result.attempts] == [(False, "json"), (True, None)]
    assert not result.first_try_valid
    retry_prompt = fake.calls[1].user
    assert "Your previous answer could not be used" in retry_prompt and "not valid JSON" in retry_prompt
    assert '{"actions": [{"type": "move", "waypoint": [1, 2]' in retry_prompt


def test_schema_error_then_fixed_on_retry(grid):
    p, fake = planner('{"actions": [{"type": "inspect", "waypoint": [1, 6]}]}', GOOD_JSON)
    result = p.plan(INSTRUCTION, grid, CONTRACTS)
    assert [a.error_kind for a in result.attempts] == ["schema", None]
    assert "actions.0: an inspect action needs a 'target' checkpoint id" in fake.calls[1].user


def test_broken_three_times_raises_with_every_attempt(grid):
    p, fake = planner("not json", '{"actions": "nope"}', "```json\n{oops}\n```", GOOD_JSON)
    with pytest.raises(PlanGenerationError, match="no valid plan after 3 attempts") as info:
        p.plan(INSTRUCTION, grid, CONTRACTS)
    attempts = info.value.attempts
    assert [a.raw_text for a in attempts] == ["not json", '{"actions": "nope"}', "```json\n{oops}\n```"]
    assert [a.error_kind for a in attempts] == ["json", "schema", "json"]
    assert fake.remaining == 1  # the 4th (valid) reply was never requested


def test_max_retries_is_configurable(grid):
    p, _ = planner("x", "y", GOOD_JSON, max_retries=1)
    with pytest.raises(PlanGenerationError) as info:
        p.plan(INSTRUCTION, grid, CONTRACTS)
    assert len(info.value.attempts) == 2


def test_provider_outage_is_not_a_format_failure(grid):
    p, fake = planner(LLMUnavailableError("cannot reach Ollama"), GOOD_JSON)
    with pytest.raises(LLMUnavailableError):
        p.plan(INSTRUCTION, grid, CONTRACTS)
    assert len(fake.calls) == 1


# ----------------------------------------------------------------------------- safety is the verifier's job


def test_unsafe_plan_parses_fine_and_the_verifier_catches_it(grid):
    p, _ = planner(UNSAFE_JSON)
    result = p.plan(INSTRUCTION, grid, CONTRACTS)  # the planner accepts it: format is fine
    assert result.first_try_valid and len(result.plan) == 4

    report = verify(result.plan, grid, CONTRACTS)
    assert not report.passed
    cex = report.first_violation
    assert cex.contract_name == "no_fly_zone"
    assert cex.step_index == 2
    assert cex.reason == "step 2 (move to (6,0)) enters restricted zone R1 at (6,4)"
    assert report.safe_steps == [0, 1, 3]


def test_good_llm_plan_passes_the_verifier(grid):
    p, _ = planner(GOOD_JSON)
    assert verify(p.plan(INSTRUCTION, grid, CONTRACTS).plan, grid, CONTRACTS).passed


# ----------------------------------------------------------------------------- recording raw responses


def test_every_raw_response_is_saved_as_jsonl(grid, tmp_path):
    log = tmp_path / "logs" / "planner.jsonl"
    p, _ = planner("garbage", UNSAFE_JSON, record_path=log)
    result = p.plan(INSTRUCTION, grid, CONTRACTS, run_id="run-1")
    rows = list(read_jsonl(log))
    assert len(rows) == 2
    assert all(r["kind"] == "plan" and r["run_id"] == "run-1" and r["map"] == "small_field" for r in rows)
    assert rows[0]["raw_text"] == "garbage" and rows[0]["ok"] is False and rows[0]["error_kind"] == "json"
    assert "plan" not in rows[0]
    assert rows[1]["ok"] is True and rows[1]["plan"]["actions"][2] == {"type": "move", "waypoint": [6, 0], "target": None}
    assert rows[1]["instruction"] == INSTRUCTION and rows[1]["latency_s"] >= 0 and rows[1]["completion_tokens"] > 0
    assert result.run_id == "run-1"


def test_failed_runs_are_saved_too(grid, tmp_path):
    log = tmp_path / "planner.jsonl"
    p, _ = planner("a", "b", "c", record_path=log)
    with pytest.raises(PlanGenerationError):
        p.plan(INSTRUCTION, grid, CONTRACTS)
    assert [r["raw_text"] for r in read_jsonl(log)] == ["a", "b", "c"]


def test_from_config_uses_settings_and_log_dir(tmp_path):
    cfg_path = tmp_path / "llm.yaml"
    cfg_path.write_text(f"provider: fake\nmax_retries: 0\nlog_dir: {tmp_path.as_posix()}/logs\n", encoding="utf-8")
    p = LLMPlanner.from_config(load_llm_config(cfg_path, env={}))
    assert isinstance(p.provider, FakeLLM) and p.max_retries == 0
    assert p.record_path == tmp_path / "logs" / "planner.jsonl"


# ----------------------------------------------------------------------------- confirmed contracts only


def test_planner_refuses_unconfirmed_proposals(grid):
    p, fake = planner(GOOD_JSON)
    proposal = ContractProposal(instruction=INSTRUCTION, proposed=CONTRACTS)
    with pytest.raises(UnconfirmedContractsError):
        p.plan(INSTRUCTION, grid, proposal)
    assert fake.calls == []


def test_plan_for_mission_requires_confirmation_and_stores_a_version(grid):
    mission = Mission(instruction=INSTRUCTION, grid=grid, contracts=CONTRACTS)
    p, fake = planner(GOOD_JSON)
    with pytest.raises(UnconfirmedContractsError, match="not confirmed"):
        p.plan_for_mission(mission)
    assert fake.calls == []

    mission.confirm_contracts()
    result = p.plan_for_mission(mission)
    assert result.plan.version == 1 and mission.current_plan == result.plan
    assert mission.status == MissionStatus.PLANNED
