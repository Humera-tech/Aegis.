"""Local models via Ollama."""

from __future__ import annotations

import socket
import time
from urllib.parse import urlparse
from typing import Any, Mapping

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from aegis.core.errors import ConfigError, LLMError, LLMUnavailableError
from aegis.llm.client import LLMProvider, LLMResponse

DEFAULT_HOST = "http://localhost:11434"
DEFAULT_MODEL = "llama3.1:8b"


class OllamaSettings(BaseModel):
    """The `ollama:` section of configs/llm.yaml."""

    model_config = ConfigDict(extra="forbid")

    host: str = DEFAULT_HOST
    model: str = DEFAULT_MODEL
    timeout_s: float = Field(default=120.0, gt=0)
    num_ctx: int | None = Field(default=None, description="Context window; None = model default.")


class OllamaProvider(LLMProvider):
    """Chat completions from a local Ollama server (`ollama serve`)."""

    name = "ollama"

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        host: str = DEFAULT_HOST,
        timeout_s: float = 120.0,
        num_ctx: int | None = None,
        client: Any | None = None,
    ):
        self.model = model
        self.host = host
        self.num_ctx = num_ctx
        if client is None:
            import ollama

            client = ollama.Client(host=host, timeout=timeout_s)
        self._probe_server = client is None  # injected (stub) clients skip the TCP probe
        self._client = client  # injectable so tests can run without a server

    @classmethod
    def from_settings(cls, settings: Mapping[str, Any]) -> "OllamaProvider":
        try:
            s = OllamaSettings.model_validate(dict(settings))
        except ValidationError as exc:
            raise ConfigError(f"invalid 'ollama' settings in configs/llm.yaml: {exc}") from exc
        return cls(model=s.model, host=s.host, timeout_s=s.timeout_s, num_ctx=s.num_ctx)

    def generate(
        self,
        system: str,
        user: str,
        json_schema: dict[str, Any] | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        options: dict[str, Any] = {"temperature": temperature}
        if self.num_ctx:
            options["num_ctx"] = self.num_ctx
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        start = time.perf_counter()
        try:
            resp = self._client.chat(model=self.model, messages=messages, format=json_schema, options=options)
        except Exception as exc:  # the ollama package raises several unrelated types
            raise self._translate(exc) from exc
        latency = time.perf_counter() - start

        message = _get(resp, "message")
        text = _get(message, "content") or ""
        return LLMResponse(
            text=text,
            model=_get(resp, "model") or self.model,
            provider=self.name,
            latency_s=latency,
            prompt_tokens=_get(resp, "prompt_eval_count"),
            completion_tokens=_get(resp, "eval_count"),
        )

    def is_available(self) -> bool:
        """True if the server answers and the configured model has been pulled."""
        if self._probe_server and not _port_open(self.host):
            return False  # fail fast instead of waiting for HTTP connection retries
        try:
            listing = self._client.list()
        except Exception:
            return False
        names = {_get(m, "model") or _get(m, "name") for m in (_get(listing, "models") or [])}
        wanted = self.model if ":" in self.model else f"{self.model}:latest"
        return wanted in names or self.model in names

    def _translate(self, exc: Exception) -> LLMError:
        status = getattr(exc, "status_code", None)
        if status == 404:
            return LLMUnavailableError(
                f"Ollama model {self.model!r} is not available on {self.host}: run `ollama pull {self.model}`"
            )
        if isinstance(exc, (ConnectionError, OSError)) or type(exc).__name__ in {"ConnectError", "ConnectTimeout"}:
            return LLMUnavailableError(f"cannot reach Ollama at {self.host}; is `ollama serve` running? ({exc})")
        return LLMError(f"Ollama request failed: {type(exc).__name__}: {exc}")


def _port_open(host_url: str, timeout_s: float = 0.5) -> bool:
    """Quick TCP check that something listens at the Ollama host URL."""
    url = urlparse(host_url if "://" in host_url else f"http://{host_url}")
    port = url.port or (443 if url.scheme == "https" else 11434)
    try:
        with socket.create_connection((url.hostname or "localhost", port), timeout=timeout_s):
            return True
    except OSError:
        return False


def _get(obj: Any, key: str) -> Any:
    """Read a field from an ollama response object or a plain dict."""
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        return obj.get(key)
    return getattr(obj, key, None)
