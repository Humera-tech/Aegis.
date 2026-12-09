"""Pydantic models for the Contract DSL."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from aegis.contracts.templates import (
    BatteryReserve,
    NoFlyZone,
    ObstacleAvoidance,
    ReturnToBase,
    Sequencing,
    WaypointCoverage,
)
from aegis.core.errors import ContractError

# One contract of any type. JSON objects are told apart by their "type" field.
Contract = Annotated[
    Union[NoFlyZone, ObstacleAvoidance, BatteryReserve, WaypointCoverage, Sequencing, ReturnToBase],
    Field(discriminator="type"),
]

_contract_adapter: TypeAdapter[Contract] = TypeAdapter(Contract)


class ContractSet(BaseModel):
    """The contracts of one mission. Contract names must be unique."""

    model_config = ConfigDict(frozen=True)

    contracts: list[Contract] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_names(self) -> "ContractSet":
        names = [c.name for c in self.contracts]
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            raise ValueError(f"duplicate contract names: {dupes} (give each contract a distinct 'name')")
        return self

    def __iter__(self):  # type: ignore[override]
        return iter(self.contracts)

    def __len__(self) -> int:
        return len(self.contracts)


class ContractProposal(BaseModel):
    """Contracts suggested by the LLM extractor, waiting for an operator.

    A proposal is always unconfirmed and deliberately NOT iterable, so it cannot be handed to the
    compiler, the verifier or the planner by mistake: they raise UnconfirmedContractsError.
    The only way out is `confirm_contracts()`, which an operator-facing action (UI/API) calls,
    optionally with an edited list. AEGIS code never calls it on its own.
    """

    model_config = ConfigDict(frozen=True)

    instruction: str
    proposed: list[Contract]
    confirmed: bool = Field(default=False, frozen=True)

    @model_validator(mode="after")
    def _never_born_confirmed(self) -> "ContractProposal":
        if self.confirmed:
            raise ValueError("a ContractProposal cannot be created confirmed; call confirm_contracts()")
        return self

    def __iter__(self):  # type: ignore[override]
        from aegis.core.errors import UnconfirmedContractsError

        raise UnconfirmedContractsError("contracts proposed by the LLM must be confirmed first: call confirm_contracts()")

    def confirm_contracts(self, edited: list[Contract] | list[dict[str, Any]] | None = None) -> ContractSet:
        """Operator approval. Returns the final ContractSet (the proposal itself, or `edited`)."""
        if edited is None:
            return ContractSet(contracts=list(self.proposed))
        return parse_contracts([c if isinstance(c, dict) else c.model_dump(mode="json") for c in edited])


def parse_contract(data: dict[str, Any]) -> Contract:
    try:
        return _contract_adapter.validate_python(data)
    except ValidationError as exc:
        raise ContractError(f"invalid contract {data!r}: {exc}") from exc


def parse_contracts(data: list[dict[str, Any]] | dict[str, Any]) -> ContractSet:
    """Accepts either a list of contract objects or {"contracts": [...]}."""
    if isinstance(data, list):
        data = {"contracts": data}
    try:
        return ContractSet.model_validate(data)
    except ValidationError as exc:
        raise ContractError(f"invalid contract set: {exc}") from exc


def load_contracts(path: str | Path) -> ContractSet:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ContractError(f"cannot read contracts from {path}: {exc}") from exc
    return parse_contracts(data)
