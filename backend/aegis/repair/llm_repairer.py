"""LLM repair of semantic violations, given only the repair region and the counterexample."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from aegis.contracts.schema import Contract
from aegis.core.errors import RepairGenerationError
from aegis.core.grid import Grid
from aegis.core.plan import Action, Plan
from aegis.core.state import DroneConfig
from aegis.llm.client import LLMConfig, LLMProvider, create_provider, load_llm_config
from aegis.llm.structured import (
    LLMAttempt,
    OutputRejected,
    PromptTemplate,
    call_with_retries,
    extract_json,
    format_validation_error,
)
from aegis.planner.llm_planner import describe_contracts, describe_map
from aegis.repair.dependency import RepairWindow
from aegis.utils.serialization import append_jsonl
from aegis.verifier.counterexample import Counterexample

PROMPT_PATH = Path(__file__).parent / "prompts" / "repair.txt"
LOG_FILENAME = "repairer.jsonl"


class ReplacementOutput(BaseModel):
    """The JSON the repair LLM must return: only the steps that replace the window."""

    model_config = ConfigDict(extra="forbid")

    actions: list[Action]
    notes: str | None = Field(default=None, description="Optional; ignored.")


def replacement_json_schema() -> dict[str, Any]:
    return ReplacementOutput.model_json_schema()


def parse_replacement(text: str, insertion: bool) -> list[Action]:
    data = extract_json(text)
    if isinstance(data, list):
        raise OutputRejected("schema", 'expected a JSON object {"actions": [...]}, got a bare list')
    try:
        out = ReplacementOutput.model_validate(data)
    except ValidationError as exc:
        raise OutputRejected("schema", "the JSON does not match the format:\n" + format_validation_error(exc))
    if insertion and not out.actions:
        raise OutputRejected("schema", "steps must be inserted here, but 'actions' is empty")
    return list(out.actions)


@dataclass
class LLMRepair:
    replacement: list[Action]
    attempts: list[LLMAttempt]


class LLMRepairer:
    """Asks the LLM for replacement steps for one window. Format is checked here (with retries);
    locks are enforced by splice; safety is decided only by the verifier."""

    def __init__(
        self,
        provider: LLMProvider,
        *,
        max_retries: int = 2,
        temperature: float = 0.0,
        use_json_schema: bool = True,
        record_path: str | Path | None = None,
        prompt_path: str | Path = PROMPT_PATH,
    ):
        self.provider = provider
        self.max_retries = max_retries
        self.temperature = temperature
        self.use_json_schema = use_json_schema
        self.record_path = Path(record_path) if record_path else None
        self.template = PromptTemplate.load(prompt_path)

    @classmethod
    def from_config(cls, config: LLMConfig | None = None, provider: LLMProvider | None = None) -> "LLMRepairer":
        config = config or load_llm_config()
        return cls(
            provider or create_provider(config),
            max_retries=config.max_retries,
            temperature=config.temperature,
            use_json_schema=config.use_json_schema,
            record_path=config.log_path(LOG_FILENAME),
        )

    def build_prompt(
        self,
        plan: Plan,
        window: RepairWindow,
        violation: Counterexample,
        grid: Grid,
        contracts: Iterable[Contract],
        drone: DroneConfig,
        feedback: str | None = None,
    ) -> tuple[str, str]:
        return self.template.render(
            map_description=describe_map(grid, drone),
            contracts=describe_contracts(contracts),
            plan_listing=plan_listing(plan, window),
            problem=f"{violation.reason}.\n\nWhy this part of the plan: {window.reason}",
            task=task_text(plan, window),
            locked_inside=locked_inside_text(plan, window),
            feedback=(
                f"\n# Your previous repair was rejected\n\n{feedback}\nFix exactly this problem this time.\n"
                if feedback
                else ""
            ),
        )

    def propose(
        self,
        plan: Plan,
        window: RepairWindow,
        violation: Counterexample,
        grid: Grid,
        contracts: Iterable[Contract],
        drone: DroneConfig,
        feedback: str | None = None,
        run_id: str | None = None,
    ) -> LLMRepair:
        """Replacement steps for the window. Raises RepairGenerationError (with .attempts) after retries."""
        system, user = self.build_prompt(plan, window, violation, grid, contracts, drone, feedback)

        def record(attempt: LLMAttempt) -> None:
            if self.record_path is not None:
                entry = {"kind": "repair", "run_id": run_id, "map": grid.name, "window": window.describe()}
                entry.update(attempt.model_dump(mode="json"))
                append_jsonl(self.record_path, entry)

        result = call_with_retries(
            self.provider,
            system,
            user,
            lambda text: parse_replacement(text, window.is_insertion),
            max_retries=self.max_retries,
            json_schema=replacement_json_schema() if self.use_json_schema else None,
            temperature=self.temperature,
            on_attempt=record,
            error_cls=RepairGenerationError,
            what="replacement steps",
        )
        return LLMRepair(replacement=result.value, attempts=result.attempts)


# --------------------------------------------------------------------------- prompt pieces


def plan_listing(plan: Plan, window: RepairWindow) -> str:
    lines = []
    for i, a in enumerate(plan.actions):
        if window.is_insertion and i == window.start:
            lines.append("          >>> INSERT NEW STEPS HERE <<<")
        if i in window.unlocked:
            tag = "REPLACE"
        elif window.start <= i < window.end:
            tag = "LOCKED, inside window"
        else:
            tag = "LOCKED"
        lines.append(f"step {i:>2}  [{tag}]  {a.describe()}")
    if window.is_insertion and window.start == len(plan.actions):
        lines.append("          >>> INSERT NEW STEPS HERE <<<")
    return "\n".join(lines) if lines else "(the plan is empty)\n          >>> INSERT NEW STEPS HERE <<<"


def task_text(plan: Plan, window: RepairWindow) -> str:
    p = window.from_position
    start = f"The drone begins your first step at ({p[0]},{p[1]}) with battery {window.from_battery:g}."
    if window.is_insertion:
        what = "Write the new steps to insert at the marked place."
    else:
        what = f"Write the steps that replace {window.describe()} (the steps marked REPLACE)."
    if window.continues_with is not None:
        nxt = plan.actions[window.continues_with]
        after = f"After your steps, the plan continues with step {window.continues_with} ({nxt.describe()}), unchanged."
    else:
        after = "Your steps end the plan."
    goals = ""
    if window.required:
        goals = "\nThe replacement must still achieve, in a valid order: " + "; ".join(a.describe() for a in window.required) + "."
    return f"{what}\n{start}\n{after}{goals}"


def locked_inside_text(plan: Plan, window: RepairWindow) -> str:
    inside = [i for i in range(window.start, window.end) if i not in window.unlocked]
    if not inside:
        return ""
    items = "\n".join(f"- step {i}: {plan.actions[i].describe()}" for i in inside)
    return (
        "These steps are inside the window but LOCKED. Your replacement must contain each of them exactly "
        f"as written, in this same relative order:\n{items}\n"
    )
