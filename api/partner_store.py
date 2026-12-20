"""Firestore access for the official partner catalogue and campaigns (#39, #96).

    partners/{partnerId}                      the official vendors
    partner_products/{partnerId}_{sku}        their new products
    campaigns/{campaignId}                    sponsored campaigns of a partner

The ids of products are the same ones the catalogue import (#24, #33) uses, so a
product written through the API and the same SKU in a partner feed are one
document. Only this backend writes these collections (``firestore.rules``).
Campaign budget use is read from the daily ``partner_stats`` aggregates (#97).
"""

from __future__ import annotations

from typing import Any

import firebase_store
from google.api_core import exceptions as google_exceptions

PRODUCTS = "partner_products"
PARTNERS = "partners"
CAMPAIGNS = "campaigns"
PARTNER_STATS = "partner_stats"


def _db():
    return firebase_store.get_firestore_client()


def list_products() -> list[dict[str, Any]]:
    return [{**(doc.to_dict() or {}), "id": doc.id} for doc in _db().collection(PRODUCTS).stream()]


def get_product(product_id: str) -> dict[str, Any] | None:
    snapshot = _db().collection(PRODUCTS).document(product_id).get()
    return {**(snapshot.to_dict() or {}), "id": product_id} if snapshot.exists else None


def create_product(product_id: str, data: dict[str, Any]) -> bool:
    """Write a new product; False when the id (partner + SKU) already exists."""
    try:
        _db().collection(PRODUCTS).document(product_id).create(data)
    except google_exceptions.Conflict:
        return False
    return True


def update_product(product_id: str, fields: dict[str, Any]) -> None:
    _db().collection(PRODUCTS).document(product_id).update(fields)


def list_partners() -> dict[str, dict[str, Any]]:
    return {doc.id: doc.to_dict() or {} for doc in _db().collection(PARTNERS).stream()}


def get_partner(partner_id: str) -> dict[str, Any] | None:
    snapshot = _db().collection(PARTNERS).document(partner_id).get()
    return snapshot.to_dict() or {} if snapshot.exists else None


# ---------- sponsored campaigns (#96) ----------


def list_campaigns(partner_id: str | None = None) -> list[dict[str, Any]]:
    """All campaigns, or only one partner's (one equality filter, no index needed)."""
    collection = _db().collection(CAMPAIGNS)
    if partner_id:
        collection = collection.where("partner_id", "==", partner_id)
    return [{**(doc.to_dict() or {}), "id": doc.id} for doc in collection.stream()]


def get_campaign(campaign_id: str) -> dict[str, Any] | None:
    snapshot = _db().collection(CAMPAIGNS).document(campaign_id).get()
    return {**(snapshot.to_dict() or {}), "id": campaign_id} if snapshot.exists else None


def create_campaign(data: dict[str, Any]) -> str:
    ref = _db().collection(CAMPAIGNS).document()
    ref.set(data)
    return ref.id


def update_campaign(campaign_id: str, fields: dict[str, Any]) -> None:
    _db().collection(CAMPAIGNS).document(campaign_id).update(fields)


def today_clicks(day: str) -> dict[str, int]:
    """Clicks per campaign id from the sponsored daily aggregates of one UTC day."""
    query = _db().collection(PARTNER_STATS).where("date", "==", day)
    totals: dict[str, int] = {}
    for snapshot in query.stream():
        row = snapshot.to_dict() or {}
        campaign = str(row.get("campaign") or "").strip()
        if not campaign:
            continue
        clicks = int(row.get("click") or 0)
        if clicks:
            totals[campaign] = totals.get(campaign, 0) + clicks
    return totals
