"""A community seller's sales: shipping label and drop-off (test shipping, see shipping.py)."""

from __future__ import annotations

from typing import Any

import checkout_service
import shipping
import shipping_label

SALES_LIMIT = 50


def _own_sale(uid: str, order_id: str) -> dict[str, Any]:
    order = checkout_service.get_store().get_order(order_id)
    if order is None or order.get("status") != "paid":
        raise checkout_service.CheckoutError(404, "sale not found")
    if order.get("seller_id") != uid:
        raise checkout_service.CheckoutError(403, "this sale belongs to another seller")
    return order


def list_sales(uid: str) -> list[dict[str, Any]]:
    """Paid orders of [uid]'s listings, newest first, with their shipment."""
    orders = checkout_service.get_store().list_seller_orders(uid, SALES_LIMIT)
    return [checkout_service.public_order(order, for_seller=True) for order in orders if order.get("status") == "paid"]


def get_sale(uid: str, order_id: str) -> dict[str, Any]:
    return checkout_service.public_order(_own_sale(uid, order_id), for_seller=True)


def mark_shipped(uid: str, order_id: str) -> dict[str, Any]:
    """The seller dropped the parcel off: the tracking starts moving."""
    order = _own_sale(uid, order_id)
    shipment = order.get("shipment")
    if not shipment:
        raise checkout_service.CheckoutError(409, "this sale is not shipped with a carrier")
    if not shipment.get("shipped_at"):
        shipment = {**shipment, "shipped_at": checkout_service.now_ms()}
        checkout_service.get_store().update_order(order_id, {"shipment": shipment})
        order["shipment"] = shipment
    return checkout_service.public_order(order, for_seller=True)


def mark_handed_over(uid: str, order_id: str) -> dict[str, Any]:
    """A local pickup: the buyer collected the item, so the money becomes available."""
    order = _own_sale(uid, order_id)
    if order.get("shipping_method") != "pickup":
        raise checkout_service.CheckoutError(409, "only a local pickup is handed over")
    if not order.get("handed_over_at"):
        order["handed_over_at"] = checkout_service.now_ms()
        checkout_service.get_store().update_order(order_id, {"handed_over_at": order["handed_over_at"]})
    return checkout_service.public_order(order, for_seller=True)


def label(uid: str, order_id: str, file_format: str) -> bytes:
    order = _own_sale(uid, order_id)
    if not order.get("shipment"):
        raise checkout_service.CheckoutError(409, "this sale is not shipped with a carrier")
    return shipping_label.pdf(order) if file_format == "pdf" else shipping_label.png(order)


def pickup_points(carrier: str, zip_code: str) -> list[dict[str, Any]]:
    try:
        return shipping.pickup_points(carrier, zip_code)
    except shipping.ShippingError as exc:
        raise checkout_service.CheckoutError(exc.status_code, exc.detail) from exc
