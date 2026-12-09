"""Deterministic 2D grid simulator: executes a plan step by step.

Movement is the verifier's own flight model (verifier/trace_builder.remaining_path, imported, not
copied): one tick per cell of the straight-line staircase, with corner-touched cells reported.
With no events and drain multiplier 1.0, the simulated states are exactly the states of
build_trace(plan): tested in tests/unit/test_simulation.py.

The only randomness is optional battery noise (`battery_noise`, default 0), drawn from a
random.Random(seed): the same seed always gives the same run.
"""

from __future__ import annotations

import random
from typing import Sequence

from aegis.core.plan import Action, ActionType, Plan
from aegis.core.state import DroneConfig, State, StateStatus
from aegis.simulation.base import Simulator, TickRecord, World
from aegis.verifier.trace_builder import ActionPath, HeadProgress, remaining_path


class GridSimulator(Simulator):
    def __init__(
        self,
        world: World,
        drone: DroneConfig | None = None,
        plan: Plan | Sequence[Action] | None = None,
        seed: int = 0,
        battery_noise: float = 0.0,
        initial: State | None = None,
    ):
        """
        world:          the true world at take-off.
        drone:          the drone model (capacity and nominal costs); the true drain is these costs
                        times world.drain_multiplier (times noise, if any).
        battery_noise:  each tick's drain is multiplied by a factor drawn uniformly from
                        [1 - noise, 1 + noise]. 0 = exact.
        """
        if not 0.0 <= battery_noise < 1.0:
            raise ValueError("battery_noise must be in [0, 1)")
        self.drone = drone or DroneConfig()
        self.seed = seed
        self.battery_noise = battery_noise
        self._rng = random.Random(seed)
        self._world = world
        self._state = initial or State(
            index=0,
            step=None,
            position=world.grid.start_position,
            battery=self.drone.start_battery,
            status=StateStatus.START,
        )
        self._executed: list[Action] = []
        self._remaining: list[Action] = []
        self._leg: list = []            # cells still to fly for the head action
        self._phase = "idle"            # fly | arrive | inspect | idle
        self._history: list[TickRecord] = []
        if plan is not None:
            self.load_plan(plan.actions if isinstance(plan, Plan) else plan)

    # ------------------------------------------------------------------ Simulator interface

    @property
    def world(self) -> World:
        return self._world

    @property
    def state(self) -> State:
        return self._state

    @property
    def tick_count(self) -> int:
        return self._state.index

    @property
    def executed(self) -> list[Action]:
        return list(self._executed)

    @property
    def remaining(self) -> list[Action]:
        return list(self._remaining)

    @property
    def history(self) -> list[TickRecord]:
        return list(self._history)

    @property
    def head_progress(self) -> HeadProgress | None:
        if not self._remaining or self._phase not in ("fly", "arrive", "inspect"):
            return None
        return HeadProgress(leg=tuple(self._leg) if self._phase == "fly" else (), phase=self._phase)

    def remaining_path(self) -> list[ActionPath]:
        """Exactly what the rest of the flight will be, from the current tick (the same function
        the verifier replays with, so the monitor's re-check sees these cells and no others)."""
        return remaining_path(self._state.position, self._remaining, self.head_progress)

    def set_world(self, world: World) -> None:
        self._world = world

    def load_plan(self, actions: Sequence[Action]) -> None:
        self._remaining = list(actions)
        self._start_head()

    def tick(self) -> TickRecord:
        if not self._remaining:
            raise RuntimeError("the plan is finished; nothing left to execute")
        action = self._remaining[0]
        s = self._state
        pos, touched, battery, inspected = s.position, (), s.battery, s.inspected
        inspecting = None
        if self._phase == "fly":
            pos, touched = self._leg.pop(0)
            battery -= self._drain(self.drone.move_cost)
            status = StateStatus.MOVING if self._leg else StateStatus.ARRIVED
        elif self._phase == "arrive":
            status = StateStatus.ARRIVED
        else:  # inspect
            battery -= self._drain(self.drone.inspect_cost)
            status = StateStatus.INSPECTING
            if self._world.grid.checkpoint_at(pos) == action.target:
                inspecting = action.target
                if action.target not in inspected:
                    inspected = (*inspected, action.target)

        step = len(self._executed)
        self._state = State(
            index=s.index + 1,
            step=step,
            position=pos,
            touched=touched,
            battery=round(battery, 6),
            inspected=inspected,
            status=status,
            inspecting=inspecting,
        )
        if self._phase in ("fly", "arrive") and not self._leg:
            self._phase = "inspect" if action.type == ActionType.INSPECT else "done"
        elif self._phase == "inspect":
            self._phase = "done"
        completed = self._phase == "done"
        if completed:
            self._executed.append(action)
            self._remaining.pop(0)
            self._start_head()
        record = TickRecord(tick=self._state.index, step=step, action=action, state=self._state, completed_step=completed)
        self._history.append(record)
        return record

    # ------------------------------------------------------------------ internals

    def _start_head(self) -> None:
        """Start the head action from the current cell: its path comes from remaining_path, the
        function build_trace replays with."""
        if not self._remaining:
            self._leg, self._phase = [], "idle"
            return
        path = remaining_path(self._state.position, self._remaining[:1])[0]
        self._leg = list(path.cells)
        self._phase = "fly" if self._leg else "arrive"

    def _drain(self, nominal: float) -> float:
        cost = nominal * self._world.drain_multiplier
        if self.battery_noise:
            cost *= 1.0 + self._rng.uniform(-self.battery_noise, self.battery_noise)
        return cost

    def run_to_end(self) -> list[TickRecord]:
        """Execute everything left, with no monitoring (used by tests and the no-monitor baseline)."""
        out = []
        while not self.done:
            out.append(self.tick())
        return out
