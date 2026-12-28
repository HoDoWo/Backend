"""Firestore access for sponsored performance statistics (#97).

    partner_stats/{hash}   one aggregate row per (partner, day, product, campaign)
                           with the counters of that day: impressions, clicks,
                           add_to_cart and checkout.

Raw events are never stored: ``record`` writes straight into the daily aggregate,
so the partner dashboard reads a month of counters instead of millions of events.
"""

from __future__ import annotations

import hashlib
from typing import Any

import firebase_store
import partner_store

STATS = "partner_stats"


def _db():
    return firebase_store.get_firestore_client()


def _doc_id(partner_id: str, day: str, product_id: str, campaign: str | None) -> str:
    raw = f"{partner_id}|{day}|{product_id}|{campaign or ''}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:40]


def partner_name_map() -> dict[str, str]:
    """Lower-cased partner name -> partner id, to attribute events that only carry a name."""
    return {
        str(doc.get("name") or "").strip().lower(): partner_id
        for partner_id, doc in partner_store.list_partners().items()
        if str(doc.get("name") or "").strip()
    }


def record(rows: list[dict[str, Any]]) -> None:
    """Add each normalised row to its daily aggregate (atomic increments)."""
    db = _db()
    for row in rows:
        counter = row["type"]
        db.collection(STATS).document(
            _doc_id(row["partner_id"], row["date"], row["product_id"], row.get("campaign"))
        ).set(
            {
                "partner_id": row["partner_id"],
                "date": row["date"],
                "product_id": row["product_id"],
                "campaign": row.get("campaign"),
                counter: firebase_store.firestore.Increment(1),
                "updated_at": row.get("timestamp"),
            },
            merge=True,
        )


def read(partner_id: str, start: str, end: str) -> list[dict[str, Any]]:
    """Aggregate rows of one partner between two ISO days, both included.

    One equality filter only (no composite index); the date range is filtered in
    memory, which is cheap for a month of daily counters.
    """
    rows = [
        doc.to_dict() or {}
        for doc in _db().collection(STATS).where("partner_id", "==", partner_id).stream()
    ]
    return [row for row in rows if start <= str(row.get("date") or "") <= end]
