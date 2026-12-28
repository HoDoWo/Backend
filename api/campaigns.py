"""Sponsored campaigns API (#96).

A partner runs sponsored placements through ``campaigns`` documents instead of
the static ``sponsored`` flag on a product:

* a campaign belongs to one partner and lists its products;
* it runs between ``start_date`` and ``end_date`` (inclusive ISO days, UTC);
* it is only active while its status is ``active``, today is inside its dates
  and it still has daily budget left;
* clicks on a sponsored placement are billed at ``cost_per_click_cents``
  (default 50) against ``daily_budget_cents``; the clicks come from the daily
  ``partner_stats`` aggregates of #97.

A product referenced by a campaign follows that campaign (paused, expired or
out of budget means not sponsored). Products without any campaign keep using
the static ``sponsored`` flag, so seeded catalogue data and the existing admin
flow keep working without a migration.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any, Iterable

import partner_store
import roles

STATUSES = ("draft", "active", "paused", "ended")
DRAFT, ACTIVE, PAUSED, ENDED = STATUSES
DEFAULT_COST_PER_CLICK_CENTS = 50
MAX_PRODUCTS = 100

EDITABLE_FIELDS = (
    "name",
    "products",
    "start_date",
    "end_date",
    "daily_budget_cents",
    "cost_per_click_cents",
    "status",
)

_PRODUCT_ID = re.compile(r"^[A-Za-z0-9._-]+$")


class CampaignError(Exception):
    """Request refused; carries the HTTP status and a client-safe detail."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def get_store():
    """Return the persistence backend (replaced by a fake in the tests)."""
    return partner_store


def now_ms() -> int:
    return int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)


def _today(now: int | None = None) -> dt.date:
    moment = now_ms() if now is None else int(now)
    return dt.datetime.fromtimestamp(moment / 1000, tz=dt.timezone.utc).date()


def _as_date(value: Any, field: str) -> dt.date:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise CampaignError(422, f"{field} must be a date in YYYY-MM-DD format") from None


def _as_int(value: Any, field: str, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise CampaignError(422, f"{field} must be an integer") from None
    if isinstance(value, bool) or number < minimum or number > maximum:
        raise CampaignError(422, f"{field} must be between {minimum} and {maximum}")
    return number


def _clean_name(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) > 120:
        raise CampaignError(422, "name may not exceed 120 characters")
    return text


def _clean_status(value: Any) -> str:
    status = str(value or "").strip()
    if status not in STATUSES:
        raise CampaignError(422, f"status must be one of: {', '.join(STATUSES)}")
    return status


def _clean_products(store, partner_id: str, raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)) or not raw:
        raise CampaignError(422, "products must contain at least one product")
    if len(raw) > MAX_PRODUCTS:
        raise CampaignError(422, f"a campaign may include at most {MAX_PRODUCTS} products")
    products: list[str] = []
    for value in raw:
        product_id = str(value or "").strip()
        if not product_id or len(product_id) > 130 or not _PRODUCT_ID.match(product_id):
            raise CampaignError(422, f"invalid product id {product_id!r}")
        if product_id in products:
            continue
        product = store.get_product(product_id)
        if product is None or product.get("partner_id") != partner_id:
            raise CampaignError(422, f"product {product_id} does not belong to this partner")
        products.append(product_id)
    return products


def _partner_allowed(partner: dict[str, Any] | None) -> bool:
    if partner is None:
        return False
    status = str(partner.get("status") or "").strip().lower()
    if status and status != "approved":
        return False
    return bool(partner.get("active", True))


def _active_partner(store, partner_id: str) -> dict[str, Any]:
    partner = store.get_partner(partner_id)
    if partner is None:
        raise CampaignError(404, "partner not found")
    status = str(partner.get("status") or "").strip().lower()
    if status and status != "approved":
        raise CampaignError(403, f"partner is {status} and cannot change campaigns")
    if not partner.get("active", True):
        raise CampaignError(403, "this partner is not active")
    return partner


def _manages(user: dict[str, Any], partner_id: str | None) -> bool:
    return roles.is_admin(user) or (
        partner_id is not None and roles.partner_id_of(user) == partner_id
    )


