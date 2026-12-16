"""Shipping of second-hand items, like Vinted or Wallapop (test mode).

The seller only says how big the parcel is (``parcel_size`` of the listing).
The buyer chooses a carrier service at checkout: home delivery, a pickup point
or a locker, each priced by parcel size. After payment the order has a
shipment: a label for the seller and a tracking number for the buyer.

Everything is simulated. The carriers are fictional HoDoWo test services, no
real carrier is booked, and after the seller drops the parcel off the tracking
moves on by itself every ``step`` (two minutes by default, see
``SHIPPING_TEST_STEP_SECONDS``), so a whole delivery can be shown in a demo.
At a pickup point or locker the last step waits for the buyer's collection
code (pickup_codes.py).
"""

from __future__ import annotations

import hashlib
import os
import re
from typing import Any

# ---------- Parcel sizes ----------

SMALL = "small"
MEDIUM = "medium"
LARGE = "large"
PARCEL_SIZES: dict[str, dict[str, Any]] = {
    SMALL: {"max_kg": 2, "max_cm": [35, 25, 10]},
    MEDIUM: {"max_kg": 5, "max_cm": [40, 30, 20]},
    LARGE: {"max_kg": 15, "max_cm": [60, 40, 40]},
}
SIZE_ORDER = (SMALL, MEDIUM, LARGE)
# Listings that ship but were posted before parcel sizes existed.
DEFAULT_SIZE = MEDIUM

# ---------- Carriers (fictional test services) ----------

HOME = "home"
PICKUP_POINT = "pickup_point"
LOCKER = "locker"

CARRIERS: dict[str, dict[str, Any]] = {
    # Fictional carriers, used in "mock" mode and whenever a real carrier has no
    # credentials configured. Nothing is booked and the tracking is simulated.
    "hodo_home": {
        "name": "HoDo Home (TEST)",
        "service": HOME,
        "prices": {SMALL: 449, MEDIUM: 599, LARGE: 899},
        "days": (2, 4),
        "colour": (21, 101, 192),
    },
    "hodo_point": {
        "name": "HoDo Point (TEST)",
        "service": PICKUP_POINT,
        "prices": {SMALL: 289, MEDIUM: 369, LARGE: 599},
        "days": (3, 5),
        "colour": (46, 125, 50),
    },
    "hodo_locker": {
        "name": "HoDo Locker (TEST)",
        "service": LOCKER,
        # Large parcels do not fit in a locker.
        "prices": {SMALL: 299, MEDIUM: 399},
        "days": (2, 3),
        "colour": (230, 81, 0),
    },
    # Real carriers, exposed in "sandbox"/"live" mode. The prices are HoDoWo's
    # negotiated test rates; the carrier API still returns the real label and
    # tracking number when credentials are present (see carrier_gateway.py).
    "correos_home": {
        "name": "Correos Home",
        "service": HOME,
        "prices": {SMALL: 429, MEDIUM: 579, LARGE: 859},
        "days": (2, 4),
        "colour": (255, 205, 0),
    },
    "gls_home": {
        "name": "GLS Home",
        "service": HOME,
        "prices": {SMALL: 459, MEDIUM: 619, LARGE: 919},
        "days": (2, 4),
        "colour": (0, 51, 153),
    },
    "seur_home": {
        "name": "SEUR Home",
        "service": HOME,
        "prices": {SMALL: 439, MEDIUM: 589, LARGE: 879},
        "days": (2, 4),
        "colour": (227, 6, 19),
    },
    # Official-partner orders (standard/express) are labelled through ShipStation.
    # Never offered in the community carrier list; present so the mock label
    # renderer has a carrier entry when the sandbox key is not configured.
    "shipstation": {
        "name": "ShipStation (TEST)",
        "service": HOME,
        "prices": {},
        "days": (1, 2),
        "colour": (37, 0, 140),
    },
}
METHOD_PREFIX = "ship:"
PARTNER_METHODS = ("standard", "express")
# Which catalogue is offered for the configured mode.
MOCK_CARRIER_IDS = ("hodo_home", "hodo_point", "hodo_locker")
REAL_CARRIER_IDS = ("correos_home", "gls_home", "seur_home")


def carrier_mode() -> str:
    """The configured carrier mode (``mock``, ``sandbox`` or ``live``)."""
    try:
        import config

        return config.get_carrier_settings().mode
    except Exception:  # noqa: BLE001 - shipping must keep working without config
        return "mock"


def active_carrier_ids() -> tuple[str, ...]:
    return MOCK_CARRIER_IDS if carrier_mode() == "mock" else REAL_CARRIER_IDS


def active_carriers() -> dict[str, dict[str, Any]]:
    return {carrier_id: CARRIERS[carrier_id] for carrier_id in active_carrier_ids()}

# ---------- Tracking ----------

