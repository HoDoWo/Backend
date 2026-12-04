"""Store analytics and telemetry events for official sellers.

The seller dashboard used to infer everything from orders and catalog rows.
This module records the interactions that actually happen in the marketplace so
the dashboard can report real views, sessions and AI diagnostics:

* ``product_view``     - a catalogue product detail was opened.
* ``ai_diagnostic``    - an AI chat/part-suggestion request attributable to a seller.
* ``ai_match``         - that diagnosis resolved to a seller product.
* ``checkout``         - a buyer started a checkout.
* ``return_request``   - an order moved to a return/refund/cancel status.
* ``warranty_escalation`` - an order moved to a warranty/escalation status.
* ``session_start``    - a client explicitly opened a tracked session.
* ``cart_add``         - a buyer added a seller product to the cart.

Events are written to the ``seller_analytics_events`` Firestore collection when
Firestore is configured. An in-process list keeps local development and tests
working without Firebase; the two stores are never merged, so an event is not
counted twice.
"""

from __future__ import annotations

import datetime as dt
import os
import threading
import uuid
from typing import Any

import logging_config

logger = logging_config.get_logger(__name__)

COLLECTION = "seller_analytics_events"
MAX_IN_MEMORY_EVENTS = 20_000

EVENT_TYPES = frozenset(
    {
        "product_view",
        "session_start",
        "ai_diagnostic",
        "ai_match",
        "cart_add",
        "checkout",
        "return_request",
        "warranty_escalation",
    }
)

# Seller companies whose brands are used when an AI diagnosis does not directly
# resolve to one of their catalogue products.
BRAND_COMPANIES: dict[str, str] = {
    "bosch": "bosch-home-appliances",
    "siemens": "bosch-home-appliances",
    "neff": "bosch-home-appliances",
    "balay": "bosch-home-appliances",
    "electrolux": "electrolux-nordic-refurb",
    "aeg": "electrolux-nordic-refurb",
    "zanussi": "electrolux-nordic-refurb",
    "apex": "apex-appliance-spares",
}

_lock = threading.Lock()
_events: list[dict[str, Any]] = []


def reset() -> None:
    """Clear the in-process store (tests and local scripts)."""
    with _lock:
        _events.clear()


def now_ms() -> int:
    return int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)


def _db():
    """Return a Firestore client when Firebase is configured, else ``None``."""
    try:
        if not os.getenv("FIREBASE_PROJECT_ID", "").strip() and not os.getenv(
            "FIREBASE_SERVICE_ACCOUNT_JSON", ""
        ).strip():
            return None
        import firebase_store

        return firebase_store.get_firestore_client()
    except Exception:  # noqa: BLE001 - telemetry must never break a user request
        return None


def _clean(value: Any, limit: int = 200) -> str:
    return str(value or "").strip()[:limit]


def _request_user(request: Any) -> dict[str, Any]:
    user = getattr(getattr(request, "state", None), "user", None)
    return user if isinstance(user, dict) else {}


def _request_uid(request: Any) -> str:
    user = _request_user(request)
    return _clean(user.get("uid") or user.get("sub"))


def session_id_from(request: Any) -> str:
    """A stable session id for this request.

    Clients may send ``X-Session-Id`` (or ``?session_id=``). When they do not,
    a daily session per authenticated user is used: the marketplace app already
    authenticates every product detail and AI request, so this is a real
    visitor session rather than a fabricated counter.
    """
    explicit = ""
    try:
        explicit = _clean(
            request.headers.get("x-session-id")
            or request.query_params.get("session_id"),
            120,
        )
    except Exception:  # noqa: BLE001 - some request doubles have no headers
        explicit = ""
    if explicit:
        return explicit

    uid = _request_uid(request)
    day = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    if uid:
        return f"user:{uid}:{day}"

    host = ""
    try:
        host = _clean(getattr(getattr(request, "client", None), "host", ""), 80)
    except Exception:  # noqa: BLE001
        host = ""
    return f"anonymous:{host or 'unknown'}:{day}"


def _append_memory(event: dict[str, Any]) -> None:
    with _lock:
        _events.append(event)
        if len(_events) > MAX_IN_MEMORY_EVENTS:
            del _events[: len(_events) - MAX_IN_MEMORY_EVENTS]


def _record(event: dict[str, Any]) -> dict[str, Any]:
    _append_memory(event)
    db = _db()
    if db is not None:
        try:
            db.collection(COLLECTION).document(event["id"]).set(event)
        except Exception as exc:  # noqa: BLE001 - the in-memory copy is still usable
            logger.warning("Could not persist analytics event %s: %s", event["id"], exc)
    return event


