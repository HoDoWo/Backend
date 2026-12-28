"""Partner dashboard: impressions, clicks, CTR, leads and top products (Backend#97).

Only a partner account reads numbers, and only its own: the partner id always
comes from the signed-in token, never from the query string. The same data is
available as JSON and as a CSV download.
"""

from typing import Annotated, Any

import auth
import fastapi
import firebase_store
import logging_config
import roles
import sponsored_stats

logger = logging_config.get_logger(__name__)

partner_stats_router = fastapi.APIRouter(prefix="/api/partner/stats", tags=["partner-stats"])

FromDay = Annotated[str | None, fastapi.Query(alias="from", pattern=r"^\d{4}-\d{2}-\d{2}$")]
ToDay = Annotated[str | None, fastapi.Query(alias="to", pattern=r"^\d{4}-\d{2}-\d{2}$")]


def _partner_id(request: fastapi.Request) -> str:
    partner_id = roles.partner_id_of(auth.get_current_user(request))
    if not partner_id:
        raise fastapi.HTTPException(status_code=403, detail="partner access required")
    return partner_id


def _run(action, *args):
    try:
        return action(*args)
    except sponsored_stats.SponsoredError as exc:
        raise fastapi.HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except (firebase_store.FirebaseConfigurationError, RuntimeError) as exc:
        logger.error("Sponsored statistics are unavailable: %s", exc)
        raise fastapi.HTTPException(status_code=503, detail="statistics are unavailable") from exc


@partner_stats_router.get("", response_model=dict)
def get_stats(request: fastapi.Request, from_day: FromDay = None, to_day: ToDay = None) -> dict[str, Any]:
    """Totals, top products and campaigns of the signed-in partner."""
    return _run(sponsored_stats.partner_stats, _partner_id(request), from_day, to_day)


@partner_stats_router.get(".csv")
def get_stats_csv(request: fastapi.Request, from_day: FromDay = None, to_day: ToDay = None) -> fastapi.Response:
    """The same numbers, one row per product, for a spreadsheet."""
    partner_id = _partner_id(request)
    content = _run(sponsored_stats.partner_stats_csv, partner_id, from_day, to_day)
    return fastapi.Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="partner-stats-{partner_id}.csv"'},
    )
