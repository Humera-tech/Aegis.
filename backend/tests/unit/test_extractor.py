"""Unit tests: LLM contract extraction and the operator-confirmation gate (FakeLLM only)."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from aegis.contracts.compiler import compile_contracts
from aegis.contracts.extractor import ContractExtractor, parse_contract_output
from aegis.contracts.schema import ContractProposal, ContractSet
from aegis.contracts.templates import NoFlyZone, ReturnToBase, WaypointCoverage
from aegis.core.errors import ContractExtractionError, UnconfirmedContractsError
from aegis.core.mission import Mission, MissionStatus
from aegis.llm.providers.fake import FakeLLM
from aegis.llm.structured import OutputRejected
from aegis.utils.serialization import read_jsonl
from aegis.verifier.verifier import Verifier
from tests.helpers import GOOD_PLAN

INSTRUCTION = "Inspect C1 and then C2, stay out of R1, keep 25% battery and land back at base."

VALID = json.dumps(
    {
        "contracts": [
            {"type": "no_fly_zone", "zones": ["R1"]},
            {"type": "obstacle_avoidance"},
            {"type": "battery_reserve", "min_percent": 25},
            {"type": "waypoint_coverage", "checkpoints": ["C1", "C2"]},
            {"type": "sequencing", "order": ["C1", "C2"]},
            {"type": "return_to_base"},
        ]
    }
)
UNKNOWN_TYPE = json.dumps({"contracts": [{"type": "max_altitude", "meters": 120}, {"type": "return_to_base"}]})
UNKNOWN_ZONE = json.dumps({"contracts": [{"type": "no_fly_zone", "zones": ["AIRPORT"]}]})


def extractor(*responses, **kwargs) -> tuple[ContractExtractor, FakeLLM]:
    fake = FakeLLM(responses)
    return ContractExtractor(fake, **kwargs), fake


# ----------------------------------------------------------------------------- parsing


def test_parse_valid_output(grid):
    cs = parse_contract_output(VALID, grid)
    assert [c.name for c in cs] == [
        "no_fly_zone(R1)", "obstacle_avoidance", "battery_reserve(25%)",
        "coverage(C1,C2)", "sequence(C1<C2)", "return_to_base",
    ]
    assert parse_contract_output('[{"type": "return_to_base"}]', grid).contracts == [ReturnToBase()]


@pytest.mark.parametrize(
    "text, kind, fragment",
    [
        (UNKNOWN_TYPE, "schema", "max_altitude"),
        ('{"contracts": [{"type": "battery_reserve", "min_percent": 150}]}', "schema", "min_percent"),
        ('{"contracts": [{"type": "no_fly_zone", "zone": ["R1"]}]}', "schema", "zone"),
        ('{"contracts": [{"type": "return_to_base"}, {"type": "return_to_base"}]}', "schema", "duplicate"),
        ('{"rules": []}', "schema", "unexpected keys ['rules']"),
        ('{"contracts": {"type": "return_to_base"}}', "schema", "expected"),
        ("I think the rules are: avoid R1.", "json", "not valid JSON"),
        (UNKNOWN_ZONE, "reference", "unknown restricted zone(s) ['AIRPORT']"),
        ('{"contracts": [{"type": "sequencing", "order": ["C1", "C9"]}]}', "reference", "unknown checkpoint(s) ['C9']"),
    ],
)
def test_parse_rejects(grid, text, kind, fragment):
    with pytest.raises(OutputRejected) as info:
        parse_contract_output(text, grid)
    assert info.value.kind == kind and fragment in info.value.message


# ----------------------------------------------------------------------------- extraction


def test_valid_extraction_is_returned_unconfirmed(grid):
    ex, fake = extractor(VALID)
    result = ex.extract(INSTRUCTION, grid)
    proposal = result.proposal
    assert isinstance(proposal, ContractProposal) and proposal.confirmed is False
    assert len(proposal.proposed) == 6 and proposal.instruction == INSTRUCTION
    assert len(result.attempts) == 1 and result.attempts[0].ok
    user = fake.calls[0].user
    assert INSTRUCTION in user and "R1: every cell" in user and '"type": "no_fly_zone"' in user
    assert fake.calls[0].json_schema == ContractSet.model_json_schema()


def test_unknown_contract_type_is_rejected_then_fixed(grid):
    ex, fake = extractor(UNKNOWN_TYPE, VALID)
    result = ex.extract(INSTRUCTION, grid)
    assert [a.error_kind for a in result.attempts] == ["schema", None]
    assert "max_altitude" in fake.calls[1].user  # the rejection reason went back to the LLM


def test_unknown_contract_type_three_times_raises(grid):
    ex, _ = extractor(UNKNOWN_TYPE, UNKNOWN_TYPE, UNKNOWN_TYPE)
    with pytest.raises(ContractExtractionError, match="no valid contracts after 3 attempts") as info:
        ex.extract(INSTRUCTION, grid)
    assert [a.error_kind for a in info.value.attempts] == ["schema"] * 3


def test_unknown_map_id_is_rejected_then_fixed(grid):
    ex, fake = extractor(UNKNOWN_ZONE, VALID)
    result = ex.extract(INSTRUCTION, grid)
    assert [a.error_kind for a in result.attempts] == ["reference", None]
    assert "the map has ['R1']" in fake.calls[1].user


def test_extraction_attempts_are_saved(grid, tmp_path):
    log = tmp_path / "extractor.jsonl"
    ex, _ = extractor("nope", VALID, record_path=log)
    ex.extract(INSTRUCTION, grid, run_id="r9")
    rows = list(read_jsonl(log))
    assert [(r["kind"], r["run_id"], r["ok"]) for r in rows] == [("contracts", "r9", False), ("contracts", "r9", True)]
    assert rows[0]["raw_text"] == "nope"


# ----------------------------------------------------------------------------- confirmation gate


def test_unconfirmed_proposal_cannot_reach_compiler_verifier_or_iteration(grid):
    proposal = extractor(VALID)[0].extract(INSTRUCTION, grid).proposal
    with pytest.raises(UnconfirmedContractsError):
        compile_contracts(proposal, grid)
    with pytest.raises(UnconfirmedContractsError):
        Verifier(grid, proposal)
    with pytest.raises(UnconfirmedContractsError):
        list(proposal)


def test_proposal_cannot_be_created_confirmed():
    with pytest.raises(ValidationError, match="cannot be created confirmed"):
        ContractProposal(instruction="x", proposed=[], confirmed=True)
    with pytest.raises(ValidationError):
        ContractProposal(instruction="x", proposed=[]).confirmed = True  # type: ignore[misc]


def test_confirm_contracts_unlocks_verification(grid):
    proposal = extractor(VALID)[0].extract(INSTRUCTION, grid).proposal
    confirmed = proposal.confirm_contracts()
    assert isinstance(confirmed, ContractSet) and len(confirmed) == 6
    assert proposal.confirmed is False  # the proposal object itself never changes
    report = Verifier(grid, confirmed).verify(GOOD_PLAN)
    assert report.passed


def test_operator_can_edit_before_confirming(grid):
    proposal = extractor(VALID)[0].extract(INSTRUCTION, grid).proposal
    edited = proposal.confirm_contracts([NoFlyZone(), {"type": "waypoint_coverage"}])
    assert [c.name for c in edited] == ["no_fly_zone", "coverage"]
    assert edited.contracts[1] == WaypointCoverage()


def test_mission_flow_propose_then_confirm(grid):
    proposal = extractor(VALID)[0].extract(INSTRUCTION, grid).proposal
    mission = Mission(instruction=INSTRUCTION, grid=grid)
    mission.propose_contracts(proposal)
    assert mission.contracts_confirmed is False and mission.status == MissionStatus.DRAFT
    assert len(mission.contracts) == 6
    mission.confirm_contracts()
    assert mission.contracts_confirmed is True and mission.status == MissionStatus.CONTRACTS_CONFIRMED
    mission.propose_contracts(proposal)  # a fresh proposal resets confirmation
    assert mission.contracts_confirmed is False


def test_proposal_round_trips_through_json(grid):
    proposal = extractor(VALID)[0].extract(INSTRUCTION, grid).proposal
    again = ContractProposal.model_validate_json(proposal.model_dump_json())
    assert again == proposal and again.confirmed is False


# ----------------------------------------------------------------------------- confirmation hash


def _confirmed_mission(grid) -> Mission:
    m = Mission(instruction=INSTRUCTION, grid=grid, contracts=[NoFlyZone(), ReturnToBase()])
    m.confirm_contracts()
    return m


@pytest.mark.parametrize(
    "change",
    [
        lambda m: setattr(m, "contracts", [NoFlyZone()]),                    # replace the list
        lambda m: m.contracts.append(WaypointCoverage()),                  # append in place
        lambda m: m.contracts.__setitem__(0, NoFlyZone(zones=["R1"])),     # edit an item in place
        lambda m: m.contracts.reverse(),                                   # reorder
        lambda m: m.contracts.pop(),                                       # remove
    ],
    ids=["replace", "append", "edit", "reorder", "remove"],
)
def test_any_change_after_confirmation_blocks_compiler_verifier_and_planner(grid, change):
    from aegis.contracts.compiler import compile_mission_contracts
    from aegis.planner.llm_planner import LLMPlanner

    m = _confirmed_mission(grid)
    confirmed_hash = m.confirmed_contracts_hash
    assert m.contracts_confirmed and compile_mission_contracts(m) and Verifier.for_mission(m)

    change(m)
    assert m.contracts_confirmed is False
    assert m.confirmed_contracts_hash == confirmed_hash  # the stored hash is untouched; it is just stale
    fake = FakeLLM([])
    with pytest.raises(UnconfirmedContractsError, match="changed after they were confirmed"):
        compile_mission_contracts(m)
    with pytest.raises(UnconfirmedContractsError, match="changed after they were confirmed"):
        Verifier.for_mission(m)
    with pytest.raises(UnconfirmedContractsError, match="changed after they were confirmed"):
        LLMPlanner(fake).plan_for_mission(m)
    assert fake.calls == []  # the LLM was never asked

    m.confirm_contracts()  # operator confirms the new set
    assert m.contracts_confirmed and Verifier.for_mission(m)


def test_never_confirmed_mission_is_refused(grid):
    m = Mission(instruction=INSTRUCTION, grid=grid, contracts=[NoFlyZone()])
    with pytest.raises(UnconfirmedContractsError, match="not confirmed yet"):
        Verifier.for_mission(m)


def test_confirmation_survives_json_round_trip_but_not_tampering(grid):
    m = _confirmed_mission(grid)
    data = json.loads(m.model_dump_json())
    assert data["contracts_confirmed"] is True and len(data["confirmed_contracts_hash"]) == 64
    assert Mission.model_validate(data).contracts_confirmed is True
    data["contracts"][0] = {"type": "no_fly_zone", "zones": ["R1"]}   # edited in storage
    assert Mission.model_validate(data).contracts_confirmed is False
    data["contracts_confirmed"] = True                                 # a stored flag cannot force it
    assert Mission.model_validate(data).contracts_confirmed is False


def test_reconfirming_identical_contracts_gives_the_same_hash(grid):
    a, b = _confirmed_mission(grid), _confirmed_mission(grid)
    assert a.confirmed_contracts_hash == b.confirmed_contracts_hash