def _writer_partner(user: dict[str, Any], requested: str | None) -> str:
    if roles.is_admin(user):
        if not requested:
            raise CampaignError(422, "an admin must say which partner_id the campaign belongs to")
        return requested
    own = roles.partner_id_of(user)
    if own is None:
        raise CampaignError(403, "only partners can manage campaigns")
    if not roles.can_write_partner(user):
        raise CampaignError(403, "partner viewers have read-only access")
    if requested and requested != own:
        raise CampaignError(403, "a partner can only manage its own campaigns")
    return own


def _reader_partner(user: dict[str, Any], requested: str | None) -> str | None:
    if roles.is_admin(user):
        return requested
    own = roles.partner_id_of(user)
    if own is None:
        raise CampaignError(403, "partner access required")
    if requested and requested != own:
        raise CampaignError(403, "a partner can only see its own campaigns")
    return own


def _budget(campaign: dict[str, Any], clicks: int) -> tuple[int, int, int]:
    budget = max(int(campaign.get("daily_budget_cents") or 0), 0)
    cost = int(campaign.get("cost_per_click_cents") or DEFAULT_COST_PER_CLICK_CENTS)
    spent = max(int(clicks or 0), 0) * max(cost, 1)
    return budget, spent, max(budget - spent, 0)


def _effective_status(campaign: dict[str, Any], today: dt.date) -> str:
    stored = str(campaign.get("status") or DRAFT)
    if stored in (ACTIVE, PAUSED) and today > _as_date(campaign.get("end_date"), "end_date"):
        return ENDED
    return stored


def _is_active(campaign: dict[str, Any], today: dt.date, clicks: int) -> bool:
    if _effective_status(campaign, today) != ACTIVE:
        return False
    start = _as_date(campaign.get("start_date"), "start_date")
    end = _as_date(campaign.get("end_date"), "end_date")
    if not start <= today <= end:
        return False
    _, _, remaining = _budget(campaign, clicks)
    return remaining > 0


def _public(campaign: dict[str, Any], today: dt.date, clicks: int = 0) -> dict[str, Any]:
    _, spent, remaining = _budget(campaign, clicks)
    return {
        "id": campaign.get("id"),
        "partner_id": campaign.get("partner_id"),
        "partner_name": campaign.get("partner_name") or campaign.get("partner_id"),
        "name": campaign.get("name") or "",
        "products": list(campaign.get("products") or []),
        "start_date": str(campaign.get("start_date") or ""),
        "end_date": str(campaign.get("end_date") or ""),
        "daily_budget_cents": int(campaign.get("daily_budget_cents") or 0),
        "cost_per_click_cents": int(
            campaign.get("cost_per_click_cents") or DEFAULT_COST_PER_CLICK_CENTS
        ),
        "status": _effective_status(campaign, today),
        "active": _is_active(campaign, today, clicks),
        "clicks_today": int(clicks or 0),
        "spent_today_cents": spent,
        "budget_remaining_cents": remaining,
        "created_at": campaign.get("created_at"),
        "updated_at": campaign.get("updated_at"),
    }


def _created_key(campaign: dict[str, Any]) -> tuple[int, str]:
    try:
        created = int(campaign.get("created_at") or 0)
    except (TypeError, ValueError):
        created = 0
    return created, str(campaign.get("id") or "")


# ---------- partner endpoints ----------


def list_campaigns(user: dict[str, Any], partner: str | None = None,
                   status: str | None = None) -> dict[str, Any]:
    """Campaigns the caller may see: own for partners (all for admins), newest first."""
    target = _reader_partner(user, partner)
    if status is not None and status not in STATUSES:
        raise CampaignError(422, f"status must be one of: {', '.join(STATUSES)}")
    store = get_store()
    campaigns = store.list_campaigns(target)
    today = _today()
    clicks = store.today_clicks(today.isoformat()) if campaigns else {}
    rows = [_public(campaign, today, clicks.get(campaign["id"], 0)) for campaign in campaigns]
    if status is not None:
        rows = [row for row in rows if row["status"] == status]
    rows.sort(key=lambda row: (-(int(row.get("created_at") or 0)), str(row.get("id") or "")))
    return {"items": rows}


