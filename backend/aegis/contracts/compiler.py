"""Deterministic Contract DSL -> LTLf compiler (no LLM)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Iterable

from aegis.contracts.schema import Contract, ContractProposal
from aegis.contracts.templates import (
    BatteryReserve,
    NoFlyZone,
    ObstacleAvoidance,
    ReturnToBase,
    Sequencing,
    WaypointCoverage,
)
from aegis.core.errors import ContractCompileError, UnconfirmedContractsError
from aegis.core.grid import Grid
from aegis.verifier import propositions as P
if TYPE_CHECKING:
    from aegis.core.mission import Mission

from aegis.verifier.ltlf import LAST, TRUE, F, Formula, G, W, all_of, atom


@dataclass(frozen=True)
class CompiledContract:
    contract: Contract
    formula: Formula

    @property
    def name(self) -> str:
        return self.contract.name

    @property
    def formula_text(self) -> str:
        return str(self.formula)


def _check_ids(kind: str, given: Iterable[str], known: list[str], contract_name: str) -> None:
    unknown = [x for x in given if x not in known]
    if unknown:
        raise ContractCompileError(
            f"contract {contract_name!r} refers to unknown {kind}(s) {unknown}; the map has {known}"
        )


def check_references(contract: Contract, grid: Grid) -> None:
    """Raise ContractCompileError if the contract names a zone or checkpoint the map does not have.

    Read-only check, also used by the extractor to reject bad LLM proposals; it compiles nothing.
    """
    c = contract
    if isinstance(c, NoFlyZone) and c.zones is not None:
        _check_ids("restricted zone", c.zones, grid.zone_ids, c.name)
    elif isinstance(c, WaypointCoverage) and c.checkpoints is not None:
        _check_ids("checkpoint", c.checkpoints, grid.checkpoint_ids, c.name)
    elif isinstance(c, Sequencing):
        _check_ids("checkpoint", c.order, grid.checkpoint_ids, c.name)


def compile_contract(contract: Contract, grid: Grid) -> CompiledContract:
    """Translate one contract into an LTLf formula over the atoms in verifier/propositions.py.

    | contract           | formula                                                   |
    |--------------------|-----------------------------------------------------------|
    | no_fly_zone        | G(!in_zone:Z1 & !in_zone:Z2 ...)   or G(!in_restricted)   |
    | obstacle_avoidance | G(in_bounds & !in_obstacle)                               |
    | battery_reserve    | G(battery_ok:P)   or G(battery_ok:P & can_return:P)       |
    | waypoint_coverage  | F(inspected:C1) & F(inspected:C2) ...                     |
    | sequencing [A,B,C] | (!inspected:B W inspected:A) & (!inspected:C W inspected:B)|
    | return_to_base     | F(last & at_base)                                         |
    """
    c = contract
    check_references(c, grid)
    if isinstance(c, NoFlyZone):
        if c.zones is None:
            f: Formula = G(~atom(P.IN_RESTRICTED))
        else:
            f = G(all_of(*(~atom(P.in_zone(z)) for z in c.zones)))
    elif isinstance(c, ObstacleAvoidance):
        f = G(atom(P.IN_BOUNDS) & ~atom(P.IN_OBSTACLE))
    elif isinstance(c, BatteryReserve):
        body = atom(P.battery_ok(c.min_percent))
        if c.require_return:
            body = body & atom(P.can_return(c.min_percent))
        f = G(body)
    elif isinstance(c, WaypointCoverage):
        targets = grid.checkpoint_ids if c.checkpoints is None else c.checkpoints
        f = all_of(*(F(atom(P.inspected(cp))) for cp in targets)) if targets else TRUE
    elif isinstance(c, Sequencing):
        f = all_of(
            *(
                W(~atom(P.inspected(later)), atom(P.inspected(earlier)))
                for earlier, later in zip(c.order, c.order[1:])
            )
        )
    elif isinstance(c, ReturnToBase):
        f = F(LAST & atom(P.AT_BASE))
    else:  # pragma: no cover - the Contract union is closed
        raise ContractCompileError(f"no compiler rule for contract {c!r}")
    return CompiledContract(contract=c, formula=f)


def compile_contracts(contracts: Iterable[Contract], grid: Grid) -> list[CompiledContract]:
    if isinstance(contracts, ContractProposal):
        raise UnconfirmedContractsError("contracts proposed by the LLM must be confirmed first: call confirm_contracts()")
    return [compile_contract(c, grid) for c in contracts]


def compile_mission_contracts(mission: "Mission") -> list[CompiledContract]:
    """Compile a mission's contracts; refuses if they are unconfirmed or changed since confirmation."""
    return compile_contracts(mission.require_confirmed_contracts(), mission.grid)
