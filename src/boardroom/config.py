"""Paths, provider selection, and every loop budget in the system.

The budgets live here rather than beside the loops they bound, so that "what
stops this system from running away" is one short file you can read top to
bottom. Nothing in this module imports the rest of the package.
"""

from __future__ import annotations

import os
from pathlib import Path

# Repo root, from src/boardroom/config.py -> src/boardroom -> src -> root.
ROOT: Path = Path(__file__).resolve().parents[2]
DB_PATH: Path = ROOT / "data" / "board.db"
POLICY_PATH: Path = ROOT / "policies" / "answer_policy.md"
ENV_PATH: Path = ROOT / ".env"
# Append-only record of every call arriving over the MCP boundary. Holds what
# was asked and what was decided -- never the records themselves.
AUDIT_LOG_PATH: Path = ROOT / "logs" / "audit.jsonl"

# ── Budgets. Every loop in this system is bounded by one of these. ────────────
MAX_TOOL_TURNS: int = 6  # research: model <-> tool round trips per draft
MAX_REVISIONS: int = 2  # orchestrator: governance -> research revision rounds
GLOBAL_STEP_BUDGET: int = 40  # orchestrator: total trace steps before a hard stop
SEARCH_LIMIT: int = 5  # tools: document chunks returned by search_documents
SNIPPET_CHARS: int = 300  # tools: characters of chunk text per search hit
REQUEST_TIMEOUT_S: float = 30.0  # llm: per-request timeout for a live provider

# ── Providers ────────────────────────────────────────────────────────────────
MOCK_PROVIDER: str = "mock"
OPENAI_PROVIDER: str = "openai"
PROVIDERS: tuple[str, ...] = (MOCK_PROVIDER, OPENAI_PROVIDER)
DEFAULT_MODEL: str = "gpt-4o-mini"


def load_env_file(path: Path = ENV_PATH) -> None:
    """Load KEY=VALUE lines from a .env file into os.environ.

    Existing environment variables always win, so an explicit `PROVIDER=mock
    uv run ...` overrides the file. Deliberately tiny: a dotenv dependency is
    not worth it for six lines of parsing.
    """
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def provider() -> str:
    """The configured LLM provider, defaulting to the offline mock.

    Falls back to the mock when a live provider is selected without an API key,
    so the demo can never fail closed on a missing secret.
    """
    load_env_file()
    name = os.environ.get("PROVIDER", MOCK_PROVIDER).strip().lower()
    if name not in PROVIDERS:
        return MOCK_PROVIDER
    if name == OPENAI_PROVIDER and not api_key():
        return MOCK_PROVIDER
    return name


def model() -> str:
    """Model id for a live provider. Ignored when the provider is the mock."""
    load_env_file()
    return os.environ.get("MODEL", "").strip() or DEFAULT_MODEL


def api_key() -> str:
    """OpenAI API key, or an empty string when unset."""
    load_env_file()
    return os.environ.get("OPENAI_API_KEY", "").strip()
