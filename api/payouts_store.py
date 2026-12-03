"""Firestore access for seller payouts (test mode).

    payout_methods/{uid}   the IBAN a seller is paid on: holder, iban, status, verified_at
    payouts/{id}           a withdrawal: uid, amount_cents, iban_last4, status, created_at
"""

from __future__ import annotations

from typing import Any

import firebase_store

METHODS = "payout_methods"
PAYOUTS = "payouts"


def _db():
    return firebase_store.get_firestore_client()


def get_method(uid: str) -> dict[str, Any] | None:
    snapshot = _db().collection(METHODS).document(uid).get()
    return (snapshot.to_dict() or {}) if snapshot.exists else None


def save_method(uid: str, method: dict[str, Any]) -> None:
    _db().collection(METHODS).document(uid).set(method)


def delete_method(uid: str) -> None:
    _db().collection(METHODS).document(uid).delete()


def list_payouts(uid: str) -> list[dict[str, Any]]:
    # One equality filter: no composite index; sorted in memory.
    rows = [{"payout_id": doc.id, **doc.to_dict()} for doc in _db().collection(PAYOUTS).where("uid", "==", uid).stream()]
    rows.sort(key=lambda row: row.get("created_at") or 0, reverse=True)
    return rows


def add_payout(payout_id: str, payout: dict[str, Any]) -> None:
    _db().collection(PAYOUTS).document(payout_id).set(payout)
