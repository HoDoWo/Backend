"""Every direct model call falls back when the free OpenRouter router fails (503/429)."""

from __future__ import annotations

from typing import Any

import httpx
import openai
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

import config


def _service_unavailable() -> openai.APIStatusError:
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    response = httpx.Response(503, request=request, json={"error": {"message": "Provider returned error"}})
    return openai.InternalServerError("Error code: 503 - Provider returned error", response=response, body=None)


class _FailingModel(GenericFakeChatModel):
    def _generate(self, *args: Any, **kwargs: Any):  # type: ignore[override]
        raise _service_unavailable()


def _answer(text: str) -> GenericFakeChatModel:
    return GenericFakeChatModel(messages=iter([AIMessage(content=text)]))


def test_a_503_from_openrouter_is_answered_by_gemini(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setattr(config, "_openrouter_chat", lambda: _FailingModel(messages=iter([])))
    monkeypatch.setattr(config, "_gemini_chat", lambda key, model=None, timeout=60: _answer("from gemini"))

    assert config.get_openrouter_llm().invoke("E18 on my washer").content == "from gemini"


def test_without_a_gemini_key_openrouter_is_tried_once_more(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    calls: list[str] = []

    class _BusyOnce(GenericFakeChatModel):
        def _generate(self, *args: Any, **kwargs: Any):  # type: ignore[override]
            calls.append("call")
            if len(calls) == 1:
                raise _service_unavailable()
            return super()._generate(*args, **kwargs)

    monkeypatch.setattr(
        config, "_openrouter_chat", lambda: _BusyOnce(messages=iter([AIMessage(content="second try")]))
    )

    assert config.get_openrouter_llm().invoke("hello").content == "second try"
    assert len(calls) == 2


def test_the_manual_tool_uses_the_model_with_fallbacks():
    import manual_retrieve

    assert manual_retrieve._get_openrouter_llm is config.get_openrouter_llm


def test_direct_calls_fall_back_to_gemini_flash(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    monkeypatch.delenv("GEMINI_FALLBACK_MODEL", raising=False)

    gemini = config.get_openrouter_llm().fallbacks[0]

    assert gemini.model_name == config.DEFAULT_GEMINI_FALLBACK_MODEL
    assert "generativelanguage.googleapis.com" in str(gemini.openai_api_base)


def test_the_gemini_fallback_model_can_be_changed(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    monkeypatch.setenv("GEMINI_FALLBACK_MODEL", "gemini-2.5-flash")

    assert config.get_openrouter_llm().fallbacks[0].model_name == "gemini-2.5-flash"


def test_an_overloaded_gemini_flash_falls_back_to_flash_lite(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.delenv("GEMINI_FALLBACK_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.setattr(config, "_openrouter_chat", lambda: _FailingModel(messages=iter([])))

    def gemini(key: str, model: str | None = None, timeout: int = 60):
        if model == config.DEFAULT_GEMINI_FALLBACK_MODEL:
            return _FailingModel(messages=iter([]))
        return _answer(f"from {model}")

    monkeypatch.setattr(config, "_gemini_chat", gemini)

    answer = config.get_openrouter_llm().invoke("hello").content

    assert answer == f"from {config.DEFAULT_GEMINI_MODEL}"


def test_the_gemini_fallbacks_have_a_short_timeout(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")

    flash, lite, openrouter = config.get_openrouter_llm().fallbacks

    assert flash.request_timeout == config.GEMINI_FALLBACK_TIMEOUT_SECONDS
    assert lite.request_timeout == config.GEMINI_FALLBACK_TIMEOUT_SECONDS
    assert lite.model_name == config.get_gemini_model()
    assert "openrouter.ai" in str(openrouter.openai_api_base)
