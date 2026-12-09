"""LLM extraction of contracts from natural language (operator confirms)."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from aegis.contracts.compiler import check_references
from aegis.contracts.schema import ContractProposal, ContractSet, parse_contracts
from aegis.core.errors import ContractError, ContractExtractionError
from aegis.core.grid import Grid
from aegis.core.state import DroneConfig
from aegis.llm.client import LLMConfig, LLMProvider, create_provider, load_llm_config
from aegis.llm.structured import LLMAttempt, OutputRejected, PromptTemplate, call_with_retries, extract_json
from aegis.utils.serialization import append_jsonl

PROMPT_PATH = Path(__file__).parent / "prompts" / "contract_extraction.txt"
LOG_FILENAME = "extractor.jsonl"


class ExtractionResult(BaseModel):
    """An UNCONFIRMED proposal plus the LLM attempts behind it."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    proposal: ContractProposal
    attempts: list[LLMAttempt]


def parse_contract_output(text: str, grid: Grid) -> ContractSet:
    """LLM reply -> ContractSet, checked against the DSL schema and the map's ids.

    Raises OutputRejected: "json" (unparseable), "schema" (unknown type, bad parameter,
    duplicate names...) or "reference" (zone/checkpoint id not on the map).
    """
    data: Any = extract_json(text)
    if isinstance(data, dict) and set(data) - {"contracts"}:
        extra = sorted(set(data) - {"contracts"})
        raise OutputRejected("schema", f'expected {{"contracts": [...]}} only; unexpected keys {extra}')
    if isinstance(data, dict):
        data = data.get("contracts")
        if data is None:
            raise OutputRejected("schema", 'missing the "contracts" list')
    if not isinstance(data, list):
        raise OutputRejected("schema", 'expected {"contracts": [ ... ]}')
    try:
        contracts = parse_contracts(data)
    except ContractError as exc:
        raise OutputRejected("schema", _short(str(exc)))
    problems = []
    for c in contracts:
        try:
            check_references(c, grid)
        except ContractError as exc:
            problems.append(str(exc))
    if problems:
        raise OutputRejected("reference", "\n".join(problems))
    return contracts


def _short(message: str, limit: int = 1500) -> str:
    return message if len(message) <= limit else message[:limit] + " [...]"


class ContractExtractor:
    """Natural-language instruction -> proposed contracts. Never confirms them.

    The result goes to an operator, who calls `proposal.confirm_contracts()` (or
    `mission.confirm_contracts()`), possibly after editing. Until then, the compiler, verifier
    and planner refuse to use the proposal.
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
    def from_config(cls, config: LLMConfig | None = None, provider: LLMProvider | None = None) -> "ContractExtractor":
        config = config or load_llm_config()
        return cls(
            provider or create_provider(config),
            max_retries=config.max_retries,
            temperature=config.temperature,
            use_json_schema=config.use_json_schema,
            record_path=config.log_path(LOG_FILENAME),
        )

    def build_prompt(self, instruction: str, grid: Grid, drone: DroneConfig | None = None) -> tuple[str, str]:
        from aegis.planner.llm_planner import describe_map  # shared map description

        return self.template.render(
            map_description=describe_map(grid, drone or DroneConfig()), instruction=instruction.strip()
        )

    def extract(
        self, instruction: str, grid: Grid, drone: DroneConfig | None = None, run_id: str | None = None
    ) -> ExtractionResult:
        """Raises ContractExtractionError (with .attempts) if every attempt is unusable."""
        run_id = run_id or uuid.uuid4().hex[:12]
        system, user = self.build_prompt(instruction, grid, drone)

        def record(attempt: LLMAttempt) -> None:
            if self.record_path is None:
                return
            entry = {"kind": "contracts", "run_id": run_id, "map": grid.name, "instruction": instruction}
            entry.update(attempt.model_dump(mode="json"))
            append_jsonl(self.record_path, entry)

        result = call_with_retries(
            self.provider,
            system,
            user,
            lambda text: parse_contract_output(text, grid),
            max_retries=self.max_retries,
            json_schema=ContractSet.model_json_schema() if self.use_json_schema else None,
            temperature=self.temperature,
            on_attempt=record,
            error_cls=ContractExtractionError,
            what="contracts",
        )
        proposal = ContractProposal(instruction=instruction, proposed=list(result.value.contracts))
        return ExtractionResult(run_id=run_id, proposal=proposal, attempts=result.attempts)
