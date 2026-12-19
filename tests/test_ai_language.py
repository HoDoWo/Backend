"""The AI answers in the app language: en, es and ca (app-kotlin #237)."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import config
import langchain_setup
import listing_ai
import request_language
from endpoints import environmental_tip
from index import app
from jwt_helpers import bearer, make_token

client = TestClient(app, headers=bearer(make_token()))

LANGUAGES = {"en": "English", "es": "Spanish", "ca": "Catalan"}


# ---------- Picking the language ----------


@pytest.mark.parametrize(
    ("explicit", "header", "expected"),
    [
        ("es", None, "es"),
        ("ca-ES", None, "ca"),
        ("EN_gb", None, "en"),
        (None, "es-ES,es;q=0.9,en;q=0.8", "es"),
        (None, "fr-FR,ca;q=0.7,en;q=0.5", "ca"),
        (None, "en;q=0.4,es;q=0.9", "es"),
        ("ca", "es", "ca"),
        ("fr", "es", "es"),
        ("fr", None, "en"),
        (None, "fr-FR,de;q=0.8", "en"),
        (None, "es;q=0", "en"),
        (None, "", "en"),
        ("", None, "en"),
    ],
)
def test_the_language_comes_from_the_field_then_the_header_then_english(explicit, header, expected):
    headers = {"accept-language": header} if header is not None else {}
    assert request_language.request_language(headers, explicit) == expected


@pytest.mark.parametrize(("code", "name"), LANGUAGES.items())
def test_the_agent_prompt_names_the_answer_language(code, name):
    prompt = langchain_setup.system_prompt_for(code)

    assert f"write your whole answer in {name}" in prompt
    assert "error codes (such as E15)" in prompt
    assert "model codes" in prompt


def test_an_unsupported_language_falls_back_to_english():
    assert "write your whole answer in English" in langchain_setup.system_prompt_for("fr")


# ---------- Chat ----------


class FakeAgent:
    def invoke(self, request):
        return {"messages": [type("Message", (), {"content": "Hola"})()]}


@pytest.fixture
def agent_languages(monkeypatch):
    languages: list[str] = []

    def fake_build_agent(image_path, language="en"):
        languages.append(language)
        return FakeAgent()

    monkeypatch.setattr("langchain_setup.build_agent", fake_build_agent)
    monkeypatch.setattr("langchain_setup.ensure_image_overlay", lambda *args: None)
    return languages


@pytest.mark.parametrize("code", LANGUAGES)
def test_chat_answers_in_the_language_field(agent_languages, code):
    result = client.post("/api/chat", json={"message": "Hello", "language": code})

    assert result.status_code == 200
    assert agent_languages == [code]


@pytest.mark.parametrize("code", LANGUAGES)
def test_chat_answers_in_the_accept_language_header(agent_languages, code):
    result = client.post("/api/chat", json={"message": "Hello"}, headers={"Accept-Language": code})

    assert result.status_code == 200
    assert agent_languages == [code]


def test_chat_form_requests_carry_the_language_too(agent_languages):
    result = client.post("/api/chat", data={"message": "Hola", "language": "ca"})

    assert result.status_code == 200
    assert agent_languages == ["ca"]


def test_chat_without_a_supported_language_answers_in_english(agent_languages):
    result = client.post(
        "/api/chat", json={"message": "Bonjour", "language": "fr"}, headers={"Accept-Language": "fr-FR"}
    )

    assert result.status_code == 200
    assert agent_languages == ["en"]


def test_chat_stream_answers_in_the_app_language(monkeypatch):
    languages: list[str] = []

    class StreamAgent:
        async def astream_events(self, request, version):
            if False:
                yield {}

    def fake_build_agent(image_path, language="en"):
        languages.append(language)
        return StreamAgent()

    monkeypatch.setattr("langchain_setup.build_agent", fake_build_agent)
    monkeypatch.setattr("langchain_setup.ensure_image_overlay", lambda *args: None)

    with client.stream("POST", "/api/chat/stream", json={"message": "Hola"}, headers={"Accept-Language": "es"}) as response:
        response.read()

    assert languages == ["es"]


def test_the_agent_is_built_with_the_language(monkeypatch):
    captured = {}

    def fake_create_agent(llm, tools, system_prompt, **_kwargs):
        captured["prompt"] = system_prompt
        return object()

    monkeypatch.setattr(langchain_setup, "create_agent", fake_create_agent)
    monkeypatch.setattr(langchain_setup, "_get_openrouter_llm", lambda: object())

    langchain_setup.build_agent(None, language="ca")

    assert "write your whole answer in Catalan" in captured["prompt"]


# ---------- Daily tip ----------


class FakeLlm:
    def __init__(self):
        self.prompts: list[str] = []

    def invoke(self, messages):
        self.prompts.append(messages[0]["content"])
        return type("Answer", (), {"content": f"Tip {len(self.prompts)}"})()


@pytest.fixture
def tip_llm(monkeypatch):
    environmental_tip._tip_cache.clear()
    llm = FakeLlm()
    monkeypatch.setattr(config, "get_openrouter_llm", lambda: llm)
    yield llm
    environmental_tip._tip_cache.clear()


@pytest.mark.parametrize(("code", "name"), LANGUAGES.items())
def test_the_tip_is_written_in_the_app_language(tip_llm, code, name):
    result = client.get("/api/appliances/environmental-tip", headers={"Accept-Language": code})

    assert result.status_code == 200
    assert f"write your whole answer in {name}" in tip_llm.prompts[0]


def test_each_language_has_its_own_tip_of_the_day(tip_llm):
    spanish = client.get("/api/appliances/environmental-tip", headers={"Accept-Language": "es"}).json()
    catalan = client.get("/api/appliances/environmental-tip", headers={"Accept-Language": "ca"}).json()
    spanish_again = client.get("/api/appliances/environmental-tip", headers={"Accept-Language": "es"}).json()

    assert spanish != catalan
    assert spanish_again == spanish
    assert len(tip_llm.prompts) == 2


# ---------- Sell form ----------


class FakeModel:
    def __init__(self):
        self.messages = None

    def invoke(self, messages):
        self.messages = messages
        content = json.dumps({"low": 10, "high": 20, "currency": "USD", "rationale": "ok"})
        return type("Response", (), {"content": content})()


@pytest.mark.parametrize(("code", "name"), LANGUAGES.items())
def test_the_price_rationale_is_written_in_the_app_language(monkeypatch, code, name):
    model = FakeModel()
    monkeypatch.setattr(listing_ai.config, "get_openrouter_llm", lambda: model)

    result = client.post(
        "/api/marketplace/listings/estimate", json={"title": "Bosch pump"}, headers={"Accept-Language": code}
    )

    assert result.status_code == 200
    assert f"write your whole answer in {name}" in model.messages[0][1]


def test_the_polished_description_keeps_the_sellers_language():
    assert "never translate it" in listing_ai.POLISH_SYSTEM_PROMPT


# ---------- Chat stream progress steps ----------


def _stream_steps(monkeypatch, language: str) -> list[dict]:
    class ToolAgent:
        async def astream_events(self, request, version):
            yield {"event": "on_tool_start", "name": "manual_retrieve", "data": {}}
            yield {"event": "on_tool_end", "name": "manual_retrieve", "data": {"output": None}}

        async def ainvoke(self, request):
            return {"messages": [type("Message", (), {"content": "ok"})()]}

    monkeypatch.setattr("langchain_setup.build_agent", lambda image_path, **_: ToolAgent())
    monkeypatch.setattr("langchain_setup.ensure_image_overlay", lambda *args: None)

    with client.stream(
        "POST", "/api/chat/stream", json={"message": "Hola"}, headers={"Accept-Language": language}
    ) as response:
        body = response.read().decode()

    steps, event = [], None
    for line in body.splitlines():
        if line.startswith("event:"):
            event = line.removeprefix("event:").strip()
        elif line.startswith("data:") and event == "step":
            steps.append(json.loads(line.removeprefix("data:")))
    return steps


@pytest.mark.parametrize(
    ("code", "analyzing", "manual"),
    [
        ("en", "Analyzing query...", "Searching manuals..."),
        ("es", "Analizando la consulta...", "Buscando en los manuales..."),
        ("ca", "Analitzant la consulta...", "Cercant als manuals..."),
    ],
)
def test_stream_steps_are_written_in_the_app_language(monkeypatch, code, analyzing, manual):
    steps = _stream_steps(monkeypatch, code)

    assert [step["step"] for step in steps] == ["analyzing", "tool"]
    assert steps[0]["title"] == analyzing
    assert steps[1]["title"] == manual
    assert steps[1]["tool"] == "manual_retrieve"


def test_every_stream_step_has_every_language():
    for texts in request_language.STREAM_STEPS.values():
        assert set(texts) == set(request_language.SUPPORTED_LANGUAGES)


def test_an_unknown_tool_uses_the_generic_step():
    assert request_language.stream_step("new_tool", "es") == request_language.STREAM_STEPS["tool"]["es"]
