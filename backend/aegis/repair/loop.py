"""Bounded repair -> re-verify loop (3-5 attempts)."""

from __future__ import annotations

import time
import uuid
from enum import Enum
from pathlib import Path
from typing import Iterable

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from aegis.contracts.schema import Contract
from aegis.core.errors import (
    ConfigError,
    LLMError,
    PlanGenerationError,
    RepairWindowError,
    SearchFailed,
    SpliceRejected,
)
from aegis.core.grid import Grid
from aegis.core.mission import Mission
from aegis.core.plan import Plan
from aegis.core.state import DroneConfig, State
from aegis.llm.client import BACKEND_DIR
from aegis.repair.astar import search_repair
from aegis.repair.dependency import RepairWindow, analyze
from aegis.repair.llm_repairer import LLMRepairer
from aegis.repair.router import LLM, SEARCH, next_violation, repair_method, severity, violation_key
from aegis.repair.splice import lcs_length, preservation_lcs, preserved_locked_steps, splice
from aegis.utils.serialization import append_jsonl
from aegis.verifier.propositions import SafetyRules
from aegis.verifier.result import VerificationResult
from aegis.verifier.verifier import Verifier

DEFAULT_CONFIG_PATH = BACKEND_DIR / "configs" / "verifier.yaml"


# --------------------------------------------------------------------------- configuration


class RepairConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_attempts: int = Field(default=3, ge=3, le=5, description="Attempts per violation (3-5).")
    max_total_attempts: int = Field(default=12, ge=1)
    widen_after_failures: int = Field(default=2, ge=1)
    record_path: str | None = None

    def resolved_record_path(self) -> Path | None:
        if not self.record_path:
            return None
        p = Path(self.record_path)
        return p if p.is_absolute() else BACKEND_DIR / p


def load_repair_config(path: str | Path | None = None) -> RepairConfig:
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    data = {}
    if path.exists():
        try:
            data = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("repair") or {}
        except (yaml.YAMLError, AttributeError) as exc:
            raise ConfigError(f"{path}: invalid YAML or missing 'repair' mapping: {exc}") from exc
    try:
        return RepairConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"{path}: invalid repair settings: {exc}") from exc


# --------------------------------------------------------------------------- records


class RepairStatus(str, Enum):
    ACCEPTED = "accepted"  # the full verifier passes the final plan
    REJECTED = "rejected"  # gave up; needs manual review


class AttemptOutcome(str, Enum):
    FIXED = "fixed"                      # spliced, re-verified, and the targeted violation got smaller
    NOT_FIXED = "not_fixed"              # spliced and re-verified, but the targeted violation did not improve
    DROPPED_INSPECTION = "dropped_inspection"  # the candidate no longer inspects a checkpoint the plan did
    NO_WINDOW = "no_window"              # dependency analysis found nothing to replace
    SEARCH_FAILED = "search_failed"      # A* found no valid route
    LLM_FAILED = "llm_failed"            # the LLM gave no well-formed replacement (after its format retries)
    SPLICE_REJECTED = "splice_rejected"  # the replacement would change/remove/reorder a locked step
    NO_LLM = "no_llm"                    # an LLM repair was needed but no LLM repairer is configured


class RepairAttempt(BaseModel):
    """One verify -> repair -> splice -> verify round, recorded in full for review and experiments."""

    number: int
    violation_key: str
    contract_name: str
    contract_type: str
    violation_reason: str
    step_index: int | None
    method: str = Field(description="search | llm")
    widened_by: int = 0
    window: RepairWindow | None = None
    outcome: AttemptOutcome
    detail: str
    latency_s: float
    llm_calls: int = 0
    severity_before: int
    severity_after: int | None = None
    plan_before: Plan
    plan_after: Plan | None = Field(default=None, description="The spliced candidate (kept only if FIXED).")
    violations_after: list[str] = Field(default_factory=list)


class RepairMetrics(BaseModel):
    """The numbers the evaluation needs, for one repair run."""

    approach: str = Field(description="aegis (targeted repair) or regenerate (full-regeneration baseline)")
    methods_used: list[str] = Field(default_factory=list, description="Method of every attempt, in order.")
    attempts: int = 0
    llm_calls: int = 0
    latency_s: float = 0.0
    original_steps: int
    final_steps: int
    steps_added: int
    steps_removed: int
    steps_changed: int = Field(description="steps_added + steps_removed (edit size against the original).")
    locked_original: int = Field(description="Steps the verifier marked safe in the original plan.")
    locked_kept: int = Field(description="Of those, how many appear unchanged and in order in the final plan.")
    preservation_lcs: float = Field(
        description="LCS(original, final) / original_steps, steps equal only if type, waypoint and target "
        "match. The measure for comparing AEGIS with full regeneration (1.0 for an empty plan)."
    )
    preservation_locked: float = Field(description="locked_kept / original_steps (1.0 for an empty plan).")


