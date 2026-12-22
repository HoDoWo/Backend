"""Orders & fulfilment API: real KPI aggregates, labels and tracking data."""

from __future__ import annotations

import base64
import datetime as dt

import pytest
from fastapi.testclient import TestClient

import seller_auth
import seller_telemetry
from endpoints import sellers
from index import app

COMPANY = "bosch-home-appliances"
client = TestClient(app)
_AUTH: dict[str, str] = {}


@pytest.fixture(autouse=True)
def seller_auth_headers():
    seller = sellers._registered_sellers["marcus.vance@bsh-distribution.de"]
    _AUTH.clear()
    _AUTH["Authorization"] = f"Bearer {seller_auth.create_seller_token(seller)}"
    yield
    _AUTH.clear()


@pytest.fixture(autouse=True)
def isolated_store(monkeypatch):
    monkeypatch.setattr(sellers, "_db", lambda: None)
    monkeypatch.setattr(seller_telemetry, "_db", lambda: None)
    seller_telemetry.reset()
    sellers._company_products.clear()
    sellers._company_orders.clear()
    sellers._company_brands.clear()
    yield
    seller_telemetry.reset()
    sellers._company_products.clear()
    sellers._company_orders.clear()
    sellers._company_brands.clear()


def seed_orders() -> None:
    today = dt.datetime.now().replace(second=0, microsecond=0)
    yesterday = today - dt.timedelta(days=1)
    sellers._company_orders[COMPANY] = [
        {
            "id": "o-pending",
            "customer": "Munich Field Tech",
            "part_needed": "Drain pump",
            "sku": "BSH-1",
            "total": 38.5,
            "status": "Pending Dispatch",
            "fulfillment_channel": "hodowo_direct",
            "destination": "Munich, DE",
            "created_at": today.isoformat(timespec="seconds"),
        },
        {
            "id": "o-shipped",
            "customer": "Augsburg Hub",
            "part_needed": "Inlet valve",
            "sku": "BSH-2",
            "total": 19.0,
            "status": "Shipped",
            "fulfillment_channel": "self_ship",
            "carrier": "SEUR",
            "tracking_number": "SEUR-123",
            "created_at": yesterday.isoformat(timespec="seconds"),
        },
        {
            "id": "o-delivered",
            "customer": "Nuremberg Partner",
            "part_needed": "Door gasket",
            "sku": "BSH-3",
            "total": 42.0,
            "status": "Delivered",
            "fulfillment_channel": "hodowo_direct",
            "carrier": "GLS",
            "tracking_number": "GLS-456",
            "created_at": (today - dt.timedelta(days=2)).isoformat(timespec="seconds"),
        },
        {
            "id": "o-returned",
            "customer": "Ulm Collective",
            "part_needed": "Inlet valve",
            "sku": "BSH-2",
            "total": 19.0,
            "status": "Returned",
            "fulfillment_channel": "self_ship",
            "carrier": "Correos",
            "tracking_number": "COR-789",
            "return_reason": "Wrong series",
            "created_at": (today - dt.timedelta(days=3)).isoformat(timespec="seconds"),
        },
    ]


