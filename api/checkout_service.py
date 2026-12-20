"""Marketplace checkout, Stripe confirmation and order history (#43).

Flow:
    cart -> POST /checkout -> PaymentIntent (one per checkout)
         -> app PaymentSheet -> Stripe webhook -> orders "paid"

Prices and availability are always re-read from Firestore: the amount sent by
the app, or the price stored in the cart, is never trusted. A checkout is split
into one order per seller, all paid with the same PaymentIntent.

Seller payouts are out of scope in Sprint 2: every payment lands on the
platform's Stripe test account (Stripe Connect is planned for Sprint 3).
"""

from __future__ import annotations

import time
import uuid
from collections import defaultdict
from typing import Any

import carrier_gateway
import config
import fulfilment
import logging_config
import marketplace_store
import shipping
import stripe_gateway

logger = logging_config.get_logger(__name__)

# Stripe refuses charges below this amount for EUR (0.50 €).
MIN_CHARGE_CENTS = 50
ORDER_HISTORY_LIMIT = 50
PUBLIC_ORDER_FIELDS = (
    "order_id",
    "checkout_id",
    "seller_id",
    "seller_name",
    "items",
    "subtotal_cents",
    "shipping_method",
    "shipping_cents",
    "delivery",
    "pickup_zip",
    "payment_method",
    "total_cents",
    "currency",
    "status",
    "simulated",
    "created_at",
    "paid_at",
    "shipment",
    "handed_over_at",
)


class CheckoutError(Exception):
    """Checkout refused; carries the HTTP status and a client-safe detail."""

    def __init__(self, status_code: int, detail: Any) -> None:
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


def get_store():
    """Return the persistence backend (replaced by a fake in the tests)."""
    return marketplace_store


def get_gateway():
    """Return the Stripe gateway (replaced by a fake in the tests)."""
    return stripe_gateway


def now_ms() -> int:
    return int(time.time() * 1000)


def public_order(order: dict[str, Any], for_seller: bool = False) -> dict[str, Any]:
    """Drop internal fields (cart ids, PaymentIntent id) before returning an order.

    The shipment shows the tracking reached so far; a seller sees the name on
    the label but not the buyer's address.
    """
    result = {field: order.get(field) for field in PUBLIC_ORDER_FIELDS}
    result["shipment"] = shipping.public_shipment(
        order.get("shipment"), order.get("paid_at") if order.get("status") == "paid" else None, now_ms(), for_seller
    )
    return result


def availability_problem(uid: str, product_type: str, item: dict[str, Any] | None, quantity: int) -> str | None:
    """Why ``uid`` cannot buy ``quantity`` of this catalogue item, or None if they can.

    Shared by the cart (#42) and the checkout, so both refuse the same things.
    """
    price = item.get("price_cents") if item else None
    if item is None or not isinstance(price, int) or isinstance(price, bool) or price <= 0:
        return "not available"
    if product_type == "used":
        if item.get("status") != "active":
            return "already sold"
        if item["seller_id"] == uid:
            return "you cannot buy your own listing"
        # A listing can offer several identical items (the sell form has a quantity).
        # 0 means nothing left; a missing quantity means one item.
        available = 1 if item.get("quantity") is None else int(item["quantity"])
    else:
        available = int(item.get("stock") or 0)
    if available < quantity:
        return "not enough stock"
    return None


def unit_price(uid: str, product_type: str, product_id: str, item: dict[str, Any]) -> tuple[int, str | None]:
    """The price ``uid`` pays for one unit, and the accepted offer behind it (None: list price).

    Shared by the cart and the checkout, so both charge an offer the seller accepted.
    """
    import conversations_service  # imported here: it imports this module

    price = int(item["price_cents"])
    if product_type == "used":
        agreed = conversations_service.accepted_price(uid, product_id, price)
        if agreed is not None:
            return agreed
    return price, None


def _first_image(item: dict[str, Any]) -> str | None:
    images = item.get("image_urls")
    if isinstance(images, list) and images and isinstance(images[0], str):
        return images[0]
    image = item.get("image_url")
    return image if isinstance(image, str) and image else None


