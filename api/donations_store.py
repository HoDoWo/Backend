"""Firestore access for donations (app-kotlin #20).

    donations/{donation_id}   one one-off support payment:
                              uid, amount_cents, currency, status, payment_intent_id,
                              created_at, paid_at.

Donations are deliberately kept apart from ``orders``: they are not sales and
must never show up in the marketplace or in a seller's numbers.
"""

from __future__ import annotations

from typing import Any

import firebase_store

DONATIONS = "donations"


def _db():
    return firebase_store.get_firestore_client()


def save_donation(donation: dict[str, Any]) -> None:
    _db().collection(DONATIONS).document(donation["donation_id"]).set(donation)


def get_donation(donation_id: str) -> dict[str, Any] | None:
    snapshot = _db().collection(DONATIONS).document(donation_id).get()
    return {**(snapshot.to_dict() or {}), "donation_id": donation_id} if snapshot.exists else None


def update_donation(donation_id: str, fields: dict[str, Any]) -> None:
    _db().collection(DONATIONS).document(donation_id).update(fields)


def list_donations(uid: str) -> list[dict[str, Any]]:
    # One equality filter: no composite index; sorted in memory.
    rows = [
        {"donation_id": doc.id, **doc.to_dict()}
        for doc in _db().collection(DONATIONS).where("uid", "==", uid).stream()
    ]
    rows.sort(key=lambda row: row.get("created_at") or 0, reverse=True)
    return rows