def test_orders_summary_is_computed_from_real_orders():
    seed_orders()

    response = client.get(
        "/api/sellers/orders", params={"company_id": COMPANY}, headers=_AUTH
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert [order["id"] for order in body["orders"]] == [
        "o-pending",
        "o-shipped",
        "o-delivered",
        "o-returned",
    ]
    summary = body["summary"]
    assert summary["total"] == 4
    assert summary["counts"] == {
        "all": 4,
        "pending": 1,
        "shipped": 1,
        "delivered": 1,
        "returned": 1,
    }
    assert summary["values"]["all"] == 118.5
    assert summary["pending_value"] == 38.5
    assert summary["return_rate"] == 25.0
    assert summary["fulfillment"] == {"hodowo_direct": 2, "self_ship": 2}

    shipped = next(order for order in body["orders"] if order["id"] == "o-shipped")
    assert shipped["status_key"] == "shipped"
    assert shipped["status_label"] == "Shipped"
    assert shipped["fulfillment_label"] == "Self-Ship"
    assert shipped["carrier"] == "SEUR"
    assert "SEUR-123" in shipped["tracking_url"]


def test_patch_order_accepts_status_carrier_and_tracking():
    seed_orders()

    response = client.patch(
        "/api/sellers/orders/o-pending",
        params={"company_id": COMPANY},
        json={
            "status": "Shipped",
            "carrier": "DHL",
            "tracking_number": "DHL-999",
            "expected_delivery": "Tomorrow, 12:00",
        },
        headers=_AUTH,
    )
    assert response.status_code == 200, response.text
    order = response.json()["order"]
    assert order["status"] == "Shipped"
    assert order["status_key"] == "shipped"
    assert order["carrier"] == "DHL"
    assert order["tracking_number"] == "DHL-999"
    assert order["expected_delivery"] == "Tomorrow, 12:00"
    assert order["shipped_at"]

    stored = client.get(
        "/api/sellers/orders/o-pending",
        params={"company_id": COMPANY},
        headers=_AUTH,
    ).json()["order"]
    assert stored["carrier"] == "DHL"
    assert stored["tracking_url"]


def test_order_detail_is_company_scoped_and_normalised():
    seed_orders()

    missing = client.get(
        "/api/sellers/orders/o-missing",
        params={"company_id": COMPANY},
        headers=_AUTH,
    )
    assert missing.status_code == 404

    detail = client.get(
        "/api/sellers/orders/o-returned",
        params={"company_id": COMPANY},
        headers=_AUTH,
    )
    assert detail.status_code == 200, detail.text
    order = detail.json()["order"]
    assert order["status_key"] == "returned"
    assert order["return_reason"] == "Wrong series"
    assert order["carrier"] == "Correos"


def test_orders_require_an_active_seller_session():
    seed_orders()

    list_without_auth = client.get(
        "/api/sellers/orders", params={"company_id": COMPANY}
    )
    assert list_without_auth.status_code == 401

    patch_without_auth = client.patch(
        "/api/sellers/orders/o-pending",
        params={"company_id": COMPANY},
        json={"status": "Shipped"},
    )
    assert patch_without_auth.status_code == 401


def test_partner_order_shows_the_carrier_timeline_and_label():
    seed_orders()
    label_pdf = b"%PDF-1.4 shipstation sandbox label"
    today = dt.datetime.now().replace(second=0, microsecond=0)
    sellers._company_orders[COMPANY].append(
        {
            "id": "o-shipstation",
            "customer": "buyer-1",
            "items": [{"title": "Drain pump", "product_id": "p1", "quantity": 1}],
            "total_cents": 2990,
            "status": "paid",
            "paid_at": int(today.timestamp() * 1000),
            "created_at": today.isoformat(timespec="seconds"),
            "shipment": {
                "carrier": "shipstation",
                "carrier_name": "UPS",
                "service": "home",
                "tracking_number": "1Z999AA10123456784",
                "provider": "shipstation",
                "provider_reference": "lbl_1",
                "label": {
                    "base64": base64.b64encode(label_pdf).decode(),
                    "content_type": "application/pdf",
                },
                "tracking_events": [
                    {
                        "code": "label_created",
                        "at": int(today.timestamp() * 1000),
                        "description": "Label created",
                    },
                    {
                        "code": "delivered",
                        "at": int(today.timestamp() * 1000) + 60_000,
                        "description": "Delivered to the recipient",
                        "location": "Madrid, 28001, ES",
                    },
                ],
            },
        }
    )

    detail = client.get(
        "/api/sellers/orders/o-shipstation",
        params={"company_id": COMPANY},
        headers=_AUTH,
    )
    assert detail.status_code == 200, detail.text
    order = detail.json()["order"]
    assert order["status_key"] == "delivered"
    assert order["status_label"] == "Delivered"
    assert order["carrier"] == "UPS"
    assert order["tracking_number"] == "1Z999AA10123456784"
    assert order["has_label"] is True
    assert order["tracking_status"] == "delivered"
    assert [event["code"] for event in order["tracking_events"]] == [
        "label_created",
        "delivered",
    ]
    assert order["tracking_events"][-1]["description"] == "Delivered to the recipient"
    assert order["tracking_events"][-1]["location"] == "Madrid, 28001, ES"
    assert order["tracking_events"][-1]["at_label"]

    label = client.get(
        "/api/sellers/orders/o-shipstation/label",
        params={"company_id": COMPANY, "file_format": "pdf"},
        headers=_AUTH,
    )
    assert label.status_code == 200
    assert label.headers["content-type"].startswith("application/pdf")
    assert label.content == label_pdf
    assert 'filename="label-' in label.headers["content-disposition"]
    assert ".pdf" in label.headers["content-disposition"]

    anonymous = client.get(
        "/api/sellers/orders/o-shipstation/label",
        params={"company_id": COMPANY},
    )
    assert anonymous.status_code == 401

    no_label = client.get(
        "/api/sellers/orders/o-pending/label",
        params={"company_id": COMPANY},
        headers=_AUTH,
    )
    assert no_label.status_code == 409


def test_list_carriers_exposes_shipstation_and_delivery_companies():
    response = client.get(
        "/api/sellers/carriers", params={"company_id": COMPANY}, headers=_AUTH
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["mode"] in {"mock", "sandbox", "live"}
    assert "shipstation_configured" in body
    keys = {item["key"] for item in body["carriers"]}
    assert {"gls", "ups", "dhl", "seur", "correos", "shipstation"}.issubset(keys)


def test_patch_order_switches_fulfillment_channel_and_recognizes_ups():
    seed_orders()

    response = client.patch(
        "/api/sellers/orders/o-pending",
        params={"company_id": COMPANY},
        json={
            "fulfillment_channel": "self_ship",
            "carrier": "UPS",
            "tracking_number": "1Z999AA10123456784",
            "status": "Shipped",
        },
        headers=_AUTH,
    )
    assert response.status_code == 200, response.text
    order = response.json()["order"]
    assert order["fulfillment_channel"] == "self_ship"
    assert order["fulfillment_label"] == "Self-Ship"
    assert order["carrier"] == "UPS"
    assert order["carrier_key"] == "ups"
    assert "ups.com" in order["tracking_url"]


def test_book_label_creates_managed_or_self_ship_shipment(monkeypatch):
    seed_orders()
    monkeypatch.setenv("CARRIER_MODE", "mock")

    managed = client.post(
        "/api/sellers/orders/o-pending/book-label",
        params={"company_id": COMPANY},
        json={"service": "standard"},
        headers=_AUTH,
    )
    assert managed.status_code == 200, managed.text
    order = managed.json()["order"]
    assert order["fulfillment_channel"] == "hodowo_direct"
    assert order["tracking_number"].startswith("SS")
    assert order["has_label"] is True

    self_ship = client.post(
        "/api/sellers/orders/o-shipped/book-label",
        params={"company_id": COMPANY},
        json={"carrier": "GLS"},
        headers=_AUTH,
    )
    assert self_ship.status_code == 200, self_ship.text
    gls_order = self_ship.json()["order"]
    assert gls_order["fulfillment_channel"] == "self_ship"
    assert gls_order["carrier_key"] == "gls"
    assert gls_order["has_label"] is True
