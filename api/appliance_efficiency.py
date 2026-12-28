"""Appliance efficiency and running cost (app-kotlin #22).

The numbers come from a curated ``appliance_efficiency`` collection (EU energy
label data, imported with ``scripts/import_appliance_efficiency.py``). A model
that is not in the collection reports ``found: false``; nothing is inferred, so
the app can show a clear "no data for this model" state instead of fake numbers.
"""

from __future__ import annotations

import hashlib
import os
import time
from typing import Any

import firebase_store

COLLECTION = "appliance_efficiency"
CACHE_TTL_MS = 60 * 60 * 1000
DEFAULT_PRICE_EUR_PER_KWH = 0.15

# EU energy classes, best first. New labels use A-G; the older A+/A++/A+++
# still appear on appliances sold before 2021.
CLASS_ORDER = ("A+++", "A++", "A+", "A", "B", "C", "D", "E", "F", "G")


class EfficiencyError(Exception):
    """Lookup refused; carries the HTTP status and a client-safe detail."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _normalize(value: Any) -> str:
    return " ".join(str(value or "").strip().lower().split())


def doc_id(brand: str, model: str) -> str:
    """Stable id of a model, so an import never duplicates a label."""
    return hashlib.sha256(f"{_normalize(brand)}|{_normalize(model)}".encode("utf-8")).hexdigest()[:40]


def class_rank(energy_class: str | None) -> int:
    """Lower is better; unknown classes sort last."""
    normalized = str(energy_class or "").strip().upper()
    return CLASS_ORDER.index(normalized) if normalized in CLASS_ORDER else len(CLASS_ORDER)


def default_price_per_kwh() -> float:
    raw = os.getenv("ENERGY_PRICE_EUR_PER_KWH", "").strip()
    try:
        return max(float(raw), 0.0) if raw else DEFAULT_PRICE_EUR_PER_KWH
    except ValueError:
        return DEFAULT_PRICE_EUR_PER_KWH


class FirestoreEfficiencyStore:
    """Firestore reads with a small TTL cache, so a profile screen does not hit the DB."""

    def __init__(self) -> None:
        self._cache: dict[str, tuple[int, Any]] = {}

    def _db(self):
        return firebase_store.get_firestore_client()

    def clear_cache(self) -> None:
        self._cache.clear()

    def get(self, brand: str, model: str) -> dict[str, Any] | None:
        key = f"model:{doc_id(brand, model)}"
        cached = self._cache.get(key)
        now = int(time.time() * 1000)
        if cached and now - cached[0] < CACHE_TTL_MS:
            return cached[1]
        snapshot = self._db().collection(COLLECTION).document(doc_id(brand, model)).get()
        data = snapshot.to_dict() if snapshot.exists else None
        doc = (
            {**data, "brand": data.get("brand") or brand, "model": data.get("model") or model}
            if isinstance(data, dict)
            else None
        )
        self._cache[key] = (now, doc)
        return doc

    def list_category(self, category: str) -> list[dict[str, Any]]:
        key = f"category:{_normalize(category)}"
        cached = self._cache.get(key)
        now = int(time.time() * 1000)
        if cached and now - cached[0] < CACHE_TTL_MS:
            return cached[1]
        rows = [
            doc.to_dict() or {}
            for doc in self._db().collection(COLLECTION).where("category", "==", _normalize(category)).stream()
        ]
        self._cache[key] = (now, rows)
        return rows


_store = FirestoreEfficiencyStore()


def get_store() -> FirestoreEfficiencyStore:
    """Return the persistence backend (replaced by a fake in the tests)."""
    return _store


def _public(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "brand": doc.get("brand"),
        "model": doc.get("model"),
        "category": doc.get("category"),
        "energy_class": doc.get("energy_class"),
        "annual_kwh": doc.get("annual_kwh"),
        "water_l": doc.get("water_l"),
        "noise_db": doc.get("noise_db"),
        "source": doc.get("source"),
    }


def lookup(
    brand: str,
    model: str,
    category: str | None = None,
    price_per_kwh: float | None = None,
) -> dict[str, Any]:
    """Efficiency data of one model, the best class of its category and the yearly cost."""
    brand, model = str(brand or "").strip(), str(model or "").strip()
    if not brand or not model:
        raise EfficiencyError(422, "brand and model are required")

    price = default_price_per_kwh() if price_per_kwh is None else float(price_per_kwh)
    if price < 0:
        raise EfficiencyError(422, "price_per_kwh must not be negative")

    store = get_store()
    doc = store.get(brand, model)
    if not doc:
        return {
            "found": False,
            "brand": brand,
            "model": model,
            "category": category,
            "best_class": None,
            "price_per_kwh": price,
            "currency": "EUR",
        }

    data = _public(doc)
    resolved_category = data.get("category") or category
    best_class = None
    if resolved_category:
        siblings = store.list_category(resolved_category)
        classes = [row.get("energy_class") for row in siblings if row.get("energy_class")]
        if classes:
            best_class = min(classes, key=class_rank)

    annual_kwh = data.get("annual_kwh")
    estimated = round(float(annual_kwh) * price, 2) if annual_kwh is not None else None

    return {
        "found": True,
        **data,
        "category": resolved_category,
        "best_class": best_class,
        "price_per_kwh": price,
        "estimated_yearly_cost": estimated,
        "currency": "EUR",
    }
