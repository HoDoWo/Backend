"""
LangChain agent construction for the HoDoWo appliance assistant.
"""

import os
import json
import types
from typing import Any

from langchain.agents import create_agent
from langchain.agents.middleware import ModelFallbackMiddleware
from langchain_core.tools import StructuredTool
from langchain_openai import ChatOpenAI

if __package__:
    from .config import (
        GEMINI_OPENAI_BASE_URL,
        get_gemini_model,
        get_openrouter_api_key,
        get_openrouter_model,
        get_optional_env,
    )
    from .request_language import DEFAULT_LANGUAGE, answer_rule
    from .logging_config import get_logger
    from .image_generation import generate_overlay
    from .manual_retrieve import clarification_manual, retrieve_manual
else:
    from config import (
        GEMINI_OPENAI_BASE_URL,
        get_gemini_model,
        get_openrouter_api_key,
        get_openrouter_model,
        get_optional_env,
    )
    from request_language import DEFAULT_LANGUAGE, answer_rule
    from logging_config import get_logger
    from image_generation import generate_overlay
    from manual_retrieve import clarification_manual, retrieve_manual
from dotenv import load_dotenv

load_dotenv()

logger = get_logger(__name__)

SYSTEM_PROMPT = """You are HoDoWo, a cautious multimodal home-appliance assistant.
When an image is provided, use manual_retrieve to identify the appliance and retrieve
instructions in one call. If no image is provided, answer from the conversation so far: the appliance the user is
talking about, your earlier answers and guides, and earlier photos (shown in the history as
"[Sent a photo of ...]", described by your answer after them). Treat that as known and answer
follow-up questions directly. Suggest attaching an image only when the appliance is still
unknown or a visual guide would really help; do not fail or guess a model nobody named.
When an exact figure depends on a model nobody named (a cycle time, a temperature, a load),
still answer: give the typical value, use what the earlier guide, the programme name or the
display already show (for example "Rapid 30" lasts about 30 minutes), and say where to check
it on the appliance. Never ask the user to send again a photo that is already in the history,
and never mention your tools or their names to the user.
Always answer in the language given in the LANGUAGE line at the end of these
instructions, and pass the user's request to manual_retrieve in that language.
Generate an annotated image when the user asks how to do something or when visual guidance
is useful. When an image is available, always call image_generation after manual_retrieve,
even when manual_retrieve needs clarification; use the safest available steps or a visual
request for the user to identify the missing control. Provide super summarized instructions and steps to the generate image tool.
If any tool reports low confidence, missing model, needs_better_image, or needs_clarification,
ask the user for the missing information or image instead of guessing. Do not retry a tool
when the required input is absent. Never recommend unsafe servicing, bypassing safety
features, or opening the appliance. If user provides an image, always try to finish your answer with an generated image overlay, even if the manual retrieval needs clarification"""


# Longest wait for one model answer.
LLM_TIMEOUT_SECONDS = 60

def _json_tool_results(messages: list[object]) -> list[dict[str, Any]]:
    """Return JSON objects emitted by LangChain tool messages."""
    results: list[dict[str, Any]] = []
    for message in messages:
        content = getattr(message, "content", None)
        candidates = content if isinstance(content, list) else [content]
        for candidate in candidates:
            if not isinstance(candidate, str):
                continue
            try:
                value = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                results.append(value)
    return results


def ensure_image_overlay(
    messages: list[object],
    image_path: str | None,
    user_request: str,
) -> str | None:
    """Complete the image workflow if the agent stopped before image generation."""
    if not image_path:
        return None

    results = _json_tool_results(messages)
    image_result = next((item for item in reversed(results) if item.get("image_url")), None)
    if image_result:
        return str(image_result["image_url"])
    # The agent already tried the overlay and it failed: trying again would only
    # spend the time left (and Kie credits) and risk the Vercel timeout.
    if any("image_url" in item and "error" in item for item in results):
        return None

    manual = next(
        (item for item in reversed(results) if {"summary", "steps"}.issubset(item)),
        None,
    )

    try:
        if manual is None:
            try:
                manual = retrieve_manual(user_request, image_path)
                # The agent answered without calling the manual tool: keep this
                # manual with the tool results, so the answer has its steps (and
                # pins) even when the overlay below fails (e.g. no Kie credits).
                messages.append(types.SimpleNamespace(type="tool", content=json.dumps(manual)))
            except ValueError as exc:
                manual = clarification_manual(str(exc))

        steps = manual.get("steps") or [
            "Follow the requested operation using the controls visible in the original image."
        ]
        overlay = generate_overlay(
            image_path,
            str(manual.get("summary") or user_request),
            steps,
        )
        return str(overlay["image_url"])
    except (FileNotFoundError, RuntimeError, ValueError, KeyError) as exc:
        logger.warning("Could not complete the image overlay workflow: %s", exc)
        return None