LABEL_CREATED = "label_created"
DROPPED_OFF = "dropped_off"
IN_TRANSIT = "in_transit"
OUT_FOR_DELIVERY = "out_for_delivery"
READY_FOR_PICKUP = "ready_for_pickup"
DELIVERED = "delivered"
CANCELLED = "cancelled"
DEFAULT_STEP_SECONDS = 120

_ZIP = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 -]{1,9}$")
STREETS = (
    "Carrer de la Prova", "Avenida del Ensayo", "Via dei Test", "Plaza Demo",
    "Calle Simulación", "Passeig de Mostra", "Ronda Sandbox", "Carrer del Prototip",
)
PLACES = {
    PICKUP_POINT: ("Kiosko", "Papelería", "Estanco", "Floristería", "Copistería", "Bazar"),
    LOCKER: ("Locker Mercado", "Locker Estación", "Locker Gasolinera", "Locker Super", "Locker Metro"),
}


class ShippingError(Exception):
    """Refused shipping request; carries the HTTP status and a client-safe detail."""

    def __init__(self, status_code: int, detail: Any) -> None:
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


def step_ms() -> int:
    """How long each simulated tracking step takes."""
    try:
        seconds = int(os.environ.get("SHIPPING_TEST_STEP_SECONDS", DEFAULT_STEP_SECONDS))
    except ValueError:
        seconds = DEFAULT_STEP_SECONDS
    return max(seconds, 1) * 1000


def parcel_size(item: dict[str, Any]) -> str:
    size = str(item.get("parcel_size") or "")
    return size if size in PARCEL_SIZES else DEFAULT_SIZE


def group_size(items: list[dict[str, Any]]) -> str:
    """Several items of one seller travel in one parcel: the biggest size, one up when there are more."""
    sizes = [SIZE_ORDER.index(parcel_size(item)) for item in items] or [SIZE_ORDER.index(DEFAULT_SIZE)]
    index = max(sizes) + (1 if len(items) > 1 else 0)
    return SIZE_ORDER[min(index, len(SIZE_ORDER) - 1)]


def is_shipping_method(method: str | None) -> bool:
    return bool(method) and str(method).startswith(METHOD_PREFIX) and str(method)[len(METHOD_PREFIX):] in CARRIERS


def carrier_of(method: str) -> str:
    return method[len(METHOD_PREFIX):]


def options(size: str) -> list[dict[str, Any]]:
    """The carrier services for a parcel of [size], without the delivery window."""
    result = []
    for carrier_id, carrier in active_carriers().items():
        price = carrier["prices"].get(size)
        if price is None:
            continue
        result.append({
            "method": METHOD_PREFIX + carrier_id,
            "price_cents": price,
            "label": carrier["name"],
            "carrier": carrier_id,
            "service": carrier["service"],
            "parcel_size": size,
        })
    return result


def days(method: str) -> tuple[int, int]:
    return CARRIERS[carrier_of(method)]["days"]


# ---------- Pickup points ----------


def _seed(*parts: str) -> int:
    return int(hashlib.sha256("|".join(parts).encode()).hexdigest()[:12], 16)


def valid_zip(zip_code: str) -> str:
    zip_code = " ".join(str(zip_code or "").split())
    if not _ZIP.match(zip_code):
        raise ShippingError(422, "enter a valid postcode")
    return zip_code.upper()


def pickup_points(carrier_id: str, zip_code: str) -> list[dict[str, Any]]:
    """Fictional points of [carrier_id] near [zip_code]; the same postcode always gives the same points."""
    carrier = CARRIERS.get(carrier_id)
    if carrier is None or carrier["service"] == HOME:
        raise ShippingError(422, "this carrier has no pickup points")
    zip_code = valid_zip(zip_code)
    names = PLACES[carrier["service"]]
    points = []
    for index in range(4):
        seed = _seed(carrier_id, zip_code, str(index))
        points.append({
            "id": f"{carrier_id}.{zip_code.replace(' ', '_')}.{index}",
            "carrier": carrier_id,
            "name": f"{names[seed % len(names)]} {chr(65 + index)}",
            "address": f"{STREETS[seed % len(STREETS)]}, {seed % 180 + 1}",
            "zip": zip_code,
            "distance_m": 150 + index * 350 + seed % 200,
            # Lockers are always open; shops have opening hours.
            "hours": "24/7" if carrier["service"] == LOCKER else "09:00-20:00",
        })
    return points


def find_point(carrier_id: str, point_id: str) -> dict[str, Any]:
    """The point [point_id] of [carrier_id], or 422."""
    parts = str(point_id or "").split(".")
    if len(parts) != 3 or parts[0] != carrier_id:
        raise ShippingError(422, "choose a pickup point of the chosen carrier")
    for point in pickup_points(carrier_id, parts[1].replace("_", " ")):
        if point["id"] == point_id:
            return point
    raise ShippingError(422, "choose a pickup point of the chosen carrier")


# ---------- Shipment ----------