def get_campaign(user: dict[str, Any], campaign_id: str) -> dict[str, Any]:
    store = get_store()
    campaign = store.get_campaign(campaign_id)
    if campaign is None:
        raise CampaignError(404, "campaign not found")
    if not _manages(user, campaign.get("partner_id")):
        raise CampaignError(403, "a partner can only see its own campaigns")
    today = _today()
    clicks = store.today_clicks(today.isoformat()).get(campaign_id, 0)
    return _public(campaign, today, clicks)


def create_campaign(user: dict[str, Any], uid: str, payload: dict[str, Any]) -> dict[str, Any]:
    partner_id = _writer_partner(user, payload.get("partner_id"))
    store = get_store()
    partner = _active_partner(store, partner_id)
    name = _clean_name(payload.get("name"))
    products = _clean_products(store, partner_id, payload.get("products"))
    start = _as_date(payload.get("start_date"), "start_date")
    end = _as_date(payload.get("end_date"), "end_date")
    if start > end:
        raise CampaignError(422, "start_date must be on or before end_date")
    budget = _as_int(payload.get("daily_budget_cents"), "daily_budget_cents", 0, 100_000_000)
    cost = _as_int(
        payload.get("cost_per_click_cents", DEFAULT_COST_PER_CLICK_CENTS),
        "cost_per_click_cents", 1, 100_000,
    )
    status = _clean_status(payload.get("status", DRAFT))
    now = now_ms()
    data = {
        "partner_id": partner_id,
        "partner_name": partner.get("name") or partner_id,
        "name": name,
        "products": products,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "daily_budget_cents": budget,
        "cost_per_click_cents": cost,
        "status": status,
        "created_by": uid,
        "created_at": now,
        "updated_at": now,
    }
    campaign_id = store.create_campaign(data)
    return _public({**data, "id": campaign_id}, _today(now), 0)


def update_campaign(user: dict[str, Any], uid: str, campaign_id: str,
                    changes: dict[str, Any]) -> dict[str, Any]:
    store = get_store()
    campaign = store.get_campaign(campaign_id)
    if campaign is None:
        raise CampaignError(404, "campaign not found")
    if not _manages(user, campaign.get("partner_id")):
        raise CampaignError(403, "a partner can only manage its own campaigns")
    if not roles.can_write_partner(user):
        raise CampaignError(403, "partner viewers have read-only access")
    partner = _active_partner(store, str(campaign.get("partner_id") or ""))
    if str(campaign.get("status") or DRAFT) == ENDED:
        raise CampaignError(409, "an ended campaign cannot be changed")

    changes = {key: value for key, value in changes.items() if key in EDITABLE_FIELDS}
    for key, value in changes.items():
        if value is None:
            raise CampaignError(422, f"{key} cannot be null")
    if not changes:
        raise CampaignError(422, "nothing to change")

    fields: dict[str, Any] = {"partner_name": partner.get("name") or campaign.get("partner_id")}
    if "name" in changes:
        fields["name"] = _clean_name(changes["name"])
    if "products" in changes:
        fields["products"] = _clean_products(
            store, str(campaign.get("partner_id") or ""), changes["products"]
        )
    start = _as_date(changes.get("start_date", campaign.get("start_date")), "start_date")
    end = _as_date(changes.get("end_date", campaign.get("end_date")), "end_date")
    if start > end:
        raise CampaignError(422, "start_date must be on or before end_date")
    if "start_date" in changes:
        fields["start_date"] = start.isoformat()
    if "end_date" in changes:
        fields["end_date"] = end.isoformat()
    if "daily_budget_cents" in changes:
        fields["daily_budget_cents"] = _as_int(
            changes["daily_budget_cents"], "daily_budget_cents", 0, 100_000_000
        )
    if "cost_per_click_cents" in changes:
        fields["cost_per_click_cents"] = _as_int(
            changes["cost_per_click_cents"], "cost_per_click_cents", 1, 100_000
        )
    if "status" in changes:
        fields["status"] = _clean_status(changes["status"])
    fields["updated_by"] = uid
    fields["updated_at"] = now_ms()

    store.update_campaign(campaign_id, fields)
    merged = {**campaign, **fields}
    today = _today()
    clicks = store.today_clicks(today.isoformat()).get(campaign_id, 0)
    return _public(merged, today, clicks)


