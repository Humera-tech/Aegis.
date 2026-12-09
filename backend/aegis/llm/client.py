"""Provider-independent LLM client."""

from __future__ import annotations

import importlib
import os
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Mapping

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from aegis.core.errors import ConfigError

BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = BACKEND_DIR / "configs" / "llm.yaml"


# --------------------------------------------------------------------------- interface


class LLMResponse(BaseModel):
    """One completion. Token counts are None when the provider does not report them."""

    model_config = ConfigDict(frozen=True)

    text: str
    model: str
    provider: str
    latency_s: float
    prompt_tokens: int | None = None
    completion_tokens: int | None = None

    @property
    def total_tokens(self) -> int | None:
        if self.prompt_tokens is None or self.completion_tokens is None:
            return None
        return self.prompt_tokens + self.completion_tokens


class LLMProvider(ABC):
    """The only way AEGIS talks to a language model.

    To add a provider (e.g. a hosted API), implement this class in one file under
    aegis/llm/providers/ with a `from_settings(settings: dict)` classmethod. The registry below
    already points "anthropic" and "openai" at the expected class names.
    """

    name: str = "abstract"
    model: str = ""

    @abstractmethod
    def generate(
        self,
        system: str,
        user: str,
        json_schema: dict[str, Any] | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        """Return the model's reply to one system + user prompt.

        `json_schema`, when given, asks the provider to constrain the output to that JSON schema
        (if it supports structured output). Callers must still validate the text themselves.
        Raises aegis.core.errors.LLMError (or a subclass) when the provider fails.
        """

    def is_available(self) -> bool:
        """Cheap check that the provider can be used right now (server up, model present)."""
        return True

    @classmethod
    def from_settings(cls, settings: Mapping[str, Any]) -> "LLMProvider":
        raise NotImplementedError(f"{cls.__name__} cannot be built from configuration")


# --------------------------------------------------------------------------- configuration


class LLMConfig(BaseModel):
    """Contents of configs/llm.yaml, after environment overrides.

    Each provider reads its own section (e.g. `ollama:`); the section is passed as a plain dict
    to that provider's `from_settings`, so a new provider needs no change here.
    """

    model_config = ConfigDict(extra="allow")

    provider: str = "ollama"
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    max_retries: int = Field(default=2, ge=0, le=10)
    use_json_schema: bool = True
    log_dir: str | None = "data/llm_logs"

    def section(self, name: str) -> dict[str, Any]:
        value = (self.model_extra or {}).get(name) or {}
        if not isinstance(value, dict):
            raise ConfigError(f"configs/llm.yaml: section {name!r} must be a mapping")
        return dict(value)

    def log_path(self, filename: str) -> Path | None:
        """Where to append raw LLM responses (JSON lines), or None if logging is off."""
        if not self.log_dir:
            return None
        d = Path(self.log_dir)
        return (d if d.is_absolute() else BACKEND_DIR / d) / filename


# Environment variable -> (section or None for top level, key). Env wins over the YAML file.
ENV_OVERRIDES: dict[str, tuple[str | None, str]] = {
    "LLM_PROVIDER": (None, "provider"),
    "LLM_TEMPERATURE": (None, "temperature"),
    "LLM_MAX_RETRIES": (None, "max_retries"),
    "OLLAMA_HOST": ("ollama", "host"),
    "OLLAMA_MODEL": ("ollama", "model"),
}


def load_llm_config(
    path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    use_dotenv: bool = True,
) -> LLMConfig:
    """Load configs/llm.yaml, then apply overrides from the environment (and backend/.env).

    Precedence: environment variable > .env file > YAML file > built-in defaults.
    """
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    data: dict[str, Any] = {}
    if path.exists():
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            raise ConfigError(f"{path} is not valid YAML: {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError(f"{path} must contain a mapping at the top level")

    if env is None:
        if use_dotenv:
            from dotenv import load_dotenv

            load_dotenv(BACKEND_DIR / ".env", override=False)
        env = os.environ
    for var, (section, key) in ENV_OVERRIDES.items():
        value = env.get(var)
        if value in (None, ""):
            continue
        if section is None:
            data[key] = value
        else:
            data.setdefault(section, {})
            data[section][key] = value
    try:
        return LLMConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"invalid LLM configuration: {exc}") from exc


# --------------------------------------------------------------------------- provider registry

# name -> "module:Class". Classes are imported only when selected, so a placeholder provider file
# does not break anything until someone asks for it.
PROVIDERS: dict[str, str] = {
    "ollama": "aegis.llm.providers.ollama:OllamaProvider",
    "fake": "aegis.llm.providers.fake:FakeLLM",
    "anthropic": "aegis.llm.providers.anthropic:AnthropicProvider",
    "openai": "aegis.llm.providers.openai:OpenAIProvider",
}


def provider_class(name: str) -> type[LLMProvider]:
    if name not in PROVIDERS:
        raise ConfigError(f"unknown LLM provider {name!r}; choose one of {sorted(PROVIDERS)}")
    module_name, class_name = PROVIDERS[name].split(":")
    module = importlib.import_module(module_name)
    cls = getattr(module, class_name, None)
    if cls is None:
        raise ConfigError(
            f"LLM provider {name!r} is not implemented yet: add class {class_name} to "
            f"{module_name.replace('.', '/')}.py (see aegis/llm/providers/ollama.py for the pattern)"
        )
    return cls


def create_provider(config: LLMConfig | None = None, name: str | None = None) -> LLMProvider:
    """Build the provider named in the config (or `name`), using its config section."""
    config = config or load_llm_config()
    name = name or config.provider
    return provider_class(name).from_settings(config.section(name))
