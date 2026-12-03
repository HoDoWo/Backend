"""The language the app wants the AI to answer in (app-kotlin #237).

The app sends its language as ``Accept-Language`` on every request and, for the chat,
also as a ``language`` field. Only the app's languages are supported; anything else
falls back to English, so the answer language is always predictable.
"""

from __future__ import annotations

from typing import Any

SUPPORTED_LANGUAGES = {
    "en": "English",
    "it": "Italian",
    "es": "Spanish",
    "ca": "Catalan",
}
DEFAULT_LANGUAGE = "en"


def supported_language(value: Any) -> str | None:
    """'es-ES', 'ES' or 'es_ES' -> 'es'; None when the language is not supported."""
    primary = str(value or "").strip().lower().replace("_", "-").split("-", 1)[0]
    return primary if primary in SUPPORTED_LANGUAGES else None


def from_accept_language(header: str | None) -> str | None:
    """The supported language the client prefers most in an Accept-Language header."""
    choices: list[tuple[float, int, str]] = []
    for index, part in enumerate(str(header or "").split(",")):
        tag, _, params = part.strip().partition(";")
        weight = 1.0
        for param in params.split(";"):
            name, _, value = param.strip().partition("=")
            if name.strip() == "q":
                try:
                    weight = float(value)
                except ValueError:
                    weight = 0.0
        language = supported_language(tag)
        if language and weight > 0:
            choices.append((-weight, index, language))
    return min(choices)[2] if choices else None


def request_language(headers: Any, explicit: Any = None) -> str:
    """The answer language: the explicit field, else Accept-Language, else English."""
    return (
        supported_language(explicit)
        or from_accept_language(headers.get("accept-language") if headers is not None else None)
        or DEFAULT_LANGUAGE
    )


def language_name(code: str) -> str:
    return SUPPORTED_LANGUAGES.get(supported_language(code) or DEFAULT_LANGUAGE, "English")


def answer_rule(code: str) -> str:
    """The prompt line that keeps an AI answer in the app language."""
    name = language_name(code)
    return (
        f"LANGUAGE: write your whole answer in {name}, the language of the user's app, "
        f"whatever language the photo, the manual or earlier messages are in, unless the "
        f"user explicitly asks for another language. Keep brand names, model codes, part "
        f"numbers, error codes (such as E15) and the texts printed on the appliance "
        f"exactly as written."
    )


# Progress steps of POST /api/chat/stream, shown to the user while the agent works:
# step id -> language -> (title, detail). Tools without a text use "tool".
STREAM_STEPS: dict[str, dict[str, tuple[str, str]]] = {
    "identifying": {
        "en": ("Identifying appliance...", "Analyzing image features"),
        "it": ("Riconosco l'elettrodomestico...", "Analizzo l'immagine"),
        "es": ("Identificando el electrodoméstico...", "Analizando la imagen"),
        "ca": ("Identificant l'electrodomèstic...", "Analitzant la imatge"),
    },
    "analyzing": {
        "en": ("Analyzing query...", "Interpreting question"),
        "it": ("Analizzo la domanda...", "Interpreto la richiesta"),
        "es": ("Analizando la consulta...", "Interpretando la pregunta"),
        "ca": ("Analitzant la consulta...", "Interpretant la pregunta"),
    },
    "manual_retrieve": {
        "en": ("Searching manuals...", "Retrieving the manufacturer's instructions"),
        "it": ("Cerco nei manuali...", "Recupero le istruzioni del produttore"),
        "es": ("Buscando en los manuales...", "Obteniendo las instrucciones del fabricante"),
        "ca": ("Cercant als manuals...", "Obtenint les instruccions del fabricant"),
    },
    "image_generation": {
        "en": ("Drawing the visual guide...", "Marking the steps on your photo"),
        "it": ("Disegno la guida visiva...", "Segno i passaggi sulla tua foto"),
        "es": ("Dibujando la guía visual...", "Marcando los pasos en tu foto"),
        "ca": ("Dibuixant la guia visual...", "Marcant els passos a la teva foto"),
    },
    "control_panel_analysis": {
        "en": ("Reading the control panel...", "Finding buttons and dials"),
        "it": ("Leggo il pannello di controllo...", "Cerco tasti e manopole"),
        "es": ("Leyendo el panel de mandos...", "Buscando botones y mandos"),
        "ca": ("Llegint el tauler de comandaments...", "Cercant botons i comandaments"),
    },
    "tool": {
        "en": ("Working on it...", "Preparing your answer"),
        "it": ("Ci sto lavorando...", "Preparo la risposta"),
        "es": ("Trabajando en ello...", "Preparando tu respuesta"),
        "ca": ("Hi estic treballant...", "Preparant la resposta"),
    },
    "generating": {
        "en": ("Finalizing visual guide...", "Preparing interactive layout"),
        "it": ("Completo la guida visiva...", "Preparo la guida interattiva"),
        "es": ("Terminando la guía visual...", "Preparando la guía interactiva"),
        "ca": ("Acabant la guia visual...", "Preparant la guia interactiva"),
    },
}


def stream_step(step: str, language: str) -> tuple[str, str]:
    """(title, detail) of a chat-stream step in [language]; unknown steps use "tool"."""
    texts = STREAM_STEPS.get(step) or STREAM_STEPS["tool"]
    return texts.get(supported_language(language) or DEFAULT_LANGUAGE, texts[DEFAULT_LANGUAGE])
