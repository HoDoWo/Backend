"""The chat falls back to other models when the free OpenRouter router fails."""

from __future__ import annotations

from typing import Any

import httpx
import openai
import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import ModelFallbackMiddleware
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage

import langchain_setup


def _service_unavailable() -> openai.APIStatusError:
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    response = httpx.Response(503, request=request, json={"error": {"message": "No instances available"}})
    return openai.InternalServerError("Error code: 503", response=response, body=None)


class _FailingModel(GenericFakeChatModel):
    """A chat model that always answers like an overloaded free provider."""

    def _generate(self, *args: Any, **kwargs: Any):  # type: ignore[override]
        raise _service_unavailable()


def test_fallbacks_are_gemini_then_openrouter_with_a_gemini_key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")

    models = langchain_setup._chat_fallback_models()

    assert len(models) == 2
    assert "generativelanguage.googleapis.com" in str(models[0].openai_api_base)
    assert models[0].max_retries == 0
    assert "openrouter.ai" in str(models[1].openai_api_base)


def test_fallback_is_openrouter_only_without_a_gemini_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")

    models = langchain_setup._chat_fallback_models()

    assert len(models) == 1
    assert "openrouter.ai" in str(models[0].openai_api_base)


def test_build_agent_installs_the_fallback_middleware(monkeypatch):
    captured: dict[str, Any] = {}

    def fake_create_agent(llm: Any, tools: list[Any], system_prompt: str, **kwargs: Any) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(langchain_setup, "create_agent", fake_create_agent)
    monkeypatch.setattr(langchain_setup, "_get_openrouter_llm", lambda: object())
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")

    langchain_setup.build_agent(None)

    middleware = captured["middleware"]
    assert len(middleware) == 1
    assert isinstance(middleware[0], ModelFallbackMiddleware)
    assert len(middleware[0].models) == 2


def test_a_503_from_the_main_model_is_answered_by_the_fallback():
    primary = _FailingModel(messages=iter([]))
    fallback = GenericFakeChatModel(messages=iter([AIMessage(content="Check the drain pump filter.")]))
    agent = create_agent(primary, [], middleware=[ModelFallbackMiddleware(fallback)])

    result = agent.invoke({"messages": [HumanMessage(content="My washer shows E18")]})

    assert result["messages"][-1].content == "Check the drain pump filter."


def test_the_error_is_raised_when_every_model_fails():
    agent = create_agent(
        _FailingModel(messages=iter([])),
        [],
        middleware=[ModelFallbackMiddleware(_FailingModel(messages=iter([])))],
    )

    with pytest.raises(openai.InternalServerError):
        agent.invoke({"messages": [HumanMessage(content="Hello")]})
