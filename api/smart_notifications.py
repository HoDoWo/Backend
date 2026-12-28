"""Targeted notifications: tips and off-peak advice about the user's own appliances,
parcels to collect, money that became available and a sponsored product that fits.

The app asks for them every hour (WorkManager) and shows them in the phone's
notification bar. ``id`` tells the app when a notification is new: the tip and the
energy advice keep one id per day, so the phone updates the same notification as
the hours go by instead of adding a new one.

Targeting:

* the appliances registered in the Profile (Firestore ``users/{uid}/appliances``)
  choose the tip of the day and the appliances named in the energy advice;
* a sponsored product is matched first to those appliances (category, brand or model),
  then to the user's last searches (sent by the app), else the product of the day.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable
from typing import Any
from zoneinfo import ZoneInfo

import notification_texts as texts
import off_peak

MAX_SEARCHES = 5
MAX_SEARCH_LENGTH = 60
_WORD = re.compile(r"[\w-]+", re.UNICODE)


# ---------- appliances ----------


def category_of(*values: Any) -> str | None:
    """The catalogue category named by an appliance's category, name or subtitle, if any."""
    blob = " ".join(str(value or "") for value in values).lower()
    if not blob.strip():
        return None
    for category, words in texts.CATEGORY_WORDS.items():
        if category in blob or any(word in blob for word in words):
            return category
    return None


def appliance_categories(appliances: list[dict[str, Any]]) -> list[str]:
    """Categories of the registered appliances, newest first, without repeats."""
    ordered = sorted(appliances, key=lambda item: -(int(item.get("createdAt") or 0)))
    found: list[str] = []
    for appliance in ordered:
        category = category_of(appliance.get("category"), appliance.get("name"), appliance.get("subtitle"))
        if category and category not in found:
            found.append(category)
    return found


def clean_searches(values: Any) -> list[str]:
    """The app's last searches: trimmed, at most 5, no blanks or repeats."""
    result: list[str] = []
    for value in values or []:
        text = " ".join(str(value or "").split())[:MAX_SEARCH_LENGTH]
        if text and text.lower() not in (item.lower() for item in result):
            result.append(text)
        if len(result) == MAX_SEARCHES:
            break
    return result


# ---------- tip ----------


