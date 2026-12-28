"""The user's notifications: messages, offers, cart prices, sales, parcels, a tip, the energy advice and a sponsored product."""

from typing import Any

import fastapi
import notifications_service
import request_language
from endpoints import conversations

notifications_router = fastapi.APIRouter(prefix="/api/notifications", tags=["notifications"])


@notifications_router.get("", response_model=dict)
async def list_notifications(
    request: fastapi.Request,
    country: str | None = fastapi.Query(default=None, max_length=2, description="ES or IT: adds the energy advice"),
    q: list[str] = fastapi.Query(default=[], description="The app's last searches (the first 5 are used)"),
) -> dict[str, Any]:
    """Newest first, with how many are unread; needs a signed-in user. Texts in the Accept-Language."""
    language = request_language.request_language(request.headers)
    return notifications_service.list_notifications(
        conversations._user(request), country=(country or "").upper() or None, searches=q[:5], language=language)
