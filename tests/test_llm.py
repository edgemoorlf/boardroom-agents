"""The LLM boundary: provider selection and the OpenAI request shape.

No network. The OpenAI client is constructed with a dummy key and its transport
replaced, so these assert how a request is *built* rather than what a model says.
"""

from __future__ import annotations

from typing import Any

import pytest

from boardroom import config
from boardroom.llm import (
    LlmMessage,
    LlmToolCall,
    MockLlmClient,
    OpenAiClient,
    get_client,
)
from boardroom.tools import TOOL_SPECS


# ── Provider selection ───────────────────────────────────────────────────────


def test_defaults_to_the_offline_mock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PROVIDER", raising=False)
    monkeypatch.setattr(config, "load_env_file", lambda *a, **k: None)
    assert config.provider() == config.MOCK_PROVIDER
    assert isinstance(get_client(), MockLlmClient)


def test_openai_without_a_key_falls_back_to_the_mock(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing secret must not break the demo, only downgrade it."""
    monkeypatch.setattr(config, "load_env_file", lambda *a, **k: None)
    monkeypatch.setenv("PROVIDER", "openai")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert config.provider() == config.MOCK_PROVIDER
    assert isinstance(get_client(), MockLlmClient)


def test_unknown_provider_falls_back_to_the_mock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "load_env_file", lambda *a, **k: None)
    monkeypatch.setenv("PROVIDER", "hal9000")
    assert config.provider() == config.MOCK_PROVIDER


def test_shell_environment_beats_the_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """`PROVIDER=mock uv run ...` must override whatever .env says."""
    env_file = tmp_path / ".env"
    env_file.write_text("PROVIDER=openai\n", encoding="utf-8")
    monkeypatch.setenv("PROVIDER", "mock")
    config.load_env_file(env_file)
    assert config.provider() == config.MOCK_PROVIDER


# ── OpenAI request shape ─────────────────────────────────────────────────────


class _Recorder:
    """Captures the kwargs the client would send, and returns a canned reply."""

    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}

    def create(self, **kwargs: Any) -> Any:
        self.kwargs = kwargs

        class _Message:
            content = "ok"
            tool_calls = None

        class _Choice:
            message = _Message()

        class _Response:
            choices = [_Choice()]

        return _Response()


def _client_with(recorder: _Recorder) -> OpenAiClient:
    client = OpenAiClient(api_key="test-key-never-used", model="gpt-4o-mini")
    client._client.chat.completions = recorder  # type: ignore[assignment]
    return client


def test_empty_tools_are_omitted_from_the_request() -> None:
    """The API rejects an empty tools array, and the governance judge reviews
    text with no tools by design. Sending `tools: []` made every judge call
    fail, and the failure was swallowed -- the judge silently never ran."""
    recorder = _Recorder()
    _client_with(recorder).complete([LlmMessage(role="user", content="hi")], [])
    assert "tools" not in recorder.kwargs
    assert "tool_choice" not in recorder.kwargs


def test_tools_are_sent_when_present() -> None:
    recorder = _Recorder()
    _client_with(recorder).complete([LlmMessage(role="user", content="hi")], TOOL_SPECS)
    assert recorder.kwargs["tools"] == TOOL_SPECS
    assert recorder.kwargs["tool_choice"] == "auto"


def test_tool_results_are_serialized_with_their_call_id() -> None:
    recorder = _Recorder()
    messages = [
        LlmMessage(role="system", content="rules"),
        LlmMessage(role="user", content="q"),
        LlmMessage(
            role="assistant",
            content=None,
            tool_calls=[LlmToolCall(id="call_1", name="list_meetings", arguments="{}")],
        ),
        LlmMessage(role="tool", tool_call_id="call_1", name="list_meetings", content="[]"),
    ]
    _client_with(recorder).complete(messages, TOOL_SPECS)
    sent = recorder.kwargs["messages"]

    assistant = sent[2]
    assert assistant["tool_calls"][0]["type"] == "function"
    assert assistant["tool_calls"][0]["function"]["name"] == "list_meetings"
    assert sent[3]["tool_call_id"] == "call_1"


def test_a_response_with_no_choices_is_an_error() -> None:
    from boardroom.llm import LlmError

    class _Empty:
        def create(self, **kwargs: Any) -> Any:
            class _Response:
                choices: list[Any] = []

            return _Response()

    with pytest.raises(LlmError, match="no choices"):
        _client_with(_Empty()).complete([LlmMessage(role="user", content="hi")], [])