def record_event(
    *,
    company_id: str,
    event_type: str,
    session_id: str | None = None,
    user_id: str = "",
    product_id: str = "",
    sku: str = "",
    title: str = "",
    category: str = "",
    revenue: float | None = None,
    source: str = "",
    occurred_at: int | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Record one telemetry event. Unknown event types are ignored."""
    company = _clean(company_id, 120).lower()
    kind = _clean(event_type, 40).lower()
    if not company or kind not in EVENT_TYPES:
        return None

    event = {
        "id": f"evt-{uuid.uuid4().hex[:14]}",
        "company_id": company,
        "event_type": kind,
        "session_id": _clean(session_id, 160),
        "user_id": _clean(user_id, 160),
        "product_id": _clean(product_id, 160),
        "sku": _clean(sku, 120),
        "title": _clean(title, 240),
        "category": _clean(category, 160),
        "revenue": round(float(revenue), 2) if revenue is not None else None,
        "source": _clean(source, 40),
        "occurred_at": int(occurred_at) if occurred_at is not None else now_ms(),
        "metadata": metadata or {},
    }
    return _record(event)


def record_product_view(request: Any, product: dict[str, Any]) -> dict[str, Any] | None:
    """A buyer opened a product detail page; attribute it to the product's seller."""
    company_id = (
        product.get("partner_id")
        or product.get("company_id")
        or product.get("seller_id")
        or ""
    )
    if not company_id:
        return None
    return record_event(
        company_id=str(company_id),
        event_type="product_view",
        session_id=session_id_from(request),
        user_id=_request_uid(request),
        product_id=str(product.get("id") or ""),
        sku=str(product.get("sku") or product.get("part_number") or ""),
        title=str(product.get("title") or product.get("name") or ""),
        category=str(product.get("category") or ""),
        source="marketplace",
    )


def company_for(product: dict[str, Any] | None, brand: str | None = None) -> str:
    if product:
        direct = (
            product.get("partner_id")
            or product.get("company_id")
            or product.get("seller_id")
        )
        if direct:
            return str(direct)
    return BRAND_COMPANIES.get(_clean(brand, 80).lower(), "")


def record_ai_event(
    request: Any,
    suggested_part: dict[str, Any] | None,
    *,
    brand: str | None = None,
    source: str = "chat",
    metadata: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Record an AI diagnosis and, when it resolved, the catalogue match.

    Both events are attributed to the seller that owns the matched part, or to
    the company of the appliance brand when the diagnosis did not resolve. That
    gives the seller a real denominator (all AI diagnostics for their brand)
    and a real numerator (diagnostics that ended in one of their SKUs).
    """
    company_id = company_for(suggested_part, brand)
    if not company_id:
        return []

    session = session_id_from(request)
    uid = _request_uid(request)
    events: list[dict[str, Any]] = []

    diagnostic = record_event(
        company_id=company_id,
        event_type="ai_diagnostic",
        session_id=session,
        user_id=uid,
        product_id=str((suggested_part or {}).get("id") or ""),
        sku=str((suggested_part or {}).get("sku") or ""),
        title=str((suggested_part or {}).get("name") or ""),
        category=str((suggested_part or {}).get("category") or ""),
        source=source,
        metadata=metadata or {},
    )
    if diagnostic:
        events.append(diagnostic)

    if suggested_part:
        match = record_event(
            company_id=company_id,
            event_type="ai_match",
            session_id=session,
            user_id=uid,
            product_id=str(suggested_part.get("id") or ""),
            sku=str(suggested_part.get("sku") or ""),
            title=str(suggested_part.get("name") or suggested_part.get("title") or ""),
            category=str(suggested_part.get("category") or ""),
            source=source,
            metadata=metadata or {},
        )
        if match:
            events.append(match)

    return events


def record_order_status(
    *, company_id: str, order_id: str, status: str, previous_status: str = ""
) -> list[dict[str, Any]]:
    """Turn an order status change into return/warranty telemetry."""
    text = _clean(status, 80).lower()
    events: list[dict[str, Any]] = []
    if any(token in text for token in ("return", "refund", "cancel")):
        event = record_event(
            company_id=company_id,
            event_type="return_request",
            source="orders",
            metadata={"order_id": order_id, "status": status, "previous_status": previous_status},
        )
        if event:
            events.append(event)
    if any(token in text for token in ("warrant", "escalat")):
        event = record_event(
            company_id=company_id,
            event_type="warranty_escalation",
            source="orders",
            metadata={"order_id": order_id, "status": status, "previous_status": previous_status},
        )
        if event:
            events.append(event)
    return events


def list_events(company_id: str, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
    """Events of one company inside ``[start_ms, end_ms)``, oldest first."""
    company = _clean(company_id, 120).lower()
    if not company:
        return []

    db = _db()
    if db is not None:
        try:
            found: list[dict[str, Any]] = []
            for snap in db.collection(COLLECTION).where("company_id", "==", company).stream():
                data = snap.to_dict() or {}
                occurred = int(data.get("occurred_at") or 0)
                if start_ms <= occurred < end_ms:
                    found.append({**data, "id": data.get("id") or snap.id})
            found.sort(key=lambda item: int(item.get("occurred_at") or 0))
            return found
        except Exception as exc:  # noqa: BLE001 - fall back to memory
            logger.warning("Could not read analytics events for %s: %s", company, exc)

    with _lock:
        return [
            event
            for event in _events
            if event.get("company_id") == company
            and start_ms <= int(event.get("occurred_at") or 0) < end_ms
        ]