def pause_campaign(user: dict[str, Any], uid: str, campaign_id: str) -> dict[str, Any]:
    store = get_store()
    campaign = store.get_campaign(campaign_id)
    if campaign is None:
        raise CampaignError(404, "campaign not found")
    if not _manages(user, campaign.get("partner_id")):
        raise CampaignError(403, "a partner can only manage its own campaigns")
    if not roles.can_write_partner(user):
        raise CampaignError(403, "partner viewers have read-only access")
    _active_partner(store, str(campaign.get("partner_id") or ""))
    today = _today()
    effective = _effective_status(campaign, today)
    if effective == ENDED:
        raise CampaignError(409, "an ended campaign cannot be paused")
    if effective == PAUSED:
        clicks = store.today_clicks(today.isoformat()).get(campaign_id, 0)
        return _public(campaign, today, clicks)
    if effective != ACTIVE:
        raise CampaignError(409, "only an active campaign can be paused")
    fields = {"status": PAUSED, "updated_by": uid, "updated_at": now_ms()}
    store.update_campaign(campaign_id, fields)
    merged = {**campaign, **fields}
    clicks = store.today_clicks(today.isoformat()).get(campaign_id, 0)
    return _public(merged, today, clicks)


# ---------- resolution used by search, catalogue and notifications ----------


def sponsorship_for(product_ids: Iterable[str] | None = None, store=None,
                    now: int | None = None) -> dict[str, str | None]:
    """Product id -> active campaign id (or None) for every product covered by a campaign.

    Only products present in the returned mapping are governed by campaigns;
    a None value means a campaign references the product but none is active
    right now (paused, draft, ended, out of dates or out of budget). Products
    absent from the mapping keep their static ``sponsored`` flag.
    """
    store = get_store() if store is None else store
    campaigns = store.list_campaigns()
    if not campaigns:
        return {}
    today = _today(now)
    day = today.isoformat()
    wanted = {str(value) for value in product_ids} if product_ids is not None else None

    covered: dict[str, str | None] = {}
    candidates: list[tuple[dict[str, Any], list[str]]] = []
    for campaign in campaigns:
        products = [str(value) for value in (campaign.get("products") or []) if value]
        chosen = [pid for pid in products if wanted is None or pid in wanted]
        if not chosen:
            continue
        for product_id in chosen:
            covered.setdefault(product_id, None)
        stored = str(campaign.get("status") or DRAFT)
        if stored != ACTIVE:
            continue
        try:
            start = _as_date(campaign.get("start_date"), "start_date")
            end = _as_date(campaign.get("end_date"), "end_date")
        except CampaignError:
            continue
        if start <= today <= end:
            candidates.append((campaign, chosen))

    if not candidates:
        return covered

    partners = store.list_partners() if hasattr(store, "list_partners") else None
    clicks = store.today_clicks(day)
    for campaign, chosen in sorted(candidates, key=lambda pair: _created_key(pair[0])):
        partner_id = str(campaign.get("partner_id") or "")
        if partners is not None and not _partner_allowed(partners.get(partner_id)):
            continue
        budget, _, remaining = _budget(campaign, clicks.get(str(campaign.get("id") or ""), 0))
        if budget <= 0 or remaining <= 0:
            continue
        for product_id in chosen:
            if covered.get(product_id) is None:
                covered[product_id] = str(campaign.get("id") or "")
    return covered


def apply_sponsorship(products: list[dict[str, Any]], store=None,
                      now: int | None = None) -> list[dict[str, Any]]:
    """Set ``sponsored`` and ``campaign`` on product dictionaries in place."""
    ids = [str(product.get("id")) for product in products if product.get("id") is not None]
    sponsors = sponsorship_for(ids, store=store, now=now) if ids else {}
    for product in products:
        product_id = str(product.get("id"))
        if product_id in sponsors:
            campaign_id = sponsors[product_id]
            product["sponsored"] = campaign_id is not None
            product["campaign"] = campaign_id
        else:
            product["sponsored"] = bool(product.get("sponsored", False))
            product["campaign"] = None
    return products
