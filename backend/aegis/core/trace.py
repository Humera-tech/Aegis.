"""ExecutionTrace: ordered list of states produced by replaying a plan."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, model_validator

from aegis.core.grid import Position
from aegis.core.state import State


class ExecutionTrace(BaseModel):
    """A finite trace s_0 ... s_{n-1}. s_0 is the initial state; it is never empty."""

    model_config = ConfigDict(frozen=True)

    states: list[State]

    @model_validator(mode="after")
    def _non_empty_and_indexed(self) -> "ExecutionTrace":
        if not self.states:
            raise ValueError("a trace needs at least the initial state")
        for i, s in enumerate(self.states):
            if s.index != i:
                raise ValueError(f"state at position {i} has index {s.index}")
        return self

    def __len__(self) -> int:
        return len(self.states)

    def __getitem__(self, i: int) -> State:
        return self.states[i]

    def __iter__(self):  # type: ignore[override]
        return iter(self.states)

    @property
    def final(self) -> State:
        return self.states[-1]

    @property
    def positions(self) -> list[Position]:
        return [s.position for s in self.states]

    def prefix(self, end: int) -> list[State]:
        """States s_0 .. s_end (inclusive)."""
        return self.states[: end + 1]

    def states_for_step(self, step: int) -> list[State]:
        """All states produced by plan step `step`."""
        return [s for s in self.states if s.step == step]
