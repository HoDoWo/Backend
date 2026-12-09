"""Off-peak electricity for the Home card (app-kotlin #16)."""

import datetime as dt
from typing import Any

import fastapi
from fastapi import params

import auth
import off_peak

energy_router = fastapi.APIRouter()


@energy_router.get("/api/energy/off-peak", response_model=dict)
def get_off_peak(
    country: str = fastapi.Query(default="ES", min_length=2, max_length=2),
    user: dict = params.Depends(auth.get_current_user),
) -> dict[str, Any]:
    """Current band, next cheap hours, the cheapest 3 hours (Spain: real PVPC prices) and when to run appliances."""
    return off_peak.off_peak(country.upper(), dt.datetime.now(dt.timezone.utc))