def tracking_number(carrier_id: str, order_id: str) -> str:
    """A different format for every carrier, stable for the order."""
    digits = str(_seed("tracking", carrier_id, order_id)).rjust(15, "0")
    if carrier_id == "hodo_home":
        return f"HDH{digits[:10]}TS"
    if carrier_id == "hodo_point":
        return f"HDP-{digits[:4]}-{digits[4:8]}-{digits[8:10]}"
    if carrier_id == "hodo_locker":
        return f"HDL{digits[:12]}"
    if carrier_id.startswith("correos"):
        return f"CP{digits[:11]}ES"
    if carrier_id.startswith("gls"):
        return f"GLS{digits[:12]}"
    return f"SEUR{digits[:12]}"


def new_shipment(order_id: str, method: str, size: str, recipient: dict[str, Any],
                 point: dict[str, Any] | None, sender_zip: str | None) -> dict[str, Any]:
    carrier_id = carrier_of(method)
    carrier = CARRIERS[carrier_id]
    return {
        "carrier": carrier_id,
        "carrier_name": carrier["name"],
        "service": carrier["service"],
        "parcel_size": size,
        "tracking_number": tracking_number(carrier_id, order_id),
        "recipient": recipient,
        "point": point,
        "sender_zip": sender_zip,
        "shipped_at": None,
        "test": True,
    }


def new_partner_shipment(order_id: str, method: str, recipient: dict[str, Any]) -> dict[str, Any]:
    """Shipment of an official-partner order (standard or express), labelled via ShipStation."""
    carrier = CARRIERS["shipstation"]
    digits = str(_seed("tracking", "shipstation", order_id)).rjust(15, "0")
    return {
        "carrier": "shipstation",
        "carrier_name": carrier["name"],
        "service": HOME,
        "shipping_service": method,
        "parcel_size": MEDIUM,
        "tracking_number": f"SS{digits[:12]}",
        "recipient": recipient,
        "point": None,
        "sender_zip": None,
        "shipped_at": None,
        "test": True,
    }


def tracking_events(shipment: dict[str, Any], paid_at: int | None, now: int) -> list[dict[str, Any]]:
    """The steps reached so far, oldest first. Nothing before the order is paid.

    A real carrier shipment stores the events returned by its API in
    ``tracking_events`` (see carrier_gateway.py); those win over the simulation.
    """
    if not paid_at:
        return []
    stored = shipment.get("tracking_events")
    if isinstance(stored, list):
        return [dict(event) for event in stored if event.get("at")]
    events = [{"code": LABEL_CREATED, "at": paid_at}]
    shipped_at = shipment.get("shipped_at")
    if not shipped_at:
        return events
    step = step_ms()
    arrived = READY_FOR_PICKUP if shipment.get("service") in (PICKUP_POINT, LOCKER) else OUT_FOR_DELIVERY
    delivered_at = shipped_at + 3 * step
    if arrived == READY_FOR_PICKUP and not shipment.get("provider"):
        # At a pickup point or locker the parcel is delivered only when the buyer
        # collects it with the code (pickup_codes.collect), not after a timer.
        delivered_at = shipment.get("collected_at")
    for code, at in ((DROPPED_OFF, shipped_at), (IN_TRANSIT, shipped_at + step),
                     (arrived, shipped_at + 2 * step), (DELIVERED, delivered_at)):
        if at is not None and at <= now:
            events.append({"code": code, "at": at})
    return events


def public_shipment(shipment: dict[str, Any] | None, paid_at: int | None, now: int,
                    for_seller: bool = False) -> dict[str, Any] | None:
    """What the app shows: carrier, tracking and the steps reached so far."""
    if not shipment:
        return None
    events = tracking_events(shipment, paid_at, now)
    recipient = dict(shipment.get("recipient") or {})
    if for_seller:
        # The seller sees the name on the label, never the buyer's address or phone.
        recipient = {"name": recipient.get("name", "")}
    return {
        "carrier": shipment.get("carrier"),
        "carrier_name": shipment.get("carrier_name"),
        "service": shipment.get("service"),
        "parcel_size": shipment.get("parcel_size"),
        "tracking_number": shipment.get("tracking_number"),
        "status": events[-1]["code"] if events else None,
        "events": events,
        "point": shipment.get("point"),
        "recipient": recipient,
        "can_ship": bool(paid_at) and not shipment.get("shipped_at"),
        "test": shipment.get("test", True),
        "mode": shipment.get("mode", "mock"),
        "provider": shipment.get("provider"),
        "tracking_url": shipment.get("tracking_url"),
        "label_url": shipment.get("label_url"),
    }


def is_delivered(order: dict[str, Any], now: int) -> bool:
    shipment = order.get("shipment")
    if not shipment:
        return False
    events = tracking_events(shipment, order.get("paid_at"), now)
    return bool(events) and events[-1]["code"] == DELIVERED
