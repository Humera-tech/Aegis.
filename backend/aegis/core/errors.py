"""Custom exceptions."""

from __future__ import annotations


class AegisError(Exception):
    """Base class for every error raised by AEGIS code."""


class MapFormatError(AegisError):
    """A map JSON file is missing, malformed, or describes an impossible world."""


class PlanValidationError(AegisError):
    """A plan does not match the plan schema (e.g. bad LLM JSON output)."""


class ContractError(AegisError):
    """A contract is malformed or refers to something that does not exist on the map."""


class ContractCompileError(ContractError):
    """A contract could not be compiled to an LTLf formula."""


class FormulaError(AegisError):
    """An LTLf formula is malformed or cannot be evaluated on the given trace."""


class VerificationError(AegisError):
    """The verifier could not run (this is NOT a failed check: failed checks are results)."""


class ConfigError(AegisError):
    """A configuration file or environment variable is missing or invalid."""


class LLMError(AegisError):
    """An LLM provider failed (not reachable, model missing, request rejected...)."""


class LLMUnavailableError(LLMError):
    """The provider cannot be reached or the requested model is not available."""


class LLMOutputError(LLMError):
    """The LLM kept answering with output that does not parse/validate, even after retries.

    `attempts` holds every raw response and why it was rejected (aegis.llm.structured.LLMAttempt).
    """

    def __init__(self, message: str, attempts: list | None = None):
        super().__init__(message)
        self.attempts = attempts or []


class PlanGenerationError(LLMOutputError):
    """The planner could not get a well-formed plan out of the LLM."""


class ContractExtractionError(LLMOutputError):
    """The extractor could not get well-formed contracts out of the LLM."""


class UnconfirmedContractsError(ContractError):
    """Contracts proposed by the LLM were used before an operator confirmed them."""


class RepairGenerationError(LLMOutputError):
    """The LLM repairer could not produce well-formed replacement steps."""


class RepairError(AegisError):
    """One repair attempt could not be carried out (it counts as a failed attempt)."""


class RepairWindowError(RepairError):
    """Dependency analysis found no window that could fix the violation."""


class SearchFailed(RepairError):
    """A* found no route that respects the contracts. Nothing partial is returned."""


class SpliceRejected(RepairError):
    """A replacement would change, remove or reorder a locked step."""


class ScenarioError(AegisError):
    """A runtime scenario file (missions/runtime_events) is malformed or does not fit its map."""


class PlanNotReadyError(AegisError):
    """A mission has no plan yet, or its current plan does not pass verification, so it cannot fly."""
