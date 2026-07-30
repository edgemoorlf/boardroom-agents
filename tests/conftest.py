"""Test-wide defaults.

The suite must be hermetic: same result on a laptop with a populated `.env`, in
CI with no secrets at all, and on a plane. Without this, `uv run pytest` picks up
whatever provider the developer happens to have configured and starts making
billable network calls -- and the loop-bound tests, which count calls against a
stub client, fail because the governance judge shares that client.

Tests that specifically exercise the live path override this themselves with
their own `monkeypatch.setenv`, which takes precedence.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def force_offline_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin every test to the deterministic offline provider."""
    monkeypatch.setenv("PROVIDER", "mock")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