def _priced_lines(uid: str, cart_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve every cart line against the catalogue, or refuse the checkout."""
    store = get_store()
    lines: list[dict[str, Any]] = []
    problems: list[dict[str, str]] = []

    for cart_item in cart_items:
        product_type = cart_item.get("product_type")
        product_id = str(cart_item.get("product_id") or "")
        quantity = cart_item.get("quantity", 1)

        if product_type not in marketplace_store.PRODUCT_SOURCES or not product_id:
            problems.append({"product_id": product_id, "reason": "invalid cart item"})
            continue
        if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity < 1:
            problems.append({"product_id": product_id, "reason": "invalid quantity"})
            continue

        item = store.get_item(product_type, product_id)
        problem = availability_problem(uid, product_type, item, quantity)
        if problem:
            problems.append({"product_id": product_id, "reason": problem})
            continue
        price, offer_id = unit_price(uid, product_type, product_id, item)

        lines.append(
            {
                "cart_item_id": cart_item["cart_item_id"],
                "seller_id": item["seller_id"],
                "product_type": product_type,
                "product_id": product_id,
                "title": str(item.get("title") or ""),
                # Kept in the order so the confirmation and the history show it (#144).
                "image_url": _first_image(item),
                "quantity": quantity,
                "unit_price_cents": price,
                "price_cents": price * quantity,
                "offer_id": offer_id,
            }
        )

    if problems:
        raise CheckoutError(409, {"message": "some cart items cannot be bought", "items": problems})
    return lines


def _partner_recipient(address: dict[str, Any] | None) -> dict[str, Any]:
    """Official-partner orders do not collect an address in the app today.

    Keep whatever the buyer sent (name, street, postcode, city, phone) and fill
    the missing fields with the configurable HoDoWo demo address, so ShipStation
    always receives a complete ship-to block.
    """
    try:
        settings = config.get_carrier_settings()
    except config.ConfigurationError:
        return dict(address or {})
    address = address or {}

    country = settings.shipstation_sender_country or "ES"
    if settings.mode == "sandbox":
        # ShipStation's sandbox only has US carriers (UPS/FedEx/USPS), so a
        # non-US buyer address is replaced by the US demo address.
        country = "US"
        if str(address.get("country") or "").upper() != "US":
            address = {}

    def pick(field: str, fallback: str) -> str:
        return str(address.get(field) or "").strip() or fallback

    city = pick("city", settings.shipstation_demo_city)
    return {
        "name": pick("name", settings.shipstation_demo_recipient_name),
        "street": pick("street", settings.shipstation_demo_street),
        "city": city,
        "province": pick("province", (
            settings.shipstation_demo_province
            if city == settings.shipstation_demo_city
            else city
        )),
        "zip": pick("zip", settings.shipstation_demo_zip),
        "phone": pick("phone", settings.shipstation_demo_phone),
        "country": country,
    }


def _build_orders(uid: str, checkout_id: str, lines: list[dict[str, Any]], currency: str, simulated: bool,
                  groups: dict[str, dict[str, Any]], payment_method: str | None,
                  shipping_address: dict[str, Any] | None = None):
    by_seller: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for line in lines:
        by_seller[line["seller_id"]].append(line)

    created_at = now_ms()
    orders = []
    for seller_id, seller_lines in sorted(by_seller.items()):
        group = groups[seller_id]
        subtotal = sum(line["price_cents"] for line in seller_lines)
        orders.append(
            {
                "order_id": uuid.uuid4().hex,
                "checkout_id": checkout_id,
                "uid": uid,
                "seller_id": seller_id,
                "items": [
                    {key: line[key] for key in (
                        "product_type", "product_id", "title", "image_url", "quantity", "unit_price_cents",
                        "price_cents", "offer_id",
                    )}
                    for line in seller_lines
                ],
                "cart_item_ids": [line["cart_item_id"] for line in seller_lines],
                "seller_name": group["seller_name"],
                "subtotal_cents": subtotal,
                "shipping_method": group["method"],
                "shipping_cents": group["shipping_cents"],
                "delivery": group["delivery"],
                # The exact pickup place is in the order only, never in the cart.
                "pickup_zip": group.get("pickup_zip"),
                "payment_method": payment_method,
                "shipment": None,
                "total_cents": subtotal + group["shipping_cents"],
                "currency": currency,
                "status": "pending",
                "simulated": simulated,
                "payment_intent_id": None,
                "created_at": created_at,
                "paid_at": None,
            }
        )
        order = orders[-1]
        plan = group.get("shipment_plan")
        if plan:
            order["shipment"] = shipping.new_shipment(order["order_id"], group["method"], **plan)
        elif (
            group.get("seller_kind") == fulfilment.PARTNER
            and group.get("method") in shipping.PARTNER_METHODS
        ):
            # Official partners and HoDoWo parts: labelled through ShipStation
            # when the order is paid (sandbox key) or with the mock fallback.
            order["shipment"] = shipping.new_partner_shipment(
                order["order_id"], group["method"], _partner_recipient(shipping_address)
            )
        import pickup_codes  # noqa: PLC0415 - pickup_codes imports this module

        if pickup_codes.needs_code(orders[-1]):
            # The buyer shows it at the pickup point or to the seller (local pickup).
            orders[-1]["pickup_code"] = pickup_codes.new_code()
    return orders


def _mark_paid(orders: list[dict[str, Any]], paid_at: int, *,
               book_carriers: bool = True, allow_live: bool = True) -> None:
    store = get_store()
    for order in orders:
        if order.get("status") == "paid":
            continue
        shipment = order.get("shipment")
        if shipment and book_carriers:
            # Sandbox: book the carrier test label now. Live: only a Stripe
            # confirmed order reaches here with allow_live=True.
            order["shipment"] = carrier_gateway.book_for_order(order, allow_live=allow_live)
        # One atomic write: the order is never paid without its side effects.
        store.fulfil_order(order, paid_at)
        order.update(status="paid", paid_at=paid_at)
        if order.get("shipment") is not shipment:
            store.update_order(order["order_id"], {"shipment": order["shipment"]})


# Payment method chosen in the app -> PaymentIntent allowed_payment_method_types.
# Google Pay is a card wallet: the PaymentSheet shows it for "card" intents.
ALLOWED_PAYMENT_METHOD_TYPES = {"card": ["card"], "google_pay": ["card"], "klarna": ["klarna"]}


def _shipment_plan(group: dict[str, Any], lines: list[dict[str, Any]], pickup_points: dict[str, str],
                   address: dict[str, Any] | None) -> dict[str, Any]:
    """Where the parcel of a group goes: an address for home delivery, a point otherwise."""
    method = group["method"]
    carrier = shipping.CARRIERS[shipping.carrier_of(method)]
    if not address or not str(address.get("name") or "").strip():
        raise CheckoutError(422, "add the name of who receives the parcel")
    recipient = {"name": str(address["name"]).strip()}
    if address.get("phone"):
        recipient["phone"] = str(address["phone"]).strip()
    point = None
    try:
        if carrier["service"] == shipping.HOME:
            missing = [field for field in ("street", "zip", "city") if not str(address.get(field) or "").strip()]
            if missing:
                raise CheckoutError(422, "add the street, postcode and city for home delivery")
            recipient.update(
                street=str(address["street"]).strip(),
                zip=shipping.valid_zip(address["zip"]),
                city=str(address["city"]).strip(),
            )
        else:
            point_id = pickup_points.get(group["seller_id"])
            if not point_id:
                raise CheckoutError(422, f"choose a pickup point for {group['seller_name']}")
            point = shipping.find_point(shipping.carrier_of(method), point_id)
    except shipping.ShippingError as exc:
        raise CheckoutError(exc.status_code, exc.detail) from exc
    item = get_store().get_item(lines[0]["product_type"], lines[0]["product_id"]) or {}
    return {
        "size": group.get("parcel_size") or shipping.DEFAULT_SIZE,
        "recipient": recipient,
        "point": point,
        # Only the area on the label, like the pickup area in the cart.
        "sender_zip": f"{str(item.get('pickup_zip'))[:3]}xx" if item.get("pickup_zip") else None,
    }


def checkout(uid: str, selected_ids: list[str] | None = None, choices: dict[str, str] | None = None,
             payment_method: str | None = None, pickup_points: dict[str, str] | None = None,
             shipping_address: dict[str, Any] | None = None) -> dict[str, Any]:
    """Turn the selected cart lines into pending orders and a PaymentIntent.

    Lines that are not selected stay in the cart. Shipping is added per seller
    from the quote, so the app is charged exactly what the cart showed.
    """
    import cart_service  # imported here: cart_service imports this module

    settings = config.get_stripe_settings()
    store = get_store()

    cart_items = store.get_cart_items(uid)
    if not cart_items:
        raise CheckoutError(400, "the cart is empty")
    if selected_ids is not None and not selected_ids:
        raise CheckoutError(400, "select at least one item to buy")
    if payment_method is not None and payment_method not in ALLOWED_PAYMENT_METHOD_TYPES:
        raise CheckoutError(422, "payment_method must be card, google_pay or klarna")

    wanted = set(selected_ids) if selected_ids is not None else {item["cart_item_id"] for item in cart_items}
    lines = _priced_lines(uid, [item for item in cart_items if item["cart_item_id"] in wanted])
    plan = cart_service.quote(uid, [line["cart_item_id"] for line in lines], choices)
    groups = {group["seller_id"]: group for group in plan["groups"]}
    for group in plan["groups"]:
        if group["method"] == "pickup" and group["selected_count"]:
            seller_lines = [line for line in lines if line["seller_id"] == group["seller_id"]]
            item = store.get_item(seller_lines[0]["product_type"], seller_lines[0]["product_id"]) or {}
            group["pickup_zip"] = item.get("pickup_zip")
        if shipping.is_shipping_method(group["method"]) and group["selected_count"]:
            seller_lines = [line for line in lines if line["seller_id"] == group["seller_id"]]
            group["shipment_plan"] = _shipment_plan(group, seller_lines, pickup_points or {}, shipping_address)
    total_cents = plan["summary"]["total_cents"]
    if total_cents < MIN_CHARGE_CENTS:
        raise CheckoutError(422, f"the total must be at least {MIN_CHARGE_CENTS} cents")

    checkout_id = uuid.uuid4().hex
    orders = _build_orders(
        uid, checkout_id, lines, settings.currency, not settings.enabled, groups, payment_method,
        shipping_address,
    )
    for order in orders:
        store.save_order(order["order_id"], order)

    response = {
        "checkout_id": checkout_id,
        "order_ids": [order["order_id"] for order in orders],
        "subtotal_cents": plan["summary"]["subtotal_cents"],
        "shipping_cents": plan["summary"]["shipping_cents"],
        "payment_method": payment_method,
        "total_cents": total_cents,
        "currency": settings.currency,
        "simulated": not settings.enabled,
        "client_secret": None,
    }

    if not settings.enabled:
        # No Stripe keys (local dev, CI): record the purchase as simulated. In
        # sandbox mode this still books a test label; in live mode it never does.
        carrier_mode = config.get_carrier_settings().mode
        _mark_paid(orders, now_ms(), book_carriers=carrier_mode == "sandbox", allow_live=False)
        logger.info("Simulated checkout %s for %d order(s)", checkout_id, len(orders))
        return response

    try:
        intent = get_gateway().create_payment_intent(
            secret_key=settings.secret_key,
            amount_cents=total_cents,
            currency=settings.currency,
            metadata={"checkout_id": checkout_id, "uid": uid},
            idempotency_key=f"checkout-{checkout_id}",
            allowed_payment_method_types=ALLOWED_PAYMENT_METHOD_TYPES.get(payment_method),
        )
    except stripe_gateway.PaymentGatewayError as exc:
        logger.error("PaymentIntent creation failed for checkout %s: %s", checkout_id, exc)
        for order in orders:
            store.update_order(order["order_id"], {"status": "cancelled"})
        raise CheckoutError(502, "the payment provider is unavailable, try again") from exc

    for order in orders:
        store.update_order(order["order_id"], {"payment_intent_id": intent["id"]})
    response["client_secret"] = intent["client_secret"]
    return response


def handle_webhook(payload: bytes, signature_header: str | None) -> dict[str, Any]:
    """Verify a Stripe webhook and update the orders of its checkout."""
    settings = config.get_stripe_settings()
    if not settings.webhook_secret:
        raise CheckoutError(503, "payments are not configured")

    try:
        event = get_gateway().parse_webhook(payload, signature_header, settings.webhook_secret)
    except stripe_gateway.InvalidWebhookError as exc:
        logger.warning("Rejected Stripe webhook: %s", exc)
        raise CheckoutError(400, "invalid webhook") from exc

    event_type = event.get("type")
    handlers = {
        "payment_intent.succeeded": "paid",
        "payment_intent.payment_failed": "failed",
        "payment_intent.canceled": "cancelled",
    }
    if event_type not in handlers:
        return {"received": True, "handled": False}

    store = get_store()
    event_id = str(event["id"])
    if not store.claim_event(event_id, event_type, now_ms()):
        return {"received": True, "handled": False, "duplicate": True}

    try:
        _apply_payment_event(event, handlers[event_type])
    except Exception:
        # Let Stripe retry the event instead of losing it.
        store.release_event(event_id)
        raise
    return {"received": True, "handled": True}


def _apply_payment_event(event: dict[str, Any], new_status: str) -> None:
    intent = event["data"]["object"]
    metadata = intent.get("metadata") or {}

    # Donations share the webhook but not the order tables (#20).
    if metadata.get("kind") == "donation":
        import donations_service

        donations_service.apply_payment_event(event, new_status)
        return

    checkout_id = metadata.get("checkout_id")
    if not checkout_id:
        logger.warning("Stripe event %s has no checkout_id, ignored", event["id"])
        return

    orders = [
        order
        for order in get_store().get_orders_by_checkout(checkout_id)
        if order.get("payment_intent_id") == intent["id"]
    ]
    if not orders:
        logger.warning("No orders for checkout %s (event %s)", checkout_id, event["id"])
        return

    if new_status != "paid":
        for order in orders:
            # A failed attempt can still be retried in the PaymentSheet, and a
            # paid order never goes back.
            if order.get("status") in ("pending", "failed"):
                get_store().update_order(order["order_id"], {"status": new_status})
        return

    expected = sum(order["total_cents"] for order in orders)
    received = intent.get("amount_received", intent.get("amount"))
    if received != expected or str(intent.get("currency", "")).lower() != orders[0]["currency"]:
        logger.error(
            "Amount mismatch for checkout %s: expected %s %s, got %s %s",
            checkout_id, expected, orders[0]["currency"], received, intent.get("currency"),
        )
        return

    _mark_paid(orders, now_ms())


# A sale is notified to the seller for a week after it was paid.
SALE_NOTIFICATION_MS = 7 * 24 * 60 * 60 * 1000


def list_recent_sales(uid: str, now: int) -> list[dict[str, Any]]:
    """Paid orders of the last week in which [uid] is the seller (their second-hand listings)."""
    since = now - SALE_NOTIFICATION_MS
    return [
        order for order in get_store().list_seller_orders(uid, ORDER_HISTORY_LIMIT)
        if order.get("status") == "paid" and (order.get("paid_at") or 0) >= since
    ]


def buyer_order(order: dict[str, Any]) -> dict[str, Any]:
    """The buyer's view: the public order plus the collection code when it can be used."""
    import pickup_codes  # noqa: PLC0415 - pickup_codes imports this module

    result = public_order(order)
    result["pickup"] = pickup_codes.buyer_view(order, result)
    return result


def _refresh_order_tracking(order: dict[str, Any]) -> None:
    """Best-effort pull of the carrier tracking of a booked order."""
    shipment = order.get("shipment")
    if not isinstance(shipment, dict) or not shipment.get("provider"):
        return
    try:
        if carrier_gateway.refresh_tracking(order):
            get_store().update_order(order["order_id"], {"shipment": order["shipment"]})
    except Exception:  # noqa: BLE001 - tracking must never hide an order
        logger.exception("Could not refresh tracking for order %s", order.get("order_id"))


def list_orders(uid: str) -> list[dict[str, Any]]:
    orders = []
    for order in get_store().list_user_orders(uid, ORDER_HISTORY_LIMIT):
        _refresh_order_tracking(order)
        orders.append(buyer_order(order))
    _add_missing_images(orders)
    return orders


def _add_missing_images(orders: list[dict[str, Any]]) -> None:
    """Orders placed before the photo was kept show the product's current one (#144)."""
    store = get_store()
    found: dict[tuple[str, str], str | None] = {}
    for order in orders:
        for item in order.get("items") or []:
            if item.get("image_url"):
                continue
            key = (str(item.get("product_type") or ""), str(item.get("product_id") or ""))
            if key not in found:
                try:
                    product = store.get_item(*key) if key[0] in marketplace_store.PRODUCT_SOURCES and key[1] else None
                except Exception:  # noqa: BLE001 - a missing photo must never hide the history
                    product = None
                found[key] = _first_image(product) if product else None
            item["image_url"] = found[key]


def get_order(uid: str, order_id: str) -> dict[str, Any]:
    order = get_store().get_order(order_id)
    if order is None:
        raise CheckoutError(404, "order not found")
    if order.get("uid") != uid:
        raise CheckoutError(403, "this order belongs to another user")
    _refresh_order_tracking(order)
    result = buyer_order(order)
    _add_missing_images([result])
    return result
