"""Natural language -> structured plan with waypoints."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Iterable

from pydantic import BaseModel, ConfigDict

from aegis.contracts.schema import Contract, ContractProposal
from aegis.core.errors import PlanGenerationError, UnconfirmedContractsError
from aegis.core.grid import Grid, Region
from aegis.core.mission import Mission
from aegis.core.plan import Plan
from aegis.core.state import DroneConfig
from aegis.llm.client import LLMConfig, LLMProvider, create_provider, load_llm_config
from aegis.llm.structured import LLMAttempt, PromptTemplate, call_with_retries
from aegis.planner.plan_schema import parse_plan_output, plan_output_json_schema
from aegis.utils.serialization import append_jsonl

PROMPT_PATH = Path(__file__).parent / "prompts" / "plan_generation.txt"
LOG_FILENAME = "planner.jsonl"


class PlanningResult(BaseModel):
    """A well-formed plan plus every LLM attempt it took. The plan is NOT verified for safety."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    plan: Plan
    attempts: list[LLMAttempt]

    @property
    def first_try_valid(self) -> bool:
        return self.attempts[0].ok


class LLMPlanner:
    """Asks an LLM for a plan and checks only that the answer is a well-formed plan.

    Safety (zones, obstacles, battery, coverage, order, return) is deliberately NOT checked here:
    "the LLM proposes, deterministic code decides" -- the verifier does that.

    Every raw response and its parse outcome is returned in PlanningResult.attempts (or
    PlanGenerationError.attempts) and, if `record_path` is set, appended there as JSON lines.
    """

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
    def from_config(cls, config: LLMConfig | None = None, provider: LLMProvider | None = None) -> "LLMPlanner":
        config = config or load_llm_config()
        return cls(
            provider or create_provider(config),
            max_retries=config.max_retries,
            temperature=config.temperature,
            use_json_schema=config.use_json_schema,
            record_path=config.log_path(LOG_FILENAME),
        )

    # ------------------------------------------------------------------ prompt

    def build_prompt(
        self, instruction: str, grid: Grid, contracts: Iterable[Contract], drone: DroneConfig | None = None
    ) -> tuple[str, str]:
        drone = drone or DroneConfig()
        return self.template.render(
            map_description=describe_map(grid, drone),
            instruction=instruction.strip(),
            contracts=describe_contracts(contracts),
            start=_xy(grid.start_position),
            base=_xy(grid.base),
        )

    # ------------------------------------------------------------------ planning

    def plan(
        self,
        instruction: str,
        grid: Grid,
        contracts: Iterable[Contract],
        drone: DroneConfig | None = None,
        run_id: str | None = None,
    ) -> PlanningResult:
        """Return a well-formed plan, retrying up to `max_retries` times on bad output.

        Raises PlanGenerationError (with .attempts) if every attempt is malformed, and lets
        LLMError through if the provider itself fails.
        """
        if isinstance(contracts, ContractProposal):
            raise UnconfirmedContractsError("contracts must be confirmed before planning: call confirm_contracts()")
        contracts = list(contracts)
        run_id = run_id or uuid.uuid4().hex[:12]
        system, user = self.build_prompt(instruction, grid, contracts, drone)

        def record(attempt: LLMAttempt) -> None:
            if self.record_path is None:
                return
            entry = {"kind": "plan", "run_id": run_id, "map": grid.name, "instruction": instruction}
            entry.update(attempt.model_dump(mode="json"))
            if attempt.ok:
                entry["plan"] = parse_plan_output(attempt.raw_text).model_dump(mode="json")
            append_jsonl(self.record_path, entry)

        result = call_with_retries(
            self.provider,
            system,
            user,
            parse_plan_output,
            max_retries=self.max_retries,
            json_schema=plan_output_json_schema() if self.use_json_schema else None,
            temperature=self.temperature,
            on_attempt=record,
            error_cls=PlanGenerationError,
            what="plan",
        )
        return PlanningResult(run_id=run_id, plan=result.value, attempts=result.attempts)

    def plan_for_mission(self, mission: Mission, run_id: str | None = None) -> PlanningResult:
        """Plan for a mission whose contracts the operator has confirmed; stores the new plan version."""
        if not mission.contracts_confirmed:
            raise UnconfirmedContractsError(
                f"mission {mission.id}: contracts are not confirmed yet; call mission.confirm_contracts() first"
            )
        result = self.plan(mission.instruction, mission.grid, mission.contracts, mission.drone, run_id=run_id)
        stored = mission.add_plan(result.plan)
        return result.model_copy(update={"plan": stored})


# --------------------------------------------------------------------------- prompt pieces


def _xy(p: tuple[int, int]) -> str:
    return f"[{p[0]}, {p[1]}]"


def _region_text(r: Region) -> str:
    if r.rect is not None:
        x0, y0, x1, y1 = r.rect
        return f"{r.id}: every cell with {x0} <= x <= {x1} and {y0} <= y <= {y1}"
    return f"{r.id}: cells " + ", ".join(_xy(c) for c in r.cells or [])


def describe_map(grid: Grid, drone: DroneConfig) -> str:
    """Plain-text map description for prompts (also used by the contract extractor)."""
    lines = [
        f"Grid: {grid.width} columns (x = 0..{grid.width - 1}) by {grid.height} rows (y = 0..{grid.height - 1}).",
        "Coordinates are [x, y]; x grows to the right, y grows downwards; [0, 0] is the top-left cell.",
        f"Base (take-off and landing): {_xy(grid.base)}",
    ]
    if grid.start is not None and grid.start != grid.base:
        lines.append(f"Start position: {_xy(grid.start)}")
    lines.append("Obstacles (the drone must never enter these cells):")
    lines += [f"- {_region_text(r)}" for r in grid.obstacles] or ["- none"]
    lines.append("Restricted zones (no-fly zones):")
    lines += [f"- {_region_text(r)}" for r in grid.restricted_zones] or ["- none"]
    lines.append("Checkpoints:")
    lines += [f"- {c.id} at {_xy(c.pos)}" for c in grid.checkpoints] or ["- none"]
    lines.append(
        f"Battery: capacity {drone.battery_capacity:g}, starts at {drone.start_battery:g}; "
        f"each cell moved costs {drone.move_cost:g}, each inspection costs {drone.inspect_cost:g}."
    )
    picture = grid.render().splitlines()
    lines.append("Map picture (B base, # obstacle, R restricted, C checkpoint, . free; top row is y = 0):")
    lines.append("x =".rjust(7) + " " + "".join(str(x % 10) for x in range(grid.width)))
    lines += [f"y = {y:>2}  {row}" for y, row in enumerate(picture)]
    return "\n".join(lines)


def describe_contracts(contracts: Iterable[Contract]) -> str:
    items = [f"- {c.name}: {c.summary()}" for c in contracts]
    return "\n".join(items) if items else "- (no additional rules)"
