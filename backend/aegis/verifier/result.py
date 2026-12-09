"""VerificationResult model."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, computed_field

from aegis.core.plan import Action
from aegis.core.trace import ExecutionTrace
from aegis.verifier.counterexample import Counterexample


class ContractCheck(BaseModel):
    """Outcome of one contract."""

    model_config = ConfigDict(frozen=True)

    name: str
    type: str
    formula: str
    passed: bool
    violation_count: int = Field(
        default=0,
        description="How badly it fails: violating states for an invariant G(...), failing parts for a "
        "conjunction (e.g. missing checkpoints, out-of-order pairs), else 1. 0 when passed. The repair "
        "loop uses it to tell whether an attempt made progress.",
    )


class StepStatus(BaseModel):
    """Whether one plan step is safe. Repair keeps safe steps locked and only edits unsafe ones."""

    model_config = ConfigDict(frozen=True)

    index: int
    action: Action
    safe: bool
    violated_by: list[str] = Field(default_factory=list, description="Names of the contracts this step breaks.")


class VerificationResult(BaseModel):
    """Everything verify() found out about one plan."""

    model_config = ConfigDict(frozen=True)

    passed: bool
    checks: list[ContractCheck]
    violations: list[Counterexample] = Field(
        description="One counterexample per broken contract (first violation), plus one per "
        "structural problem; ordered by trace position."
    )
    steps: list[StepStatus]
    trace: ExecutionTrace

    @computed_field  # type: ignore[prop-decorator]
    @property
    def safe_steps(self) -> list[int]:
        return [s.index for s in self.steps if s.safe]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def unsafe_steps(self) -> list[int]:
        return [s.index for s in self.steps if not s.safe]

    @property
    def first_violation(self) -> Counterexample | None:
        return self.violations[0] if self.violations else None

    def violation_for(self, contract_name: str) -> Counterexample | None:
        return next((v for v in self.violations if v.contract_name == contract_name), None)
