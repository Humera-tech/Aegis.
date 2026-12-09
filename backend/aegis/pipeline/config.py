"""Loads configuration from configs/ and .env.

    configs/llm.yaml        -> Settings.llm        (LLM_PROVIDER, LLM_TEMPERATURE, LLM_MAX_RETRIES, OLLAMA_HOST, OLLAMA_MODEL)
    configs/verifier.yaml   -> Settings.repair
    configs/simulator.yaml  -> Settings.simulator  (SIM_SEED, SIM_TICK_DELAY_MS)
    environment / .env      -> Settings.api        (DATABASE_URL, FRONTEND_ORIGIN)

Precedence: environment variable > backend/.env > YAML file > built-in defaults.
LLM_PROVIDER=fake turns on fake mode: the built-in canned replies, no Ollama, no API key.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from aegis.core.errors import ConfigError
from aegis.llm.client import BACKEND_DIR, LLMConfig, load_llm_config
from aegis.repair.loop import RepairConfig, load_repair_config

CONFIG_DIR = BACKEND_DIR / "configs"
DEFAULT_DATABASE_URL = "sqlite:///data/aegis.db"
DEFAULT_ORIGIN = "http://localhost:5173"


class SimulatorSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_seed: int = 0
    default_tick_delay_ms: int = Field(default=200, ge=0)
    max_tick_delay_ms: int = Field(default=5000, ge=0)
    battery_noise: float = Field(default=0.0, ge=0.0, lt=1.0)


class ApiSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    database_url: str = DEFAULT_DATABASE_URL
    cors_origins: list[str] = Field(default_factory=lambda: [DEFAULT_ORIGIN])


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    llm: LLMConfig = Field(default_factory=LLMConfig)
    repair: RepairConfig = Field(default_factory=RepairConfig)
    simulator: SimulatorSettings = Field(default_factory=SimulatorSettings)
    api: ApiSettings = Field(default_factory=ApiSettings)

    @property
    def fake_mode(self) -> bool:
        return self.llm.provider == "fake"


def resolve_database_url(url: str) -> str:
    """Make a relative SQLite path relative to backend/ (not the shell's current folder) and make
    sure its folder exists. Other database URLs are returned unchanged."""
    prefix = "sqlite:///"
    if not url.startswith(prefix) or url == "sqlite:///:memory:":
        return url
    path = Path(url[len(prefix):])
    if not path.is_absolute():
        path = BACKEND_DIR / path
    path.parent.mkdir(parents=True, exist_ok=True)
    return prefix + path.as_posix()


def _yaml_section(path: Path, section: str) -> dict:
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc
    value = data.get(section) if isinstance(data, dict) else None
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{path}: '{section}' must be a mapping")
    return value


def load_settings(
    config_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    use_dotenv: bool = True,
) -> Settings:
    """All settings, with environment / .env overrides applied."""
    config_dir = Path(config_dir) if config_dir else CONFIG_DIR
    if env is None:
        if use_dotenv:
            from dotenv import load_dotenv

            load_dotenv(BACKEND_DIR / ".env", override=False)
        env = os.environ

    llm = load_llm_config(config_dir / "llm.yaml", env=env)
    repair = load_repair_config(config_dir / "verifier.yaml")

    sim = _yaml_section(config_dir / "simulator.yaml", "simulator")
    for var, key in (("SIM_SEED", "default_seed"), ("SIM_TICK_DELAY_MS", "default_tick_delay_ms")):
        if env.get(var):
            sim[key] = env[var]

    api: dict = {}
    if env.get("DATABASE_URL"):
        api["database_url"] = env["DATABASE_URL"]
    if env.get("FRONTEND_ORIGIN"):
        api["cors_origins"] = [o.strip() for o in env["FRONTEND_ORIGIN"].split(",") if o.strip()]
    try:
        return Settings(llm=llm, repair=repair, simulator=SimulatorSettings.model_validate(sim),
                        api=ApiSettings.model_validate(api))
    except ValidationError as exc:
        raise ConfigError(f"invalid settings: {exc}") from exc
