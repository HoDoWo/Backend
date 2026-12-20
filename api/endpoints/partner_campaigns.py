"""Sponsored campaign endpoints for the partner dashboard (#96).

Partners manage only their own campaigns; admins may manage any partner's by
sending ``partner_id`` when creating. A partner viewer can list and read but
writes are refused, and a partner whose status is pending or suspended cannot
write either (the role/status model of #94).
"""

from typing import Annotated, Any, Literal, Optional

import auth
import campaigns
import config
import fastapi
import firebase_store
import logging_config
import schemas

logger = logging_config.get_logger(__name__)

partner_campaigns_router = fastapi.APIRouter(
    prefix="/api/partner/campaigns", tags=["partner campaigns"]
)

CampaignId = Annotated[
    str, fastapi.Path(min_length=1, max_length=130, pattern=r"^[A-Za-z0-9._-]+$")
]
Filter = Annotated[Optional[str], fastapi.Query(max_length=80)]
StatusFilter = Annotated[
    Optional[Literal["draft", "active", "paused", "ended"]], fastapi.Query()
]

_UNAVAILABLE = (
    firebase_store.FirebaseConfigurationError,
    config.ConfigurationError,
    RuntimeError,
)


def _uid(request: fastapi.Request) -> str:
    user = auth.get_current_user(request)
    uid = str(user.get("uid") or user.get("sub") or "").strip()
    if not uid:
        raise fastapi.HTTPException(status_code=401, detail="authenticated user id is missing")
    return uid


def _run(action, *args, **kwargs):
    try:
        return action(*args, **kwargs)
    except campaigns.CampaignError as exc:
        raise fastapi.HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except _UNAVAILABLE as exc:
        logger.error("Sponsored campaigns are unavailable: %s", exc)
        raise fastapi.HTTPException(status_code=503, detail="campaigns are unavailable") from exc


@partner_campaigns_router.get("", response_model=dict)
async def list_campaigns(
    request: fastapi.Request,
    partner: Filter = None,
    status: StatusFilter = None,
) -> dict[str, Any]:
    """Campaigns of the signed-in partner, newest first."""
    user = auth.get_current_user(request)
    return _run(campaigns.list_campaigns, user, partner, status)


@partner_campaigns_router.get("/{campaign_id}", response_model=dict)
async def get_campaign(request: fastapi.Request, campaign_id: CampaignId) -> dict[str, Any]:
    """One campaign of the signed-in partner."""
    user = auth.get_current_user(request)
    return _run(campaigns.get_campaign, user, campaign_id)


@partner_campaigns_router.post("", response_model=dict, status_code=201)
async def create_campaign(
    request: fastapi.Request, req: schemas.CampaignCreateRequest
) -> dict[str, Any]:
    """Create a campaign; it ranks products while active, in date and with budget left."""
    uid = _uid(request)
    user = auth.get_current_user(request)
    return _run(campaigns.create_campaign, user, uid, req.model_dump(mode="json"))


@partner_campaigns_router.patch("/{campaign_id}", response_model=dict)
async def update_campaign(
    request: fastapi.Request, req: schemas.CampaignUpdateRequest, campaign_id: CampaignId
) -> dict[str, Any]:
    """Edit a campaign's dates, budget, products, name or status."""
    uid = _uid(request)
    user = auth.get_current_user(request)
    payload = req.model_dump(mode="json", exclude_unset=True)
    return _run(campaigns.update_campaign, user, uid, campaign_id, payload)


@partner_campaigns_router.post("/{campaign_id}/pause", response_model=dict)
async def pause_campaign(request: fastapi.Request, campaign_id: CampaignId) -> dict[str, Any]:
    """Pause an active campaign; it stops affecting ranking immediately."""
    uid = _uid(request)
    user = auth.get_current_user(request)
    return _run(campaigns.pause_campaign, user, uid, campaign_id)
