"""Appliance efficiency card data (app-kotlin #22)."""

from typing import Any

import appliance_efficiency
import auth
import fastapi
import firebase_store
import logging_config

logger = logging_config.get_logger(__name__)

appliances_router = fastapi.APIRouter(prefix="/api/appliances", tags=["appliances"])


def _run(action, *args):
    try:
        return action(*args)
    except appliance_efficiency.EfficiencyError as exc:
        raise fastapi.HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except (firebase_store.FirebaseConfigurationError, RuntimeError) as exc:
        logger.error("Appliance efficiency is unavailable: %s", exc)
        raise fastapi.HTTPException(status_code=503, detail="efficiency data is unavailable") from exc


@appliances_router.get("/efficiency", response_model=dict)
def get_efficiency(
    request: fastapi.Request,
    brand: str = fastapi.Query(min_length=1, max_length=80),
    model: str = fastapi.Query(min_length=1, max_length=120),
    category: str | None = fastapi.Query(default=None, max_length=60),
    price_per_kwh: float | None = fastapi.Query(default=None, ge=0, le=10),
) -> dict[str, Any]:
    """Energy class, yearly consumption and running cost of one model.

    ``found: false`` (with no invented numbers) when the model is not in the
    curated data. ``price_per_kwh`` lets the app use the user's own tariff.
    """
    auth.get_current_user(request)
    return _run(appliance_efficiency.lookup, brand, model, category, price_per_kwh)
