"""Collection code of an order: a 6-digit code and a QR only the buyer sees (test mode).

Like a parcel locker or a Vinted pickup point, the parcel is given only to
whoever shows the code:

* **Pickup point or locker** (HoDo Point, HoDo Locker): when the parcel is
  ``ready_for_pickup`` the buyer's order shows the code and its QR. The point
  scans it (``POST /api/marketplace/shipping/collect``, a test terminal) and only
  then the parcel is ``delivered``: the seller's money becomes available after a
  real collection, not after a timer.
* **Local pickup** (hand over in person): the buyer shows the code from the
  payment on; the seller must type it (or scan the QR) to mark the item as
  handed over, so a seller cannot release the money without meeting the buyer.

The code is random, stored in the order (the Firestore rules let only the buyer
read it) and never in the seller's view. Five wrong codes lock it for 15 minutes.
"""

from __future__ import annotations

import secrets
from typing import Any

import checkout_service
import shipping

CODE_DIGITS = 6
MAX_ATTEMPTS = 5
LOCK_MS = 15 * 60 * 1000
QR_PREFIX = "HODOWO-PICKUP"
LOCAL_PICKUP = "pickup"


def new_code() -> str:
    return str(secrets.randbelow(10**CODE_DIGITS)).zfill(CODE_DIGITS)


def _mock_point_shipment(order: dict[str, Any]) -> bool:
    """A parcel left at a test pickup point or locker (a real carrier uses its own code)."""
    shipment = order.get("shipment") or {}
    return shipment.get("service") in (shipping.PICKUP_POINT, shipping.LOCKER) and not shipment.get("provider")


def needs_code(order: dict[str, Any]) -> bool:
    return order.get("shipping_method") == LOCAL_PICKUP or _mock_point_shipment(order)


def ensure(order: dict[str, Any]) -> str | None:
    """The order's code, created and saved the first time (orders paid before codes existed)."""
    if not needs_code(order):
        return None
    if not order.get("pickup_code"):
        order["pickup_code"] = new_code()
        checkout_service.get_store().update_order(order["order_id"], {"pickup_code": order["pickup_code"]})
    return order["pickup_code"]


def qr_payload(order_id: str, code: str) -> str:
    return f"{QR_PREFIX}:{order_id}:{code}"


def buyer_view(order: dict[str, Any], public: dict[str, Any]) -> dict[str, Any] | None:
    """What the buyer's order shows: the code when it can be used, else only the state.

    ``state``: ``waiting`` (not at the point yet), ``ready`` (show the code),
    ``collected`` (point: delivered; local pickup: handed over).
    """
    if order.get("status") != "paid" or not needs_code(order):
        return None
    if order.get("shipping_method") == LOCAL_PICKUP:
        state = "collected" if order.get("handed_over_at") else "ready"
        kind = "local"
    else:
        status = (public.get("shipment") or {}).get("status")
        state = {shipping.READY_FOR_PICKUP: "ready", shipping.DELIVERED: "collected"}.get(status, "waiting")
        kind = "point"
    view: dict[str, Any] = {"kind": kind, "state": state, "code": None, "qr": None, "test": True}
    if state == "ready":
        code = ensure(order)
        view["code"] = code
        view["qr"] = qr_payload(order["order_id"], code)
    return view


def parse(value: str) -> str:
    """A typed code ("482 913") or a scanned QR ("HODOWO-PICKUP:<order>:482913") -> "482913"."""
    text = str(value or "").strip()
    if text.startswith(QR_PREFIX + ":"):
        text = text.rsplit(":", 1)[-1]
    return "".join(char for char in text if char.isdigit())


def verify(order: dict[str, Any], value: str) -> None:
    """Accept the code or raise CheckoutError: 422 wrong code (attempts_left), 429 locked."""
    store = checkout_service.get_store()
    now = checkout_service.now_ms()
    failed = int(order.get("pickup_code_failures") or 0)
    if failed >= MAX_ATTEMPTS and now - int(order.get("pickup_code_failed_at") or 0) < LOCK_MS:
        raise checkout_service.CheckoutError(429, {"reason": "pickup_code_locked", "retry_after_seconds": LOCK_MS // 1000})
    if failed >= MAX_ATTEMPTS:
        failed = 0  # the lock expired
    expected = ensure(order)
    if expected and secrets.compare_digest(parse(value), expected):
        if order.get("pickup_code_failures"):
            order["pickup_code_failures"] = 0
            store.update_order(order["order_id"], {"pickup_code_failures": 0})
        return
    failed += 1
    order["pickup_code_failures"] = failed
    order["pickup_code_failed_at"] = now
    store.update_order(order["order_id"], {"pickup_code_failures": failed, "pickup_code_failed_at": now})
    raise checkout_service.CheckoutError(
        422, {"reason": "wrong_pickup_code", "attempts_left": max(MAX_ATTEMPTS - failed, 0)})


def collect(order_id: str, value: str) -> dict[str, Any]:
    """The test pickup point scans the buyer's QR (or types the code): the parcel is delivered.

    Answers only the order id and the new status: the terminal learns nothing about
    the buyer, the seller or the items.
    """
    store = checkout_service.get_store()
    order = store.get_order(str(order_id or ""))
    if order is None or order.get("status") != "paid" or not _mock_point_shipment(order):
        raise checkout_service.CheckoutError(404, "parcel not found at a pickup point")
    now = checkout_service.now_ms()
    shipment = order["shipment"]
    events = shipping.tracking_events(shipment, order.get("paid_at"), now)
    status = events[-1]["code"] if events else None
    if status == shipping.DELIVERED:
        raise checkout_service.CheckoutError(409, "the parcel was already collected")
    if status != shipping.READY_FOR_PICKUP:
        raise checkout_service.CheckoutError(409, "the parcel is not at the pickup point yet")
    verify(order, value)
    shipment = {**shipment, "collected_at": now}
    order["shipment"] = shipment
    store.update_order(order["order_id"], {"shipment": shipment})
    return {"order_id": order["order_id"], "status": shipping.DELIVERED, "collected_at": now, "test": True}
