"""Unit tests: contract DSL and LTLf compiler."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from aegis.contracts.compiler import compile_contract, compile_contracts
from aegis.contracts.schema import ContractSet, load_contracts, parse_contract, parse_contracts
from aegis.contracts.templates import (
    BatteryReserve,
    ContractType,
    NoFlyZone,
    ObstacleAvoidance,
    ReturnToBase,
    Sequencing,
    WaypointCoverage,
)
from aegis.core.errors import ContractCompileError, ContractError
from aegis.core.grid import Grid

ALL_SIX = [
    {"type": "no_fly_zone", "zones": ["R1"]},
    {"type": "obstacle_avoidance"},
    {"type": "battery_reserve", "min_percent": 25},
    {"type": "waypoint_coverage"},
    {"type": "sequencing", "order": ["C1", "C2"]},
    {"type": "return_to_base"},
]


def test_parse_each_type_by_discriminator():
    parsed = [parse_contract(d) for d in ALL_SIX]
    assert [type(c) for c in parsed] == [
        NoFlyZone, ObstacleAvoidance, BatteryReserve, WaypointCoverage, Sequencing, ReturnToBase
    ]
    assert [c.type for c in parsed] == list(ContractType)


def test_default_names():
    names = [parse_contract(d).name for d in ALL_SIX]
    assert names == [
        "no_fly_zone(R1)", "obstacle_avoidance", "battery_reserve(25%)",
        "coverage", "sequence(C1<C2)", "return_to_base",
    ]
    assert parse_contract({"type": "return_to_base", "name": "home"}).name == "home"


def test_defaults():
    b = BatteryReserve()
    assert b.min_percent == 20 and b.require_return is True
    assert NoFlyZone().zones is None and WaypointCoverage().checkpoints is None


@pytest.mark.parametrize(
    "bad",
    [
        {"type": "teleport"},
        {"zones": ["R1"]},                                        # no type
        {"type": "battery_reserve", "min_percent": 120},
        {"type": "sequencing", "order": ["C1"]},                  # needs two
        {"type": "sequencing", "order": ["C1", "C1"]},
        {"type": "no_fly_zone", "zone": ["R1"]},                  # typo -> extra field rejected
    ],
)
def test_invalid_contracts_raise(bad):
    with pytest.raises(ContractError):
        parse_contract(bad)


def test_contract_set_rejects_duplicate_names():
    with pytest.raises(ContractError, match="duplicate"):
        parse_contracts([{"type": "obstacle_avoidance"}, {"type": "obstacle_avoidance"}])
    ok = parse_contracts({"contracts": ALL_SIX})
    assert len(ok) == 6


def test_contracts_are_immutable():
    with pytest.raises(ValidationError):
        NoFlyZone().zones = ["X"]  # type: ignore[misc]


def test_load_contracts_and_json_round_trip(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(json.dumps(ALL_SIX), encoding="utf-8")
    cs = load_contracts(path)
    again = ContractSet.model_validate_json(cs.model_dump_json())
    assert again == cs
    with pytest.raises(ContractError):
        load_contracts(tmp_path / "missing.json")


@pytest.mark.parametrize(
    "contract, formula",
    [
        (NoFlyZone(zones=["R1"]), "G(!in_zone:R1)"),
        (NoFlyZone(), "G(!in_restricted)"),
        (ObstacleAvoidance(), "G(in_bounds & !in_obstacle)"),
        (BatteryReserve(min_percent=20), "G(battery_ok:20 & can_return:20)"),
        (BatteryReserve(min_percent=12.5, require_return=False), "G(battery_ok:12.5)"),
        (WaypointCoverage(), "F(inspected:C1) & F(inspected:C2)"),
        (WaypointCoverage(checkpoints=["C2"]), "F(inspected:C2)"),
        (Sequencing(order=["C2", "C1"]), "(!inspected:C1 W inspected:C2)"),
        (ReturnToBase(), "F(last & at_base)"),
    ],
)
def test_compiler_output(grid, contract, formula):
    assert compile_contract(contract, grid).formula_text == formula


def test_compiler_is_deterministic(grid):
    a = [c.formula_text for c in compile_contracts([parse_contract(d) for d in ALL_SIX], grid)]
    b = [c.formula_text for c in compile_contracts([parse_contract(d) for d in ALL_SIX], grid)]
    assert a == b


def test_long_sequence_compiles_to_pairwise_precedence(grid):
    # small_field only has two checkpoints; build a variant with three.
    g3 = Grid.from_dict({**grid.model_dump(), "checkpoints": [
        {"id": "A", "pos": [1, 1]}, {"id": "B", "pos": [2, 1]}, {"id": "C", "pos": [3, 1]}]})
    text = compile_contract(Sequencing(order=["A", "B", "C"]), g3).formula_text
    assert text == "(!inspected:B W inspected:A) & (!inspected:C W inspected:B)"


@pytest.mark.parametrize(
    "contract, message",
    [
        (NoFlyZone(zones=["R9"]), "unknown restricted zone"),
        (WaypointCoverage(checkpoints=["C1", "C7"]), "unknown checkpoint"),
        (Sequencing(order=["C1", "X"]), "unknown checkpoint"),
    ],
)
def test_compiler_rejects_unknown_ids(grid, contract, message):
    with pytest.raises(ContractCompileError, match=message):
        compile_contract(contract, grid)
