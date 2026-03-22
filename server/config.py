"""
Central application configuration.

All environment-driven settings and compile-time constants live here.
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import quote_plus

from dotenv import load_dotenv

# Load .env file from project root (override system env vars)
_env_path = Path(__file__).parent.parent / ".env"
load_dotenv(_env_path, override=True)

# ── LLM Configuration ─────────────────────────────────────────────────────────
# Provider: "anthropic" or "openai-compatible" (for LM Studio, Ollama, etc.)
LLM_PROVIDER: str = os.getenv("LLM_PROVIDER", "anthropic")

# Anthropic Claude API
ANTHROPIC_API_KEY: str = os.getenv("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL: str = os.getenv("ANTHROPIC_MODEL", "claude-3-5-sonnet-20241022")

# OpenAI-compatible (LM Studio, Ollama) - base_url must include /v1
LMSTUDIO_BASE_URL: str = os.getenv("LMSTUDIO_BASE_URL", "http://127.0.0.1:11434/v1")
LMSTUDIO_MODEL: str = os.getenv("LMSTUDIO_MODEL", "gpt")

# ── PostgreSQL ─────────────────────────────────────────────────────────────────
POSTGRES_HOST: str = os.getenv("POSTGRES_HOST", "127.0.0.1")
POSTGRES_PORT: int = int(os.getenv("POSTGRES_PORT", "5432"))
POSTGRES_USER: str = os.getenv("POSTGRES_USER", "root")
POSTGRES_PASSWORD: str = os.getenv("POSTGRES_PASSWORD", "123123")
POSTGRES_DB: str = os.getenv("POSTGRES_DB", "alien")
POSTGRES_DSN: str = os.getenv(
    "POSTGRES_DSN",
    f"postgresql://{quote_plus(POSTGRES_USER)}:{quote_plus(POSTGRES_PASSWORD)}"
    f"@{POSTGRES_HOST}:{POSTGRES_PORT}/{POSTGRES_DB}",
)

# ── API / CORS ─────────────────────────────────────────────────────────────────
# Comma-separated list of allowed origins; defaults to "*" for local dev.
_raw_origins = os.getenv("CORS_ORIGINS", "*")
CORS_ORIGINS: list[str] = [o.strip() for o in _raw_origins.split(",")]
