"""Support HoDoWo with a one-off donation (app-kotlin #20)."""

from typing import Any

import auth
import config
import donations_service
import fastapi
import firebase_store
import logging_config
import schemas

logger = logging_config.get_logger(__name__)

donations_router = fastapi.APIRouter(prefix="/api/donations", tags=["donations"])

_UNAVAILABLE = (firebase_store.FirebaseConfigurationError, config.ConfigurationError)


def _uid(request: fastapi.Request) -> str:
    user = auth.get_current_user(request)
    uid = str(user.get("uid") or user.get("sub") or "").strip()
    if not uid:
        raise fastapi.HTTPException(status_code=401, detail="authenticated user id is missing")
    return uid


def _run(action, *args):
    try:
        return action(*args)
    except donations_service.DonationError as exc:
        raise fastapi.HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except _UNAVAILABLE as exc:
        logger.error("Donations are misconfigured: %s", exc)
        raise fastapi.HTTPException(status_code=503, detail="donations are unavailable") from exc


@donations_router.post("", response_model=dict, status_code=201)
async def create_donation(request: fastapi.Request, req: schemas.DonationRequest) -> dict[str, Any]:
    """Start a donation: returns the PaymentIntent secret for the app's PaymentSheet."""
    return _run(donations_service.create_donation, _uid(request), req.amount_cents)


@donations_router.get("", response_model=dict)
async def list_donations(request: fastapi.Request) -> dict[str, Any]:
    """The user's own donations, newest first (never marketplace orders)."""
    return {"donations": _run(donations_service.list_donations, _uid(request))}
