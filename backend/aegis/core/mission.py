"""Mission: instruction, map, contracts, status, plan versions."""

from __future__ import annotations

import hashlib
import json
import uuid
from enum import Enum
from typing import Iterable

from pydantic import BaseModel, Field, computed_field

from aegis.contracts.schema import Contract, ContractProposal, ContractSet
from aegis.core.errors import UnconfirmedContractsError
from aegis.core.grid import Grid
from aegis.core.plan import Plan
from aegis.core.state import DroneConfig


class MissionStatus(str, Enum):
    DRAFT = "draft"                            # instruction + map known, contracts not confirmed
    CONTRACTS_CONFIRMED = "contracts_confirmed"
    PLANNED = "planned"                        # at least one plan version exists
    VERIFIED = "verified"                      # current plan passed verification
    EXECUTING = "executing"
    COMPLETED = "completed"
    ABORTED = "aborted"


class Mission(BaseModel):
    """Everything AEGIS knows about one mission. Plan versions are append-only."""

    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    instruction: str
    map_name: str | None = None
    grid: Grid
    drone: DroneConfig = Field(default_factory=DroneConfig)
    contracts: list[Contract] = Field(default_factory=list)
    confirmed_contracts_hash: str | None = Field(
        default=None,
        description="contracts_hash() at the moment the operator confirmed. Any later change to "
        "`contracts` (replace, append, edit in place) makes it stale.",
    )
    status: MissionStatus = MissionStatus.DRAFT
    plans: list[Plan] = Field(default_factory=list)

    @property
    def current_plan(self) -> Plan | None:
        return self.plans[-1] if self.plans else None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def contracts_confirmed(self) -> bool:
        """True only if the operator confirmed exactly the contracts the mission has now."""
        return self.confirmed_contracts_hash is not None and self.confirmed_contracts_hash == self.contracts_hash()

    def contracts_hash(self) -> str:
        return contracts_hash(self.contracts)

    def require_confirmed_contracts(self) -> list[Contract]:
        """The contracts, if confirmed and unchanged since; otherwise UnconfirmedContractsError.

        The compiler, verifier, planner and repair loop call this before using a mission's contracts.
        """
        if self.confirmed_contracts_hash is None:
            raise UnconfirmedContractsError(
                f"mission {self.id}: contracts are not confirmed yet; call mission.confirm_contracts() first"
            )
        if self.confirmed_contracts_hash != self.contracts_hash():
            raise UnconfirmedContractsError(
                f"mission {self.id}: contracts changed after they were confirmed; "
                "they must be confirmed again (mission.confirm_contracts())"
            )
        return list(self.contracts)

    def propose_contracts(self, proposal: ContractProposal) -> None:
        """Attach LLM-proposed contracts. They stay unconfirmed until confirm_contracts()."""
        self.contracts = list(proposal.proposed)
        self.confirmed_contracts_hash = None
        self.status = MissionStatus.DRAFT

    def confirm_contracts(self, edited: list[Contract] | None = None) -> None:
        """Operator approval of the current (or `edited`) contracts. Planning is refused before this."""
        if edited is not None:
            self.contracts = list(ContractSet(contracts=list(edited)).contracts)
        else:
            ContractSet(contracts=self.contracts)  # re-check, e.g. unique names
        self.confirmed_contracts_hash = self.contracts_hash()
        if self.status == MissionStatus.DRAFT:
            self.status = MissionStatus.CONTRACTS_CONFIRMED

    def add_plan(self, plan: Plan) -> Plan:
        """Store a new plan version. The version number is assigned here (1, 2, 3, ...)."""
        parent = self.current_plan.version if self.current_plan else None
        stored = plan.model_copy(update={"version": len(self.plans) + 1, "parent_version": parent})
        self.plans.append(stored)
        if self.status in (MissionStatus.DRAFT, MissionStatus.CONTRACTS_CONFIRMED, MissionStatus.VERIFIED):
            self.status = MissionStatus.PLANNED
        return stored


def contracts_hash(contracts: Iterable[Contract]) -> str:
    """SHA-256 of the contracts' canonical JSON (order matters, names and parameters included)."""
    canonical = json.dumps([c.model_dump(mode="json") for c in contracts], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