def _get_openrouter_llm() -> ChatOpenAI:
    return ChatOpenAI(
        model=get_openrouter_model(),
        api_key=get_openrouter_api_key(),
        base_url="https://openrouter.ai/api/v1",
        # A stuck model call must not use up the whole 300 s of Vercel.
        timeout=LLM_TIMEOUT_SECONDS,
        max_retries=1,
    )


def _chat_fallback_models() -> list[ChatOpenAI]:
    """Models tried in order when the main chat model fails.

    The free OpenRouter router often answers 503 (no free instance) or 429
    (rate limit). With ``GEMINI_API_KEY`` set the chat first falls back to
    Gemini directly; then it asks OpenRouter once more, which usually routes
    the request to another free model.
    """
    models: list[ChatOpenAI] = []
    gemini_key = get_optional_env("GEMINI_API_KEY")
    if gemini_key:
        models.append(
            ChatOpenAI(
                model=get_gemini_model(),
                api_key=gemini_key,
                base_url=GEMINI_OPENAI_BASE_URL,
                timeout=LLM_TIMEOUT_SECONDS,
                # A 429 means the daily quota is gone: move on at once.
                max_retries=0,
            )
        )
    models.append(_get_openrouter_llm())
    return models


def system_prompt_for(language: str = DEFAULT_LANGUAGE) -> str:
    """The agent instructions with the answer language of the app (#237)."""
    return f"{SYSTEM_PROMPT}\n{answer_rule(language)}"


def build_agent(image_path: str | None = None, language: str = DEFAULT_LANGUAGE):
    """Build the HoDoWo agent with the declared appliance tools, answering in [language]."""
    logger.debug("Building LangChain agent (has_image=%s, language=%s)", image_path is not None, language)
    agent_language = language

    def manual_tool(
        user_request: str,
        brand: str = "",
        model: str = "",
    ) -> dict[str, Any]:
        try:
            return retrieve_manual(user_request, image_path, brand or None, model or None)
        except ValueError as exc:
            return clarification_manual(str(exc))
        except RuntimeError as exc:
            # The model answered in an unexpected format: do not stop the whole chat,
            # let the agent answer with safe generic guidance instead.
            logger.warning("Manual retrieval failed: %s", exc)
            return clarification_manual(
                "The manual could not be read for this appliance. "
                "Ask the user for the brand and model or a clearer photo of the panel."
            )

    def overlay_tool(instructions: str, steps: list[str]) -> dict[str, Any]:
        # A failed overlay (Kie not configured, out of credits, timeout...) must not
        # stop the whole answer: the agent still returns the guide without the image.
        try:
            return generate_overlay(image_path, instructions, steps)
        except (FileNotFoundError, RuntimeError, ValueError, KeyError) as exc:
            logger.warning("Image overlay failed: %s", exc)
            return {"image_url": None, "error": f"The annotated image is not available: {exc}"}

    manual = StructuredTool.from_function(
        func=manual_tool,
        name="manual_retrieve",
        description=(
            "Use the original image and user request to identify the appliance, brand "
            "and model, then retrieve safe operating instructions. Optional brand and "
            "model hints may be provided. The original image is automatically supplied."
        ),
    )
    overlay = StructuredTool.from_function(
        func=overlay_tool,
        name="image_generation",
        description=(
            "Generate an annotated overlay of the original image using "
            "Kie Nano Banana."
        ),
    )

    def panel_tool(
        brand: str = "",
        model: str = "",
        language: str = agent_language,
    ) -> dict[str, Any]:
        """Detect the controls on the panel in the uploaded photo."""
        if not image_path:
            return {"controls": [], "error": "no panel image was uploaded"}

        # Imported here on purpose: the module-level import block is also edited
        # by the in-flight image-generation work (#10), so keeping it untouched
        # avoids a merge conflict.
        if __package__:
            from .panel_analyze import PanelControlError, analyze_panel
        else:
            from panel_analyze import PanelControlError, analyze_panel

        try:
            controls = analyze_panel(
                image_path, brand=brand, model=model, language=language
            )
        except (PanelControlError, FileNotFoundError) as exc:
            logger.warning("Control panel analysis failed: %s", exc)
            return {"controls": [], "error": str(exc)}
        return {"controls": [control.model_dump(mode="json") for control in controls]}

    panel = StructuredTool.from_function(
        func=panel_tool,
        name="control_panel_analysis",
        description=(
            "Detect the buttons, dials, switches and displays on the appliance "
            "control panel in the uploaded photo. Returns one normalised bounding "
            "box (0..1) per control, ready to be highlighted on the image."
        ),
    )

    return create_agent(
        _get_openrouter_llm(),
        [manual, overlay, panel],
        system_prompt=system_prompt_for(language),
        middleware=[ModelFallbackMiddleware(*_chat_fallback_models())],
    )