"""Collection code and QR: pickup points and lockers, and local pickup (test mode)."""

from __future__ import annotations

from fastapi.testclient import TestClient

import pickup_codes
from index import app
from jwt_helpers import bearer, make_token
from test_cart_delivery import BUYER, NOW, gateway, store  # noqa: F401 - pytest fixtures
from test_shipping import SELLER, STEP, buy_fridge, buyer, clock, seller  # noqa: F401

COLLECT = "/api/marketplace/shipping/collect"
LOCKER = {"delivery": {SELLER: "ship:hodo_locker"}, "pickup_points": {SELLER: "hodo_locker.08001.0"},
          "shipping_address": {"name": "Laia Puig"}}
LOCAL = {"delivery": {SELLER: "pickup"}}
# Anyone signed in can act as the test pickup point terminal: only the code opens it.
point = TestClient(app, headers=bearer(make_token(sub="point-staff")))


def order(order_id: str) -> dict:
    return buyer.get(f"/api/marketplace/orders/{order_id}").json()


def at_the_point(clock) -> str:  # noqa: F811
    order_id = buy_fridge(LOCKER)["order_ids"][0]
    seller.post(f"/api/marketplace/sales/{order_id}/ship")
    clock["ms"] += 2 * STEP
    return order_id


# ---------- pickup point / locker ----------


def test_the_code_shows_only_when_the_parcel_is_at_the_point(store, clock):
    order_id = buy_fridge(LOCKER)["order_ids"][0]
    assert order(order_id)["pickup"] == {"kind": "point", "state": "waiting", "code": None, "qr": None, "test": True}

    seller.post(f"/api/marketplace/sales/{order_id}/ship")
    clock["ms"] += 2 * STEP
    pickup = order(order_id)["pickup"]

    assert pickup["state"] == "ready"
    assert len(pickup["code"]) == 6 and pickup["code"].isdigit()
    assert pickup["qr"] == f"HODOWO-PICKUP:{order_id}:{pickup['code']}"
    assert pickup["code"] == store.orders[order_id]["pickup_code"]


def test_the_seller_never_sees_the_code(store, clock):
    order_id = at_the_point(clock)
    code = order(order_id)["pickup"]["code"]

    sale = seller.get(f"/api/marketplace/sales/{order_id}")

    assert "pickup" not in sale.json() and code not in sale.text
    assert all(code not in item.text for item in [seller.get("/api/marketplace/sales")])


def test_scanning_the_qr_delivers_the_parcel(store, clock):
    order_id = at_the_point(clock)
    qr = order(order_id)["pickup"]["qr"]

    result = point.post(COLLECT, json={"order_id": order_id, "code": qr})

    assert result.status_code == 200
    assert result.json() == {"order_id": order_id, "status": "delivered", "collected_at": clock["ms"], "test": True}
    assert order(order_id)["shipment"]["status"] == "delivered"
    assert order(order_id)["pickup"] == {"kind": "point", "state": "collected", "code": None, "qr": None, "test": True}
    assert point.post(COLLECT, json={"order_id": order_id, "code": qr}).status_code == 409


def test_a_parcel_on_its_way_cannot_be_collected(store, clock):
    order_id = buy_fridge(LOCKER)["order_ids"][0]
    code = store.orders[order_id]["pickup_code"]

    result = point.post(COLLECT, json={"order_id": order_id, "code": code})

    assert result.status_code == 409
    assert result.json()["detail"] == "the parcel is not at the pickup point yet"


def test_home_delivery_has_no_code(store, clock):
    order_id = buy_fridge({"delivery": {SELLER: "ship:hodo_home"}, "shipping_address": {
        "name": "Laia Puig", "street": "Carrer Major 5", "zip": "08001", "city": "Barcelona"}})["order_ids"][0]

    assert order(order_id)["pickup"] is None
    assert "pickup_code" not in store.orders[order_id]
    assert point.post(COLLECT, json={"order_id": order_id, "code": "123456"}).status_code == 404


def test_wrong_codes_lock_the_parcel_for_15_minutes(store, clock):
    order_id = at_the_point(clock)
    good = order(order_id)["pickup"]["code"]
    wrong = "000000" if good != "000000" else "111111"

    for left in (4, 3, 2, 1, 0):
        result = point.post(COLLECT, json={"order_id": order_id, "code": wrong})
        assert result.status_code == 422
        assert result.json()["detail"] == {"reason": "wrong_pickup_code", "attempts_left": left}

    locked = point.post(COLLECT, json={"order_id": order_id, "code": good})
    assert locked.status_code == 429
    assert locked.json()["detail"]["reason"] == "pickup_code_locked"

    clock["ms"] += pickup_codes.LOCK_MS
    assert point.post(COLLECT, json={"order_id": order_id, "code": good}).status_code == 200
    assert store.orders[order_id]["pickup_code_failures"] == 0


def test_the_money_waits_for_the_collection(store, clock, monkeypatch):
    import payouts_service
    from test_payouts import FakePayoutStore

    monkeypatch.setattr(payouts_service, "get_store", lambda: FakePayoutStore())
    order_id = at_the_point(clock)
    clock["ms"] += 10 * STEP
    assert seller.get("/api/payouts").json()["pending_cents"] == 12000

    point.post(COLLECT, json={"order_id": order_id, "code": order(order_id)["pickup"]["code"]})

    balance = seller.get("/api/payouts").json()
    assert (balance["pending_cents"], balance["available_cents"]) == (0, 12000)


# ---------- local pickup ----------


def test_a_local_pickup_shows_the_code_from_the_payment(store, clock):
    order_id = buy_fridge(LOCAL)["order_ids"][0]

    pickup = order(order_id)["pickup"]

    assert pickup["kind"] == "local" and pickup["state"] == "ready" and len(pickup["code"]) == 6


def test_the_seller_needs_the_buyers_code_to_hand_over(store, clock):
    order_id = buy_fridge(LOCAL)["order_ids"][0]
    handed_over = f"/api/marketplace/sales/{order_id}/handed-over"
    good = order(order_id)["pickup"]["code"]
    wrong = "000000" if good != "000000" else "111111"

    assert seller.post(handed_over).status_code == 422
    refused = seller.post(handed_over, json={"code": wrong})
    assert refused.status_code == 422 and refused.json()["detail"]["reason"] == "wrong_pickup_code"
    assert store.orders[order_id].get("handed_over_at") is None

    sale = seller.post(handed_over, json={"code": f"{good[:3]} {good[3:]}"}).json()

    assert sale["handed_over_at"] == clock["ms"]
    assert order(order_id)["pickup"]["state"] == "collected" and order(order_id)["pickup"]["code"] is None


def test_the_seller_can_scan_the_qr_instead(store, clock):
    order_id = buy_fridge(LOCAL)["order_ids"][0]

    result = seller.post(f"/api/marketplace/sales/{order_id}/handed-over",
                         json={"code": order(order_id)["pickup"]["qr"]})

    assert result.status_code == 200


def test_orders_paid_before_the_codes_get_one(store, clock):
    order_id = buy_fridge(LOCAL)["order_ids"][0]
    del store.orders[order_id]["pickup_code"]

    code = order(order_id)["pickup"]["code"]

    assert len(code) == 6 and store.orders[order_id]["pickup_code"] == code


def test_a_typed_code_and_a_qr_read_the_same():
    assert pickup_codes.parse("482 913") == "482913"
    assert pickup_codes.parse("HODOWO-PICKUP:order-1:482913") == "482913"
    assert pickup_codes.parse("") == ""