def tip_item(categories: list[str], language: str, today: dt.date) -> dict[str, Any]:
    """One tip a day: about one of the user's appliances (rotating), else a general one."""
    day = today.toordinal()
    category = categories[day % len(categories)] if categories else "general"
    tips = texts.TIPS[category]
    tip = tips[(day // max(len(categories), 1)) % len(tips)]
    title = (texts.text("tip_title", language, appliance=texts.appliance_name(category, language).capitalize())
             if category != "general" else texts.text("tip_title_general", language))
    return {
        "id": f"tip:{today.isoformat()}",
        "kind": "tip",
        "title": title,
        "body": tip.get(language) or tip["en"],
        "image_url": None,
        "created_at": None,
        # Informational, like the sponsored product: it does not add to the bell's badge.
        "unread": False,
        "target": {"type": "home"},
        "category": None if category == "general" else category,
    }


# ---------- energy ----------


def _hour(iso: str | None) -> str:
    return iso[11:16] if iso else ""


def energy_item(country: str, categories: list[str], language: str, now: dt.datetime,
                read: Callable[[str, dt.datetime], dict[str, Any]] | None = None) -> dict[str, Any]:
    """When to run the user's big appliances, worked out for this hour.

    The id stays the same all day, so the phone updates one notification: "cheap now"
    or "wait until 23:00", with the price when Red Eléctrica has it.
    """
    data = (read or off_peak.off_peak)(country, now)
    shiftable = [category for category in categories if category in texts.SHIFTABLE] or ["washing machine", "dishwasher"]
    names = texts.joined([texts.appliance_name(category, language) for category in shiftable[:3]], language)
    current = data["now"]
    window = data.get("cheapest_window") or {}
    local_day = now.astimezone(ZoneInfo(off_peak.TARIFFS[data["country"]]["timezone"])).date()
    if current["level"] == off_peak.CHEAP:
        title = texts.text("energy_cheap_title", language)
        body = texts.text("energy_cheap_body", language, appliances=names, until=_hour(current["until"]))
    else:
        price = window.get("avg_eur_kwh")
        start = (data.get("tips") or [{}])[0].get("start_at") or window.get("from")
        title = texts.text("energy_wait_title", language)
        body = texts.text(
            "energy_wait_body", language,
            band=texts.text("band_peak" if current["level"] == off_peak.PEAK else "band_mid", language),
            now_until=_hour(current["until"]), appliances=names, start=_hour(start),
            price=texts.text("energy_price", language, price=f"{price:.3f}") if price is not None else "",
        )
    return {
        "id": f"energy:{data['country']}:{local_day.isoformat()}",
        "kind": "energy",
        "title": title,
        "body": body,
        "image_url": None,
        "created_at": int(now.timestamp() * 1000),
        "unread": False,
        "target": {"type": "home"},
        "level": current["level"],
    }


# ---------- orders ----------


def _first_title(order: dict[str, Any]) -> str:
    items = order.get("items") or []
    return (items[0].get("title") if items else None) or "HoDoWo"


def parcel_items(orders: list[dict[str, Any]], language: str) -> list[dict[str, Any]]:
    """Buyer: a parcel waiting at a pickup point or locker (with its collection code)."""
    result = []
    for order in orders:
        pickup = order.get("pickup") or {}
        if pickup.get("kind") != "point" or pickup.get("state") != "ready":
            continue
        shipment = order.get("shipment") or {}
        result.append({
            "id": f"parcel:{order['order_id']}:ready",
            "kind": "parcel_ready",
            "title": texts.text("parcel_ready_title", language),
            "body": texts.text("parcel_ready_body", language, item=_first_title(order)),
            "image_url": None,
            "created_at": (shipment.get("events") or [{}])[-1].get("at"),
            "unread": True,
            "target": {"type": "order", "id": order["order_id"]},
        })
    return result


def money_available_items(sales: list[dict[str, Any]], language: str,
                          is_complete: Callable[[dict[str, Any]], bool]) -> list[dict[str, Any]]:
    """Seller: a sale delivered or handed over, so its money can be withdrawn.

    [is_complete] is the Payouts rule (payouts_service), so the notification and the
    balance always agree.
    """
    result = []
    for sale in sales:
        if not is_complete(sale):
            continue
        amount = f"€{int(sale.get('subtotal_cents') or 0) / 100:.2f}"
        result.append({
            "id": f"payout:{sale['order_id']}",
            "kind": "money_available",
            "title": texts.text("sale_available_title", language, amount=amount),
            "body": texts.text("sale_available_body", language, item=_first_title(sale)),
            "image_url": None,
            "created_at": sale.get("handed_over_at") or sale.get("paid_at"),
            "unread": True,
            "target": {"type": "payouts"},
        })
    return result


# ---------- sponsored ----------


def _words(text: Any) -> set[str]:
    return {word for word in _WORD.findall(str(text or "").lower()) if len(word) > 2}


def _matches_appliance(product: dict[str, Any], appliance: dict[str, Any]) -> bool:
    model = str(appliance.get("model") or "").lower().strip()
    haystack = " ".join(str(product.get(key) or "") for key in ("title", "model", "description")).lower()
    if model and len(model) > 3 and model in haystack:
        return True
    category = category_of(appliance.get("category"), appliance.get("name"), appliance.get("subtitle"))
    brand = str(appliance.get("brand") or "").lower().strip()
    same_category = category is not None and product.get("category") == category
    same_brand = bool(brand) and (brand == str(product.get("brand") or "").lower() or brand in haystack)
    return same_category and (same_brand or not brand)


def _matches_search(product: dict[str, Any], query: str) -> bool:
    words = _words(query)
    if not words:
        return False
    haystack = _words(" ".join(str(product.get(key) or "") for key in ("title", "brand", "model", "category")))
    return len(words & haystack) >= max(1, (len(words) + 1) // 2)


def pick_sponsored(products: list[dict[str, Any]], appliances: list[dict[str, Any]], searches: list[str],
                   day: int) -> tuple[dict[str, Any], str, str | None] | None:
    """(product, reason, about): reason "appliance", "search" or "generic".

    Several products may fit: the day picks one, so the notification changes daily.
    """
    if not products:
        return None
    for appliance in sorted(appliances, key=lambda item: -(int(item.get("createdAt") or 0))):
        fitting = [product for product in products if _matches_appliance(product, appliance)]
        if fitting:
            category = category_of(appliance.get("category"), appliance.get("name"), appliance.get("subtitle"))
            return fitting[day % len(fitting)], "appliance", category
    for query in searches:
        fitting = [product for product in products if _matches_search(product, query)]
        if fitting:
            return fitting[day % len(fitting)], "search", query
    return products[day % len(products)], "generic", None


def sponsored_item(products: list[dict[str, Any]], appliances: list[dict[str, Any]], searches: list[str],
                   language: str, today: dt.date) -> list[dict[str, Any]]:
    picked = pick_sponsored(products, appliances, searches, today.toordinal())
    if picked is None:
        return []
    product, reason, about = picked
    title = product.get("title") or "HoDoWo"
    price = f"€{(product.get('price_cents') or 0) / 100:.2f}"
    if reason == "appliance":
        body = texts.text("sponsored_for_appliance", language,
                          appliance=texts.appliance_name(about, language), product=title, price=price)
    elif reason == "search":
        body = texts.text("sponsored_for_search", language, query=about, product=title, price=price)
    else:
        body = texts.text("sponsored_generic", language, product=title,
                          partner=product.get("partner_name") or "HoDoWo", price=price)
    return [{
        "id": f"sponsored:{product['id']}:{today.isoformat()}",
        "kind": "sponsored",
        "title": texts.text("sponsored_title", language),
        "body": body,
        "image_url": product.get("image_url"),
        "created_at": None,
        "unread": False,
        "target": {"type": "product", "id": product["id"], "product": product},
        "reason": reason,
    }]
