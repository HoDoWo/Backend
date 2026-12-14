"""Test shipping like Vinted: parcel sizes, carriers, pickup points, label and tracking."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import checkout_service
import shipping
import shipping_label
from index import app
from jwt_helpers import bearer, make_token
from test_cart_delivery import BUYER, CHECKOUT, NOW, gateway, store  # noqa: F401 - pytest fixtures
from test_checkout import intent_event, signed

SELLER = "seller-9"
buyer = TestClient(app, headers=bearer(make_token(sub=BUYER)))
seller = TestClient(app, headers=bearer(make_token(sub=SELLER)))
HOME_ADDRESS = {"name": "Laia Puig", "street": "Carrer Major 5", "zip": "08001", "city": "Barcelona"}
STEP = shipping.DEFAULT_STEP_SECONDS * 1000


@pytest.fixture
def clock(monkeypatch):
    now = {"ms": NOW}
    monkeypatch.setattr(checkout_service, "now_ms", lambda: now["ms"])
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)  # simulated payment: paid at once
    monkeypatch.delenv("SHIPPING_TEST_STEP_SECONDS", raising=False)
    return now


def buy_fridge(body: dict) -> dict:
    result = buyer.post(CHECKOUT, json={"cart_item_ids": ["c3"], **body})
    assert result.status_code == 200, result.text
    return result.json()


# ---------- sizes, carriers, points ----------


def test_each_carrier_prices_the_parcel_size():
    assert [(o["method"], o["price_cents"]) for o in shipping.options("small")] == [
        ("ship:hodo_home", 449), ("ship:hodo_point", 289), ("ship:hodo_locker", 299),
    ]
    assert [o["method"] for o in shipping.options("large")] == ["ship:hodo_home", "ship:hodo_point"]


def test_more_items_of_one_seller_need_a_bigger_parcel():
    assert shipping.group_size([{"parcel_size": "small"}]) == "small"
    assert shipping.group_size([{"parcel_size": "small"}, {"parcel_size": "small"}]) == "medium"
    assert shipping.group_size([{"parcel_size": "large"}, {"parcel_size": "small"}]) == "large"
    assert shipping.group_size([{}]) == "medium"


def test_pickup_points_are_the_same_for_a_postcode():
    points = shipping.pickup_points("hodo_point", "08001")

    assert len(points) == 4
    assert points == shipping.pickup_points("hodo_point", "08001")
    assert all(point["id"].startswith("hodo_point.08001.") for point in points)
    assert shipping.find_point("hodo_point", points[2]["id"]) == points[2]
    assert shipping.pickup_points("hodo_locker", "08001")[0]["hours"] == "24/7"


@pytest.mark.parametrize(
    ("carrier", "point_id"),
    [("hodo_point", "hodo_locker.08001.0"), ("hodo_point", "hodo_point.08001.9"), ("hodo_point", "nonsense")],
)
def test_a_point_of_another_carrier_is_refused(carrier, point_id):
    with pytest.raises(shipping.ShippingError):
        shipping.find_point(carrier, point_id)


def test_home_delivery_has_no_points():
    with pytest.raises(shipping.ShippingError):
        shipping.pickup_points("hodo_home", "08001")


def test_every_carrier_has_its_own_tracking_format():
    home = shipping.tracking_number("hodo_home", "order-1")
    point = shipping.tracking_number("hodo_point", "order-1")
    locker = shipping.tracking_number("hodo_locker", "order-1")

    assert home.startswith("HDH") and home.endswith("TS") and len(home) == 15
    assert point.startswith("HDP-") and point.count("-") == 3
    assert locker.startswith("HDL") and len(locker) == 15
    assert home == shipping.tracking_number("hodo_home", "order-1")


def test_points_endpoint(store):
    result = buyer.get("/api/marketplace/shipping/points", params={"carrier": "hodo_locker", "zip": "08001"})

    assert result.status_code == 200
    assert len(result.json()["points"]) == 4
    assert buyer.get("/api/marketplace/shipping/points",
                     params={"carrier": "hodo_home", "zip": "08001"}).status_code == 422


def test_options_endpoint_lists_sizes_and_carriers():
    body = buyer.get("/api/marketplace/shipping/options").json()

    assert [size["id"] for size in body["parcel_sizes"]] == ["small", "medium", "large"]
    assert {carrier["service"] for carrier in body["carriers"]} == {"home", "pickup_point", "locker"}
    assert body["test"] is True


# ---------- checkout ----------


def test_home_delivery_needs_an_address(store, clock):
    result = buyer.post(CHECKOUT, json={"cart_item_ids": ["c3"], "delivery": {SELLER: "ship:hodo_home"},
                                        "shipping_address": {"name": "Laia Puig"}})

    assert result.status_code == 422
    assert result.json()["detail"] == "add the street, postcode and city for home delivery"


def test_a_pickup_point_must_be_chosen(store, clock):
    result = buyer.post(CHECKOUT, json={"cart_item_ids": ["c3"], "delivery": {SELLER: "ship:hodo_point"},
                                        "shipping_address": {"name": "Laia Puig"}})

    assert result.status_code == 422
    assert result.json()["detail"] == "choose a pickup point for Marc"


def test_a_shipped_order_needs_the_name_of_the_recipient(store, clock):
    result = buyer.post(CHECKOUT, json={"cart_item_ids": ["c3"], "delivery": {SELLER: "ship:hodo_point"},
                                        "pickup_points": {SELLER: "hodo_point.08001.0"}})

    assert result.status_code == 422
    assert result.json()["detail"] == "add the name of who receives the parcel"


def test_paying_creates_the_shipment_with_its_tracking(store, clock):
    checkout = buy_fridge({"delivery": {SELLER: "ship:hodo_point"}, "pickup_points": {SELLER: "hodo_point.08001.1"},
                           "shipping_address": {"name": "Laia Puig", "phone": "+34 600 000 000"}})

    order = buyer.get(f"/api/marketplace/orders/{checkout['order_ids'][0]}").json()
    shipment = order["shipment"]
    assert order["shipping_method"] == "ship:hodo_point" and order["shipping_cents"] == 369
    assert shipment["carrier_name"] == "HoDo Point (TEST)" and shipment["service"] == "pickup_point"
    assert shipment["tracking_number"].startswith("HDP-")
    assert shipment["point"]["id"] == "hodo_point.08001.1"
    assert shipment["status"] == "label_created" and shipment["can_ship"] is True
    assert shipment["recipient"] == {"name": "Laia Puig", "phone": "+34 600 000 000"}


def test_no_tracking_before_the_payment(store, gateway, monkeypatch, clock):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_123")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test_secret")
    checkout = buy_fridge({"delivery": {SELLER: "ship:hodo_home"}, "shipping_address": HOME_ADDRESS})

    order = buyer.get(f"/api/marketplace/orders/{checkout['order_ids'][0]}").json()
    assert order["status"] == "pending"
    assert order["shipment"]["status"] is None and order["shipment"]["events"] == []

    payload, headers = signed(intent_event("payment_intent.succeeded", checkout, amount=checkout["total_cents"],
                                           amount_received=checkout["total_cents"]))
    assert buyer.post("/api/marketplace/stripe/webhook", content=payload, headers=headers).status_code == 200
    order = buyer.get(f"/api/marketplace/orders/{checkout['order_ids'][0]}").json()
    assert order["shipment"]["status"] == "label_created"


# ---------- seller: sales, label, drop-off ----------


def test_the_seller_sees_the_sale_without_the_buyers_address(store, clock):
    checkout = buy_fridge({"delivery": {SELLER: "ship:hodo_home"}, "shipping_address": HOME_ADDRESS})

    sales = seller.get("/api/marketplace/sales").json()["sales"]

    assert [sale["order_id"] for sale in sales] == checkout["order_ids"]
    assert sales[0]["shipment"]["recipient"] == {"name": "Laia Puig"}
    assert buyer.get("/api/marketplace/sales").json()["sales"] == []


@pytest.mark.parametrize(("file_format", "media_type", "magic"),
                         [("png", "image/png", b"\x89PNG"), ("pdf", "application/pdf", b"%PDF")])
def test_only_the_seller_gets_the_label(store, clock, file_format, media_type, magic):
    order_id = buy_fridge({"delivery": {SELLER: "ship:hodo_locker"}, "pickup_points": {SELLER: "hodo_locker.08001.0"},
                           "shipping_address": {"name": "Laia Puig"}})["order_ids"][0]

    label = seller.get(f"/api/marketplace/sales/{order_id}/label.{file_format}")

    assert label.status_code == 200
    assert label.headers["content-type"] == media_type
    assert label.content.startswith(magic)
    assert buyer.get(f"/api/marketplace/sales/{order_id}/label.{file_format}").status_code == 403


def test_a_local_pickup_sale_has_no_label(store, clock):
    order_id = buy_fridge({"delivery": {SELLER: "pickup"}})["order_ids"][0]

    assert seller.get(f"/api/marketplace/sales/{order_id}").json()["shipment"] is None
    assert seller.get(f"/api/marketplace/sales/{order_id}/label.png").status_code == 409
    assert seller.post(f"/api/marketplace/sales/{order_id}/ship").status_code == 409


def test_the_tracking_moves_on_after_the_drop_off(store, clock):
    order_id = buy_fridge({"delivery": {SELLER: "ship:hodo_point"}, "pickup_points": {SELLER: "hodo_point.08001.0"},
                           "shipping_address": {"name": "Laia Puig"}})["order_ids"][0]

    clock["ms"] += 60_000
    shipped = seller.post(f"/api/marketplace/sales/{order_id}/ship").json()["shipment"]
    assert shipped["status"] == "dropped_off" and shipped["can_ship"] is False

    def status():
        return buyer.get(f"/api/marketplace/orders/{order_id}").json()["shipment"]["status"]

    clock["ms"] += STEP
    assert status() == "in_transit"
    clock["ms"] += STEP
    assert status() == "ready_for_pickup"
    # At a pickup point it stays there until the buyer collects it with the code.
    clock["ms"] += 10 * STEP
    assert status() == "ready_for_pickup"
    code = buyer.get(f"/api/marketplace/orders/{order_id}").json()["pickup"]["code"]
    assert seller.post("/api/marketplace/shipping/collect", json={"order_id": order_id, "code": code}).status_code == 200
    assert status() == "delivered"
    events = buyer.get(f"/api/marketplace/orders/{order_id}").json()["shipment"]["events"]
    assert [event["code"] for event in events] == [
        "label_created", "dropped_off", "in_transit", "ready_for_pickup", "delivered",
    ]


def test_home_delivery_goes_out_for_delivery(store, clock):
    order_id = buy_fridge({"delivery": {SELLER: "ship:hodo_home"}, "shipping_address": HOME_ADDRESS})["order_ids"][0]
    seller.post(f"/api/marketplace/sales/{order_id}/ship")

    clock["ms"] += 2 * STEP
    assert buyer.get(f"/api/marketplace/orders/{order_id}").json()["shipment"]["status"] == "out_for_delivery"


def test_dropping_off_twice_keeps_the_first_time(store, clock):
    order_id = buy_fridge({"delivery": {SELLER: "ship:hodo_home"}, "shipping_address": HOME_ADDRESS})["order_ids"][0]
    seller.post(f"/api/marketplace/sales/{order_id}/ship")
    first = store.orders[order_id]["shipment"]["shipped_at"]

    clock["ms"] += STEP
    seller.post(f"/api/marketplace/sales/{order_id}/ship")

    assert store.orders[order_id]["shipment"]["shipped_at"] == first


def test_another_user_cannot_ship_the_sale(store, clock):
    order_id = buy_fridge({"delivery": {SELLER: "ship:hodo_home"}, "shipping_address": HOME_ADDRESS})["order_ids"][0]

    assert buyer.post(f"/api/marketplace/sales/{order_id}/ship").status_code == 403


def test_the_test_step_can_be_shortened(monkeypatch):
    monkeypatch.setenv("SHIPPING_TEST_STEP_SECONDS", "5")
    assert shipping.step_ms() == 5000
    monkeypatch.setenv("SHIPPING_TEST_STEP_SECONDS", "nonsense")
    assert shipping.step_ms() == STEP


# ---------- label ----------


def test_code128_has_start_checksum_and_stop():
    modules = shipping_label.code128_modules("HDH123")

    # Start B + 6 characters + checksum: 6 bars/spaces each; the stop has 7.
    assert len(modules) == 6 * 8 + 7
    assert modules[:6] == [2, 1, 1, 2, 1, 4]  # start code B
    assert sum(modules) == 11 * 8 + 13


def test_the_label_shows_the_carrier_colour():
    order = {"order_id": "abc", "seller_name": "Marc", "shipment": shipping.new_shipment(
        "abc", "ship:hodo_locker", "small", {"name": "Laia"},
        shipping.pickup_points("hodo_locker", "08001")[0], "080xx")}

    image = shipping_label.render(order)

    assert image.size == (600, 900)
    assert image.getpixel((5, 5)) == shipping.CARRIERS["hodo_locker"]["colour"]
