"""Structured LLM calls: prompt templates, JSON extraction, validate-and-retry loop, attempt records."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from string import Template
from typing import Any, Callable, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from aegis.core.errors import LLMOutputError
from aegis.llm.client import LLMProvider

T = TypeVar("T")


# --------------------------------------------------------------------------- prompts


class PromptTemplate(BaseModel):
    """A prompt file with a system part and a user part.

    File layout:  "=== SYSTEM ===" <text> "=== USER ===" <text>. Placeholders are `$name`
    (string.Template), so JSON braces in the prompt need no escaping. A literal dollar is `$$`.
    """

    model_config = ConfigDict(frozen=True)

    system: str
    user: str

    @classmethod
    def load(cls, path: str | Path) -> "PromptTemplate":
        text = Path(path).read_text(encoding="utf-8")
        match = re.search(r"^=== SYSTEM ===\s*\n(.*?)^=== USER ===\s*\n(.*)\Z", text, re.S | re.M)
        if not match:
            raise ValueError(f"{path}: expected '=== SYSTEM ===' and '=== USER ===' sections")
        return cls(system=match.group(1).strip(), user=match.group(2).strip())

    def render(self, **values: str) -> tuple[str, str]:
        """Fill the placeholders. A missing value raises KeyError (no silent blanks)."""
        return Template(self.system).substitute(values), Template(self.user).substitute(values)


# --------------------------------------------------------------------------- parsing


class OutputRejected(Exception):
    """Raised by a parse function when the LLM output cannot be used.

    kind: "json" (not parseable JSON), "schema" (wrong shape / types / values) or
    "reference" (mentions ids that do not exist on the map).
    """

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


_FENCE = re.compile(r"^\s*```(?:json)?\s*\n(.*?)\n?```\s*$", re.S | re.I)


def extract_json(text: str) -> Any:
    """Parse the JSON value in an LLM reply.

    Accepted: a bare JSON value, a ```json fenced block, or one JSON object with prose around
    it. Anything else raises OutputRejected("json", ...).
    """
    stripped = text.strip()
    if not stripped:
        raise OutputRejected("json", "the answer was empty; expected a JSON object")
    fenced = _FENCE.match(stripped)
    candidates = [fenced.group(1)] if fenced else [stripped]
    start, end = stripped.find("{"), stripped.rfind("}")
    if start != -1 and end > start:
        candidates.append(stripped[start : end + 1])
    error: json.JSONDecodeError | None = None
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except json.JSONDecodeError as exc:
            error = error or exc
    raise OutputRejected("json", f"the answer is not valid JSON ({error.msg} at line {error.lineno} column {error.colno})")


def format_validation_error(exc: ValidationError) -> str:
    """Short, LLM-readable list of what is wrong: 'actions.2.target: <message>'."""
    lines = []
    for err in exc.errors()[:10]:
        loc = ".".join(str(p) for p in err["loc"]) or "(top level)"
        msg = err["msg"].removeprefix("Value error, ")
        lines.append(f"- {loc}: {msg}")
    if len(exc.errors()) > 10:
        lines.append(f"- ... and {len(exc.errors()) - 10} more problems")
    return "\n".join(lines)


# --------------------------------------------------------------------------- attempts


class LLMAttempt(BaseModel):
    """One LLM call and what became of its output. Saved verbatim for the motivation experiment."""

    attempt: int = Field(description="1 for the first call, 2+ for retries.")
    timestamp: str
    provider: str
    model: str
    latency_s: float
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    user_prompt: str
    raw_text: str
    ok: bool
    error_kind: str | None = Field(default=None, description="json | schema | reference, when not ok.")
    error: str | None = None


@dataclass(frozen=True)
class StructuredResult(Generic[T]):
    value: T
    attempts: list[LLMAttempt]


RETRY_SUFFIX = """

---
Your previous answer could not be used. Problems found:
$error

Your previous answer was:
$previous

Reply again with ONLY the corrected JSON object. No explanations, no markdown."""


def call_with_retries(
    provider: LLMProvider,
    system: str,
    user: str,
    parse: Callable[[str], T],
    *,
    max_retries: int = 2,
    json_schema: dict[str, Any] | None = None,
    temperature: float = 0.0,
    on_attempt: Callable[[LLMAttempt], None] | None = None,
    error_cls: type[LLMOutputError] = LLMOutputError,
    what: str = "output",
) -> StructuredResult[T]:
    """Ask, parse, and on OutputRejected re-ask with the error appended (at most `max_retries` times).

    Provider failures (LLMError: server down, model missing) are not retried and propagate as is.
    After the last rejected attempt, raises `error_cls` carrying every attempt.
    """
    attempts: list[LLMAttempt] = []
    prompt = user
    for n in range(1, max_retries + 2):
        response = provider.generate(system, prompt, json_schema=json_schema, temperature=temperature)
        base = dict(
            attempt=n,
            timestamp=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            provider=response.provider,
            model=response.model,
            latency_s=round(response.latency_s, 4),
            prompt_tokens=response.prompt_tokens,
            completion_tokens=response.completion_tokens,
            user_prompt=prompt,
            raw_text=response.text,
        )
        try:
            value = parse(response.text)
        except OutputRejected as rejected:
            attempt = LLMAttempt(**base, ok=False, error_kind=rejected.kind, error=rejected.message)
            attempts.append(attempt)
            if on_attempt:
                on_attempt(attempt)
            previous = response.text if len(response.text) <= 4000 else response.text[:4000] + "\n[...truncated]"
            prompt = user + Template(RETRY_SUFFIX).substitute(error=rejected.message, previous=previous)
            continue
        attempt = LLMAttempt(**base, ok=True)
        attempts.append(attempt)
        if on_attempt:
            on_attempt(attempt)
        return StructuredResult(value=value, attempts=attempts)

    last = attempts[-1]
    raise error_cls(
        f"no valid {what} after {len(attempts)} attempts; last problem ({last.error_kind}): {last.error}",
        attempts=attempts,
    )
