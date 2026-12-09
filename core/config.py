"""Typed process settings.

Values are read from the environment on each call so tests and the running
server see the same source of truth. Secrets are never included in ``repr``
or in :meth:`Settings.public_dict`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional


_PLACEHOLDER_MARKERS = ("your_", "changeme", "replace_me", "todo")


def usable_secret(value: Optional[str]) -> Optional[str]:
    """Return a secret that looks real, or None for blanks and templates."""
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    lowered = stripped.lower()
    if lowered in {"none", "null", "nil", "undefined", "todo"}:
        return None
    if lowered.endswith("_here") or any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
        return None
    return stripped


def _bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _optional_float_env(name: str) -> Optional[float]:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    try:
        return float(raw)
    except ValueError:
        return None


@dataclass(frozen=True)
class Settings:
    llm_provider: str
    openai_api_key: Optional[str]
    anthropic_api_key: Optional[str]
    openrouter_api_key: Optional[str]
    aiml_api_key: Optional[str]
    openai_model: str
    anthropic_model: str
    openrouter_model: str
    aiml_model: str
    embedding_model: str
    request_timeout_s: float
    max_retries: int
    agent_qa_enabled: bool
    log_level: str
    log_format: str
    price_in_per_million: Optional[float]
    price_out_per_million: Optional[float]

    @property
    def model(self) -> str:
        if self.llm_provider == "openai":
            return self.openai_model
        if self.llm_provider == "anthropic":
            return self.anthropic_model
        if self.llm_provider == "aiml":
            return self.aiml_model
        if self.llm_provider == "mock":
            return "mock-deterministic"
        return self.openrouter_model

    @property
    def provider_configured(self) -> bool:
        if self.llm_provider == "mock":
            return True
        return self._provider_key() is not None

    @property
    def embedding_mode(self) -> str:
        # Anthropic has no embeddings endpoint. Unconfigured providers use the local ONNX model.
        if self.llm_provider in {"openai", "openrouter", "aiml"} and self.provider_configured:
            return "provider"
        return "local"

    def _provider_key(self) -> Optional[str]:
        return {
            "openai": self.openai_api_key,
            "anthropic": self.anthropic_api_key,
            "openrouter": self.openrouter_api_key,
            "aiml": self.aiml_api_key,
        }.get(self.llm_provider)

    def public_dict(self) -> dict:
        return {
            "llm_provider": self.llm_provider,
            "provider_configured": self.provider_configured,
            "model": self.model,
            "request_timeout_s": self.request_timeout_s,
            "max_retries": self.max_retries,
            "agent_qa_enabled": self.agent_qa_enabled,
            "log_format": self.log_format,
            "embedding": self.embedding_mode,
            "price_configured": self.price_in_per_million is not None and self.price_out_per_million is not None,
        }

    def __repr__(self) -> str:
        visible = self.public_dict()
        return "Settings(" + ", ".join(f"{key}={value!r}" for key, value in visible.items()) + ")"


def load_settings() -> Settings:
    """Read settings from the current environment."""
    provider = os.getenv("LLM_PROVIDER", "openrouter").strip().lower() or "openrouter"
    return Settings(
        llm_provider=provider,
        openai_api_key=usable_secret(os.getenv("OPENAI_API_KEY")),
        anthropic_api_key=usable_secret(os.getenv("ANTHROPIC_API_KEY")),
        openrouter_api_key=usable_secret(os.getenv("OPENROUTER_API_KEY")),
        aiml_api_key=usable_secret(os.getenv("AIML_API_KEY")),
        openai_model=os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini",
        anthropic_model=os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-5").strip() or "claude-sonnet-4-5",
        openrouter_model=os.getenv("OPENROUTER_MODEL", "meta-llama/llama-3.3-70b-instruct:free").strip()
        or "meta-llama/llama-3.3-70b-instruct:free",
        aiml_model=os.getenv("AIML_MODEL", "meta-llama/Llama-3.3-70B-Instruct-Turbo").strip()
        or "meta-llama/Llama-3.3-70B-Instruct-Turbo",
        embedding_model=os.getenv("EMBEDDING_MODEL", "text-embedding-3-small").strip() or "text-embedding-3-small",
        request_timeout_s=max(1.0, _float_env("LLM_TIMEOUT_SECONDS", 45.0)),
        max_retries=max(0, _int_env("LLM_MAX_RETRIES", 2)),
        agent_qa_enabled=_bool_env("AGENT_QA_ENABLED", False),
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        log_format=os.getenv("LOG_FORMAT", "json").strip().lower() or "json",
        price_in_per_million=_optional_float_env("LLM_PRICE_IN_PER_MILLION"),
        price_out_per_million=_optional_float_env("LLM_PRICE_OUT_PER_MILLION"),
    )


def known_secrets() -> list:
    """Secrets currently loaded, used only to redact logs."""
    settings = load_settings()
    values = [
        settings.openai_api_key,
        settings.anthropic_api_key,
        settings.openrouter_api_key,
        settings.aiml_api_key,
        usable_secret(os.getenv("GITHUB_TOKEN")),
        usable_secret(os.getenv("SECRET_KEY")),
    ]
    return [value for value in values if value]
