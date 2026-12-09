"""Chooses repair method by violation type: search for zone/obstacle/battery, LLM for semantic errors."""

from __future__ import annotations

from aegis.contracts.templates import ContractType
from aegis.verifier.counterexample import UNKNOWN_CHECKPOINT, WELL_FORMED, Counterexample
from aegis.verifier.result import VerificationResult

SEARCH = "search"
LLM = "llm"

# Geometric problems: a route has to change, the goals stay. A* fixes them deterministically.
_SEARCH_TYPES = {
    ContractType.NO_FLY_ZONE.value,        # includes corner clips
    ContractType.OBSTACLE_AVOIDANCE.value,  # includes leaving the map
    ContractType.BATTERY_RESERVE.value,
    ContractType.RETURN_TO_BASE.value,
}
# Semantic problems: what to do (which checkpoint, in what order) has to change. The LLM proposes.
_LLM_TYPES = {ContractType.WAYPOINT_COVERAGE.value, ContractType.SEQUENCING.value}


def repair_method(v: Counterexample) -> str:
    if v.contract_type == WELL_FORMED:
        return LLM if v.issue == UNKNOWN_CHECKPOINT else SEARCH  # wrong cell / off map / wrong home: routing
    if v.contract_type in _SEARCH_TYPES:
        return SEARCH
    if v.contract_type in _LLM_TYPES:
        return LLM
    raise ValueError(f"no repair route for contract type {v.contract_type!r}")


# Among LLM repairs: a missing checkpoint can cause an ordering violation (B is inspected while A
# never is), never the other way round, so coverage goes first; inserting the missing inspection at
# a point the ordering allows often fixes both.
_LLM_RANK = {ContractType.WAYPOINT_COVERAGE.value: 0, WELL_FORMED: 1, ContractType.SEQUENCING.value: 2}


def priority(v: Counterexample) -> tuple[int, int, int]:
    """Geometric (search) violations first, then coverage, unknown ids, ordering; then trace position."""
    if repair_method(v) == SEARCH:
        return (0, 0, v.trace_index)
    return (1, _LLM_RANK.get(v.contract_type, 3), v.trace_index)


def next_violation(result: VerificationResult) -> Counterexample | None:
    """The one violation to fix next; the loop re-verifies after every fix."""
    return min(result.violations, key=priority) if result.violations else None


def violation_key(v: Counterexample) -> str:
    """Identity of a violation across attempts ('the same violation')."""
    return f"{WELL_FORMED}:{v.issue}" if v.contract_type == WELL_FORMED else v.contract_name


def severity(result: VerificationResult, key: str) -> int:
    """How badly `result` still breaks the violation `key` (0 = fixed). See ContractCheck.violation_count."""
    if key.startswith(f"{WELL_FORMED}:"):
        issue = key.split(":", 1)[1]
        return sum(1 for v in result.violations if v.contract_type == WELL_FORMED and v.issue == issue)
    for check in result.checks:
        if check.name == key:
            return check.violation_count
    return 0
