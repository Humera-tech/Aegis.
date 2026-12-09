"""Mission: instruction, map, contracts, status, plan versions."""

from __future__ import annotations

import uuid
from enum import Enum

from pydantic import BaseModel, Field

from aegis.contracts.schema import Contract, ContractProposal, ContractSet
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
    contracts_confirmed: bool = False
    status: MissionStatus = MissionStatus.DRAFT
    plans: list[Plan] = Field(default_factory=list)

    @property
    def current_plan(self) -> Plan | None:
        return self.plans[-1] if self.plans else None

    def propose_contracts(self, proposal: "ContractProposal") -> None:
        """Attach LLM-proposed contracts. They stay unconfirmed until confirm_contracts()."""
        self.contracts = list(proposal.proposed)
        self.contracts_confirmed = False
        self.status = MissionStatus.DRAFT

    def confirm_contracts(self, edited: list[Contract] | None = None) -> None:
        """Operator approval of the current (or `edited`) contracts. Planning is refused before this."""
        if edited is not None:
            self.contracts = list(ContractSet(contracts=list(edited)).contracts)
        else:
            ContractSet(contracts=self.contracts)  # re-check, e.g. unique names
        self.contracts_confirmed = True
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
