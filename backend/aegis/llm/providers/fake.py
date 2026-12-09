"""Scripted fake LLM for tests: returns pre-written responses in order, never touches the network."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Union

from aegis.core.errors import LLMError
from aegis.llm.client import LLMProvider, LLMResponse

# A scripted item is the reply text, an exception to raise, or a function (system, user) -> text.
Scripted = Union[str, BaseException, Callable[[str, str], str]]


@dataclass(frozen=True)
class FakeCall:
    system: str
    user: str
    json_schema: dict[str, Any] | None
    temperature: float


class FakeLLM(LLMProvider):
    """Replies with `responses[0]`, then `responses[1]`, ... Every call is recorded in `calls`.

    When the script is empty: with `fallback` set, the fallback answers (fake mode uses the
    built-in canned replies, aegis/llm/providers/canned.py); without it, the call fails. Tests
    build FakeLLM with an explicit script and no fallback, so a missing reply is always caught.
    """

    name = "fake"

    def __init__(
        self,
        responses: Iterable[Scripted] = (),
        model: str = "fake-model",
        latency_s: float = 0.0,
        fallback: Callable[[str, str], str] | None = None,
    ):
        self.model = model
        self.latency_s = latency_s
        self._script: list[Scripted] = list(responses)
        self.fallback = fallback
        self.calls: list[FakeCall] = []

    @classmethod
    def from_settings(cls, settings: Mapping[str, Any]) -> "FakeLLM":
        """Fake mode (LLM_PROVIDER=fake): scripted `responses` if the config gives any, then the
        built-in canned replies (unless `canned: false`)."""
        from aegis.llm.providers.canned import canned_reply

        canned = settings.get("canned", True)
        return cls(
            responses=settings.get("responses", []),
            model=settings.get("model", "fake-canned" if canned else "fake-model"),
            fallback=canned_reply if canned else None,
        )


    def push(self, *responses: Scripted) -> None:
        self._script.extend(responses)

    @property
    def remaining(self) -> int:
        return len(self._script)

    def generate(
        self,
        system: str,
        user: str,
        json_schema: dict[str, Any] | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        self.calls.append(FakeCall(system, user, json_schema, temperature))
        if not self._script and self.fallback is not None:
            self._script.append(self.fallback)
        if not self._script:
            raise LLMError(f"FakeLLM: no scripted response left for call #{len(self.calls)}")
        item = self._script.pop(0)
        if isinstance(item, BaseException):
            raise item
        text = item(system, user) if callable(item) else item
        return LLMResponse(
            text=text,
            model=self.model,
            provider=self.name,
            latency_s=self.latency_s,
            prompt_tokens=(len(system) + len(user)) // 4,  # rough stand-in so metrics code has numbers
            completion_tokens=len(text) // 4,
        )
