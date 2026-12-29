import datetime
import os
import pathlib
from typing import Any

import ai_quota
import auth
import fastapi
import firebase_store
import langchain_setup
import logging_config
import part_suggestions
import product_recommendations
import reinforcement
import request_helpers
import request_language
import response_formatting
import seller_telemetry
import time_budget
from starlette import datastructures

logger = logging_config.get_logger(__name__)


chat_router = fastapi.APIRouter()

@chat_router.post("/api/chat")
@ai_quota.enforce(ai_quota.CHAT_SCOPE)
async def chat(request: fastapi.Request) -> dict[str, Any]:
    """Run every text and/or image request through the LangChain agent."""
    image: datastructures.UploadFile | None = None
    image_path: str | None = None
    history_raw: Any = None
    appliance_raw: Any = None
    language_raw: Any = None

    content_type = request.headers.get("content-type", "")
    if content_type.startswith("multipart/form-data") or content_type.startswith("application/x-www-form-urlencoded"):
        form = await request.form()
        message = form.get("message") or form.get("text") or ""
        history_raw = form.get("history")
        appliance_raw = form.get("appliance")
        language_raw = form.get("language")
        image = request_helpers.find_uploaded_image(form)
    else:
        body = await request.json()
        message = body.get("message") or body.get("text") or ""
        history_raw = body.get("history")
        appliance_raw = body.get("appliance")
        language_raw = body.get("language")

    if not isinstance(message, str):
        raise fastapi.HTTPException(status_code=422, detail="message must be text")

    # The app language (#237): the "language" field, else Accept-Language, else English.
    language = request_language.request_language(request.headers, language_raw)

    if image is None and not message.strip():
        logger.warning("Rejected chat request without text or image")
        raise fastapi.HTTPException(
            status_code=422,
            detail="provide at least one of image or message",
        )

    if image is not None:
        image_path = await request_helpers.save_uploaded_image(image, "appliance.jpg")

    # Vercel stops the function after 300 s: the slow steps share this budget.
    time_budget.start()
    try:
        prompt = message or "Identify, describe and provide instructions for the appliance in the uploaded image."
        if image_path is not None:
            prompt += f"\nUploaded image path: {image_path}"

        # Rated guides of the same appliance (#40).
        appliance_name = reinforcement.appliance_name_from(appliance_raw)
        prompt = request_helpers.with_appliance(
            reinforcement.add_to_prompt(prompt, appliance_name), appliance_name
        )

        conversation_messages = request_helpers.parse_history(history_raw)
        conversation_messages.append({"role": "user", "content": prompt})

        logger.info("Invoking LangChain agent (has_image=%s, history_len=%d)", image_path is not None, len(conversation_messages) - 1)
        result = langchain_setup.build_agent(image_path, language=language).invoke(
            {"messages": conversation_messages}
        )
        logger.info("LangChain agent completed successfully")
        messages = result["messages"]
        generated_image = langchain_setup.ensure_image_overlay(messages, image_path, message)
        formatted = response_formatting.format_chat_response(messages, image_path, message, generated_image)
        formatted = _persist_generated_manual(request, formatted, image_path=image_path)
        formatted = part_suggestions.attach_to_response(
            formatted, message, "\n".join(m["content"] for m in conversation_messages)
        )
        formatted = attach_product_recommendations(
            request, formatted, message, "\n".join(m["content"] for m in conversation_messages)
        )
        try:
            seller_telemetry.record_ai_event(
                request,
                formatted.get("suggested_part"),
                brand=formatted.get("brand") or part_suggestions.brand_in(message),
                source="chat",
                metadata={
                    "appliance": formatted.get("appliance_name") or reinforcement.appliance_name_from(appliance_raw),
                    "model": formatted.get("model"),
                    "is_manual": bool(formatted.get("is_manual")),
                },
            )
        except Exception as exc:  # noqa: BLE001 - telemetry must not break the answer
            logger.warning("Could not record chat telemetry: %s", exc)
        if request.query_params.get("structured") == "true" or request.headers.get("x-response-format") == "structured":
            return formatted
        return formatted
    except RuntimeError as exc:
        logger.error("LangChain agent failed: %s", exc)
        raise fastapi.HTTPException(status_code=502, detail=str(exc)) from exc
    finally:
        if image_path is not None:
            pathlib.Path(image_path).unlink(missing_ok=True)

def attach_product_recommendations(
    request: fastapi.Request,
    formatted: dict[str, Any],
    message: str,
    context: str = "",
) -> dict[str, Any]:
    """Products of the marketplace for a shopping question; never breaks the answer."""
    try:
        user = auth.get_current_user(request)
    except fastapi.HTTPException:
        user = {}
    uid = str(user.get("uid") or user.get("sub") or "").strip()
    return product_recommendations.attach_to_response(
        formatted, message, user_uid=uid or None, context=context
    )


def _persist_generated_manual(
    request: fastapi.Request,
    formatted: dict[str, Any],
    image_path: str | None = None,
) -> dict[str, Any]:
    """Save a completed guide (and its image) without making AI responses depend on Firestore."""
    if not formatted.get("is_manual"):
        return formatted
    try:
        user = auth.get_current_user(request)
    except fastapi.HTTPException:
        user = {}
    uid = str(user.get("uid") or user.get("sub") or "").strip()
    if not uid:
        logger.error("Cannot persist manual because JWT has no uid or sub claim")
        return formatted

    image_bytes = None
    if image_path and os.path.exists(image_path):
        with open(image_path, "rb") as image_file:
            image_bytes = image_file.read()

    try:
        manual_id = firebase_store.save_manual(uid, formatted, image_bytes=image_bytes)
    except (firebase_store.FirebaseConfigurationError, RuntimeError, ValueError) as exc:
        logger.error("Generated manual could not be saved to Firebase: %s", exc)
        return formatted

    if image_bytes:
        try:
            blob = firebase_store.manual_image_blob(uid, manual_id)
            formatted["image"] = blob.generate_signed_url(
                expiration=datetime.timedelta(days=7), version="v4"
            )
        except Exception as exc:  # noqa: BLE001 - the answer works without this picture.
            logger.error("Manual image URL could not be generated: %s", exc)

    return {**formatted, "manual_id": manual_id}