class RepairOutcome(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    run_id: str
    status: RepairStatus
    message: str
    original_plan: Plan
    final_plan: Plan = Field(description="Accepted plan, or the best plan reached (for manual review).")
    original_result: VerificationResult
    final_result: VerificationResult
    attempts: list[RepairAttempt]
    metrics: RepairMetrics

    @property
    def accepted(self) -> bool:
        return self.status == RepairStatus.ACCEPTED

    def summary(self) -> dict:
        """Compact JSON-friendly record (no traces) for logs and experiment tables."""
        return {
            "run_id": self.run_id,
            "status": self.status.value,
            "message": self.message,
            "metrics": self.metrics.model_dump(mode="json"),
            "original_violations": [v.contract_name for v in self.original_result.violations],
            "final_violations": [v.contract_name for v in self.final_result.violations],
            "attempts": [
                {
                    "number": a.number,
                    "violation": a.violation_key,
                    "method": a.method,
                    "window": a.window.describe() if a.window else None,
                    "widened_by": a.widened_by,
                    "outcome": a.outcome.value,
                    "detail": a.detail,
                    "latency_s": a.latency_s,
                    "llm_calls": a.llm_calls,
                }
                for a in self.attempts
            ],
            "original_plan": self.original_plan.model_dump(mode="json"),
            "final_plan": self.final_plan.model_dump(mode="json"),
        }


def compute_metrics(
    approach: str,
    original: Plan,
    original_result: VerificationResult,
    final: Plan,
    attempts: list[RepairAttempt] | None = None,
    llm_calls: int = 0,
    latency_s: float = 0.0,
    n_attempts: int | None = None,
) -> RepairMetrics:
    attempts = attempts or []
    n = len(original.actions)
    common = lcs_length(original.actions, final.actions)
    locked = original_result.safe_steps
    kept = preserved_locked_steps(original, locked, final)
    return RepairMetrics(
        approach=approach,
        methods_used=[a.method for a in attempts],
        attempts=len(attempts) if n_attempts is None else n_attempts,
        llm_calls=llm_calls or sum(a.llm_calls for a in attempts),
        latency_s=round(latency_s, 4),
        original_steps=n,
        final_steps=len(final.actions),
        steps_added=len(final.actions) - common,
        steps_removed=n - common,
        steps_changed=(len(final.actions) - common) + (n - common),
        locked_original=len(locked),
        locked_kept=kept,
        preservation_lcs=preservation_lcs(original, final),
        preservation_locked=round(kept / n, 4) if n else 1.0,
    )


# --------------------------------------------------------------------------- the loop


class RepairLoop:
    """verify -> pick one violation -> window -> search or LLM -> splice -> verify again.

    - Fixes one violation per round, geometric ones first; re-verifies the whole plan every round.
    - A round's candidate is kept only if the targeted violation got smaller (by the verifier's own
      count); otherwise the round is a failed attempt and the previous plan is kept.
    - After `widen_after_failures` failed rounds on the same violation, the window grows by one
      step on each side per further failure.
    - Each violation gets at most `max_attempts` rounds; the run at most `max_total_attempts`.
    - ACCEPTED only when the full verifier passes. Repair itself never declares a plan safe.
    """

    def __init__(
        self,
        grid: Grid,
        contracts: Iterable[Contract],
        drone: DroneConfig | None = None,
        llm_repairer: LLMRepairer | None = None,
        config: RepairConfig | None = None,
        record_path: str | Path | None = None,
        force_method: str | None = None,
    ):
        """force_method: None = route each violation (search or LLM, router.py). "search" or "llm"
        sends EVERY violation to that method; used only by the evaluation ablations."""
        if force_method not in (None, SEARCH, LLM):
            raise ValueError(f"force_method must be None, {SEARCH!r} or {LLM!r}")
        self.force_method = force_method
        self.grid = grid
        self.contracts = list(contracts)
        self.drone = drone or DroneConfig()
        self.verifier = Verifier(grid, self.contracts, self.drone)
        self.rules = SafetyRules(grid, self.drone, self.contracts)
        self.llm_repairer = llm_repairer
        self.config = config or RepairConfig()
        self.record_path = Path(record_path) if record_path else self.config.resolved_record_path()
        self._initial: State | None = None

    @classmethod
    def for_mission(cls, mission: Mission, llm_repairer: LLMRepairer | None = None, config: RepairConfig | None = None) -> "RepairLoop":
        """Refuses if the mission's contracts are unconfirmed or changed since confirmation."""
        return cls(mission.grid, mission.require_confirmed_contracts(), mission.drone, llm_repairer, config)

    def run(self, plan: Plan, run_id: str | None = None, initial: State | None = None) -> RepairOutcome:
        """Repair `plan`. With `initial`, the plan is the REMAINING part of a mission and is checked and
        repaired from that state (runtime use): executed steps are not part of `plan`, so they can
        never be changed, and the current position is the start point of every route."""
        run_id = run_id or uuid.uuid4().hex[:12]
        cfg = self.config
        t_start = time.perf_counter()
        self._initial = initial
        original_result = self.verifier.verify(plan, initial=initial)
        current, result = plan, original_result
        attempts: list[RepairAttempt] = []
        tries: dict[str, int] = {}
        failures: dict[str, int] = {}
        feedback: dict[str, str] = {}
        message = "the plan already passes every contract"

        while not result.passed:
            if len(attempts) >= cfg.max_total_attempts:
                message = f"stopped after {len(attempts)} attempts in total (max_total_attempts)"
                break
            violation = next_violation(result)
            key = violation_key(violation)
            if tries.get(key, 0) >= cfg.max_attempts:
                message = f"'{key}' is still violated after {tries[key]} attempts: {violation.reason}"
                break
            tries[key] = tries.get(key, 0) + 1
            widen = max(0, failures.get(key, 0) - cfg.widen_after_failures + 1)
            attempt = self._attempt(len(attempts) + 1, current, result, violation, key, widen, feedback.get(key), run_id)
            attempts.append(attempt)
            if attempt.outcome == AttemptOutcome.FIXED:
                current = attempt.plan_after
                result = self.verifier.verify(current, initial=initial)  # the full verifier, every time
                failures[key] = 0
                feedback.pop(key, None)
            else:
                failures[key] = failures.get(key, 0) + 1
                feedback[key] = attempt.detail
        else:
            if attempts:
                message = f"repaired in {len(attempts)} attempt(s); the full verifier passes"

        status = RepairStatus.ACCEPTED if result.passed else RepairStatus.REJECTED
        if status == RepairStatus.REJECTED:
            message = "REJECTED for manual review: " + message
        outcome = RepairOutcome(
            run_id=run_id,
            status=status,
            message=message,
            original_plan=plan,
            final_plan=current,
            original_result=original_result,
            final_result=result,
            attempts=attempts,
            metrics=compute_metrics(
                "aegis", plan, original_result, current, attempts, latency_s=time.perf_counter() - t_start
            ),
        )
        if self.record_path is not None:
            append_jsonl(self.record_path, outcome.summary())
        return outcome

    def _attempt(self, number, plan, result, violation, key, widen, feedback, run_id) -> RepairAttempt:
        t0 = time.perf_counter()
        method = self.force_method or repair_method(violation)
        before = severity(result, key)
        common = dict(
            number=number,
            violation_key=key,
            contract_name=violation.contract_name,
            contract_type=violation.contract_type,
            violation_reason=violation.reason,
            step_index=violation.step_index,
            method=method,
            widened_by=widen,
            severity_before=before,
            plan_before=plan,
        )

        def done(outcome: AttemptOutcome, detail: str, **extra) -> RepairAttempt:
            return RepairAttempt(**common, outcome=outcome, detail=detail, latency_s=round(time.perf_counter() - t0, 4), **extra)

        try:
            window = analyze(plan, result, violation, self.grid, self.contracts, self.rules, widen=widen)
        except RepairWindowError as exc:
            return done(AttemptOutcome.NO_WINDOW, str(exc))

        llm_calls = 0
        if method == SEARCH:
            try:
                replacement = search_repair(plan, window, result.trace, self.rules).replacement
            except SearchFailed as exc:
                return done(AttemptOutcome.SEARCH_FAILED, str(exc), window=window)
        else:
            if self.llm_repairer is None:
                return done(AttemptOutcome.NO_LLM, "an LLM repair is needed but no LLM repairer is configured", window=window)
            try:
                proposal = self.llm_repairer.propose(
                    plan, window, violation, self.grid, self.contracts, self.drone, feedback=feedback, run_id=run_id
                )
                replacement, llm_calls = proposal.replacement, len(proposal.attempts)
            except LLMError as exc:
                calls = len(getattr(exc, "attempts", []) or []) or 1
                return done(AttemptOutcome.LLM_FAILED, str(exc), window=window, llm_calls=calls)

        try:
            spliced = splice(plan, window.start, window.end, replacement, window.locked)
        except SpliceRejected as exc:
            return done(
                AttemptOutcome.SPLICE_REJECTED,
                f"replacement rejected: {exc}. Locked steps must stay exactly as they are.",
                window=window,
                llm_calls=llm_calls,
            )

        candidate = spliced.plan
        check = self.verifier.verify(candidate, initial=self._initial)
        after = severity(check, key)
        names = [v.contract_name if v.issue is None else f"{v.contract_name}:{v.issue}" for v in check.violations]
        lost = [c for c in result.trace.final.inspected if c not in check.trace.final.inspected]
        if lost:  # a repair may reroute or reorder work, never silently drop it
            return done(
                AttemptOutcome.DROPPED_INSPECTION,
                f"the replacement for {window.describe()} drops the inspection of {', '.join(lost)}; "
                "every checkpoint the plan already inspected must still be inspected",
                window=window, llm_calls=llm_calls, severity_after=after, violations_after=names,
            )
        if after < before:
            detail = f"replaced {window.describe()} with {len(replacement)} step(s); '{key}' went from {before} to {after}"
            return done(AttemptOutcome.FIXED, detail, window=window, llm_calls=llm_calls,
                        severity_after=after, plan_after=candidate, violations_after=names)
        still = next((v.reason for v in check.violations if violation_key(v) == key), "")
        return done(
            AttemptOutcome.NOT_FIXED,
            f"the replacement for {window.describe()} did not reduce '{key}' ({before} -> {after}): {still}",
            window=window, llm_calls=llm_calls, severity_after=after, plan_after=candidate, violations_after=names,
        )


# --------------------------------------------------------------------------- baseline


def regenerate_full_plan(
    planner,
    instruction: str,
    grid: Grid,
    contracts: Iterable[Contract],
    original_plan: Plan,
    drone: DroneConfig | None = None,
    max_attempts: int = 3,
    run_id: str | None = None,
    record_path: str | Path | None = None,
) -> RepairOutcome:
    """Baseline (As You Wish style): on failure, ask the planner for a completely new plan, with the
    verifier's counterexamples as feedback, until it verifies or attempts run out. Not used by AEGIS;
    evaluation compares it with RepairLoop. Preservation is measured the same way as for AEGIS."""
    run_id = run_id or uuid.uuid4().hex[:12]
    contracts = list(contracts)
    drone = drone or DroneConfig()
    verifier = Verifier(grid, contracts, drone)
    t_start = time.perf_counter()
    original_result = verifier.verify(original_plan)
    current, result = original_plan, original_result
    attempts: list[RepairAttempt] = []
    llm_calls = 0
    while not result.passed and len(attempts) < max_attempts:
        t0 = time.perf_counter()
        problems = "\n".join(f"- {v.reason}" for v in result.violations)
        prompt = (
            f"{instruction}\n\nA previous plan for this mission was rejected by the safety checker:\n{problems}\n"
            "Write a completely new plan that avoids these problems."
        )
        first = result.violations[0]
        common = dict(
            number=len(attempts) + 1, violation_key="all", contract_name=first.contract_name,
            contract_type=first.contract_type, violation_reason=first.reason, step_index=first.step_index,
            method="regenerate", severity_before=len(result.violations), plan_before=current,
        )
        try:
            planned = planner.plan(prompt, grid, contracts, drone, run_id=run_id)
        except PlanGenerationError as exc:
            llm_calls += len(exc.attempts)
            attempts.append(RepairAttempt(**common, outcome=AttemptOutcome.LLM_FAILED, detail=str(exc),
                                          latency_s=round(time.perf_counter() - t0, 4), llm_calls=len(exc.attempts)))
            continue
        llm_calls += len(planned.attempts)
        candidate = planned.plan
        check = verifier.verify(candidate)
        outcome = AttemptOutcome.FIXED if check.passed else AttemptOutcome.NOT_FIXED
        attempts.append(RepairAttempt(
            **common, outcome=outcome, detail=f"new plan with {len(candidate)} steps; {len(check.violations)} violation(s)",
            latency_s=round(time.perf_counter() - t0, 4), llm_calls=len(planned.attempts),
            severity_after=len(check.violations), plan_after=candidate,
            violations_after=[v.contract_name for v in check.violations],
        ))
        current, result = candidate, check  # the baseline always keeps the newest plan

    status = RepairStatus.ACCEPTED if result.passed else RepairStatus.REJECTED
    outcome = RepairOutcome(
        run_id=run_id,
        status=status,
        message=("regenerated plan passes the verifier" if result.passed and attempts else
                 "the plan already passes every contract" if result.passed else
                 f"REJECTED: no verified plan after {len(attempts)} regeneration(s)"),
        original_plan=original_plan,
        final_plan=current,
        original_result=original_result,
        final_result=result,
        attempts=attempts,
        metrics=compute_metrics("regenerate", original_plan, original_result, current, attempts,
                                llm_calls=llm_calls, latency_s=time.perf_counter() - t_start),
    )
    if record_path is not None:
        append_jsonl(Path(record_path), outcome.summary())
    return outcome
