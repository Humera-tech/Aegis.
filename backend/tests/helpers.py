"""Helpers to write plans tersely in tests, plus a plan that passes every contract on small_field."""

from __future__ import annotations

from aegis.core.plan import Action, ActionType, Plan


def move(x: int, y: int) -> Action:
    return Action(type=ActionType.MOVE, waypoint=(x, y))


def inspect(cp: str, x: int, y: int) -> Action:
    return Action(type=ActionType.INSPECT, waypoint=(x, y), target=cp)


def rtb(x: int = 0, y: int = 0) -> Action:
    return Action(type=ActionType.RETURN_TO_BASE, waypoint=(x, y))


def plan(*actions: Action) -> Plan:
    return Plan(actions=list(actions))


# A plan that satisfies every contract on small_field (30 battery units with default costs).
GOOD_PLAN = plan(
    inspect("C1", 1, 6),  # step 0
    inspect("C2", 6, 6),  # step 1
    move(7, 6),           # step 2
    move(7, 0),           # step 3
    rtb(0, 0),            # step 4
)
