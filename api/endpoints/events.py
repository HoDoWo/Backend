"""Sponsored impression and click events from the app (Backend#97, app-kotlin #275).

Any signed-in user may report what they saw and opened. The events carry no
personal data, are rate limited per user and go straight into the daily
aggregate that the partner dashboard reads.
"""

from typing import Any

import auth
import config
import fastapi
import firebase_store
import logging_config
import schemas
import sponsored_stats

logger = logging_config.get_logger(__name__)

events_router = fastapi.APIRouter(tags=["events"])


def _run(action, *args):
    try:
        return action(*args)
    except sponsored_stats.SponsoredError as exc:
        raise fastapi.HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except (firebase_store.FirebaseConfigurationError, RuntimeError) as exc:
        logger.error("Sponsored events are unavailable: %s", exc)
        raise fastapi.HTTPException(status_code=503, detail="events are unavailable") from exc


@events_router.post("/api/events", response_model=dict)
@config.events_rate_limit
async def record_events(request: fastapi.Request, req: schemas.SponsoredEventsRequest) -> dict[str, Any]:
    """Store a batch of impressions/clicks; stale items are skipped, malformed payloads refused."""
    # The JWT middleware already rejected anonymous calls; this also makes the
    # dependency explicit for the OpenAPI schema.
    auth.get_current_user(request)
    return _run(sponsored_stats.record_events, [event.model_dump() for event in req.events])
