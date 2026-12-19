"""ShipStation API V2 adapter (sandbox TEST_ key) and partner-order checkout."""

from __future__ import annotations

import base64
import json

import httpx
import pytest
from fastapi.testclient import TestClient

import carrier_gateway
import checkout_service
import config
import shipping
from index import app
from jwt_helpers import bearer, make_token
from marketplace_fakes import FakeStore

BUYER = "buyer-1"
CART = "/api/marketplace/cart"
CHECKOUT = "/api/marketplace/checkout"
RECIPIENT = {
    "name": "Laia Puig",
    "street": "Carrer Major 5",
    "zip": "08001",
    "city": "Barcelona",
    "phone": "+34 600 000 000",
}
PDF_BYTES = b"%PDF-1.4 shipstation sandbox label"
PDF = base64.b64encode(PDF_BYTES).decode()
client = TestClient(app, headers=bearer(make_token(sub=BUYER)))


def use_transport(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        carrier_gateway,
        "_http_client",
        lambda timeout: httpx.Client(transport=transport, timeout=timeout),
    )
    return transport


def clear_shipstation_env(monkeypatch):
    for name in (
        "SHIPSTATION_API_KEY",
        "SHIPSTATION_BASE_URL",
        "SHIPSTATION_CARRIER_ID",
        "SHIPSTATION_SERVICE_CODE",
        "SHIPSTATION_PACKAGE_CODE",
        "SHIPSTATION_DEMO_TRACKING",
    ):
        monkeypatch.delenv(name, raising=False)


def sandbox(monkeypatch, **env):
    clear_shipstation_env(monkeypatch)
    monkeypatch.setenv("CARRIER_MODE", "sandbox")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return config.get_carrier_settings()


def shipstation_handler(seen: dict | None = None):
    """A tiny in-memory ShipStation V2: carriers, label creation, download and tracking."""
    state = seen if seen is not None else {}

    def handler(request: httpx.Request) -> httpx.Response:
        state.setdefault("calls", []).append((request.method, request.url.path))
        state.setdefault("headers", request.headers)
        if request.method == "GET" and request.url.path == "/v2/carriers":
            return httpx.Response(200, json={"carriers": [
                {"carrier_id": "se-123", "carrier_code": "ups", "services": [
                    {"service_code": "ups_ground"},
                    {"service_code": "ups_next_day_air"},
                ]},
                {"carrier_id": "se-999", "carrier_code": "fedex", "services": [
                    {"service_code": "fedex_ground"},
                ]},
            ]})
        if request.method == "POST" and request.url.path == "/v2/labels":
            state["payload"] = json.loads(request.content)
            return httpx.Response(200, json={
                "label_id": "lbl_1",
                "tracking_number": "1Z999AA10123456784",
                "carrier_code": "ups",
                "service_code": "ups_ground",
                "label_download": {
                    "pdf": "https://api.shipstation.com/v2/labels/lbl_1/download",
                },
            })
        if request.method == "GET" and request.url.path == "/v2/labels/lbl_1/download":
            assert request.headers.get("API-Key") == "TEST_shipstation_key"
            return httpx.Response(200, content=PDF_BYTES, headers={"content-type": "application/pdf"})
        if request.method == "GET" and request.url.path == "/v2/labels/lbl_1/track":
            return httpx.Response(200, json={
                "status_code": "DE",
                "events": [
                    {
                        "occurred_at": "2026-12-05T09:00:00Z",
                        "description": "Label created",
                        "city_locality": "Barcelona",
                        "country_code": "ES",
                    },
                    {
                        "occurred_at": "2026-12-06T10:00:00Z",
                        "description": "Delivered to the recipient",
                        "city_locality": "Madrid",
                        "postal_code": "28001",
                        "country_code": "ES",
                        "company_name": "Reception",
                    },
                ],
            })
        return httpx.Response(404, json={"message": "not found"})

    return handler


def test_shipstation_key_must_match_the_carrier_mode(monkeypatch):
    monkeypatch.setenv("CARRIER_MODE", "sandbox")
    monkeypatch.setenv("SHIPSTATION_API_KEY", "PROD_live_key")
    with pytest.raises(config.ConfigurationError, match="sandbox key"):
        config.get_carrier_settings()

    monkeypatch.setenv("CARRIER_MODE", "live")
    monkeypatch.setenv("SHIPSTATION_API_KEY", "TEST_sandbox_key")
    with pytest.raises(config.ConfigurationError, match="live key"):
        config.get_carrier_settings()


def test_shipstation_books_a_label_with_auto_discovered_carrier(monkeypatch):
    settings = sandbox(monkeypatch, SHIPSTATION_API_KEY="TEST_shipstation_key")
    seen: dict = {}
    use_transport(monkeypatch, shipstation_handler(seen))

    booking = carrier_gateway.ShipStationProvider(settings).book(
        order_id="order-1", service=shipping.HOME, size="small",
        recipient={"name": "Laia Puig", "zip": "28001", "city": "Madrid"},
        point=None, sender_zip=None,
    )

    assert booking.provider == "shipstation"
    assert booking.tracking_number == "1Z999AA10123456784"
    assert booking.provider_reference == "lbl_1"
    assert booking.carrier_name == "UPS"
    assert base64.b64decode(booking.label_base64) == PDF_BYTES
    assert booking.events[0]["code"] == shipping.LABEL_CREATED

    # Auto-discovery first, then the label creation and its PDF download.
    assert [call for call in seen["calls"]] == [
        ("GET", "/v2/carriers"),
        ("POST", "/v2/labels"),
        ("GET", "/v2/labels/lbl_1/download"),
    ]
    payload = seen["payload"]
    assert seen["headers"]["API-Key"] == "TEST_shipstation_key"
    assert payload["shipment"]["carrier_id"] == "se-123"
    assert payload["shipment"]["service_code"] == "ups_ground"
    assert payload["label_format"] == "pdf"
    ship_to = payload["shipment"]["ship_to"]
    # The sandbox only has US carriers, so the non-US buyer address is replaced
    # by the configurable US demo recipient.
    assert ship_to["name"] == "Laia Puig"
    assert ship_to["city_locality"] == "Austin"
    assert ship_to["state_province"] == "TX"
    assert ship_to["postal_code"] == "78701"
    assert ship_to["country_code"] == "US"
    assert ship_to["address_line1"] == "200 Congress Ave"
    assert payload["shipment"]["ship_from"]["postal_code"] == "78701"
    # USPS (Stamps.com) rejects a label without an explicit return address.
    assert payload["shipment"]["return_to"] == payload["shipment"]["ship_from"]
    assert payload["shipment"]["return_to"]["name"] == "HoDoWo Team"
    assert payload["shipment"]["packages"][0]["weight"]["unit"] == "kilogram"


def test_shipstation_maps_tracking_events_and_status(monkeypatch):
    settings = sandbox(monkeypatch, SHIPSTATION_API_KEY="TEST_shipstation_key")
    use_transport(monkeypatch, shipstation_handler())

    events = carrier_gateway.ShipStationProvider(settings).tracking(
        {"provider_reference": "lbl_1", "tracking_number": "1Z999AA10123456784"}
    )

    assert [event["code"] for event in events] == [shipping.LABEL_CREATED, shipping.DELIVERED]
    assert events[-1]["description"] == "Delivered to the recipient"
    assert events[-1]["location"] == "Madrid, 28001, ES"
    assert events[0]["location"] == "Barcelona, ES"


def test_shipstation_status_code_is_used_when_there_are_no_events(monkeypatch):
    settings = sandbox(monkeypatch, SHIPSTATION_API_KEY="TEST_shipstation_key")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/labels/lbl_1/track":
            return httpx.Response(200, json={
                "status_code": "DE",
                "status_description": "Delivered",
                "actual_delivery_date": "2026-12-06T10:00:00Z",
                "events": [],
            })
        return httpx.Response(404)

    use_transport(monkeypatch, handler)
    events = carrier_gateway.ShipStationProvider(settings).tracking(
        {"provider_reference": "lbl_1"}
    )

    assert [(event["code"], event["description"]) for event in events] == [
        (shipping.DELIVERED, "Delivered"),
    ]


def test_shipstation_status_without_dates_keeps_the_booking_timestamp(monkeypatch):
    settings = sandbox(monkeypatch, SHIPSTATION_API_KEY="TEST_shipstation_key")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/labels/lbl_1/track":
            # Sandbox tracking can report a status with no date at all.
            return httpx.Response(200, json={"status_code": "AC", "events": []})
        return httpx.Response(404)

    use_transport(monkeypatch, handler)
    events = carrier_gateway.ShipStationProvider(settings).tracking(
        {"provider_reference": "lbl_1", "booked_at": 1700000000000}
    )

    assert [(event["code"], event["at"]) for event in events] == [
        (shipping.LABEL_CREATED, 1700000000000),
    ]


def test_partner_order_books_shipstation_and_tracking_refreshes(monkeypatch):
    sandbox(
        monkeypatch,
        SHIPSTATION_API_KEY="TEST_shipstation_key",
        SHIPSTATION_DEMO_TRACKING="false",
    )
    use_transport(monkeypatch, shipstation_handler())
    shipment = shipping.new_partner_shipment("order-1", "standard", RECIPIENT)

    booked = carrier_gateway.book_for_order({"order_id": "order-1", "shipment": shipment})

    assert booked["provider"] == "shipstation" and booked["mode"] == "sandbox"
    assert booked["tracking_number"] == "1Z999AA10123456784"
    assert booked["provider_reference"] == "lbl_1"
    assert booked["carrier_name"] == "UPS"
    assert base64.b64decode(booked["label"]["base64"]) == PDF_BYTES
    assert booked["tracking_events"][0]["code"] == shipping.LABEL_CREATED

    order = {"order_id": "order-1", "shipment": booked}
    # Tracking resolves the adapter from the provider, not the carrier family.
    assert carrier_gateway.refresh_tracking(order) is True
    assert [event["code"] for event in booked["tracking_events"]] == [
        shipping.LABEL_CREATED, shipping.DELIVERED,
    ]
    assert "tracked_at" in booked


def test_sandbox_booking_advances_the_demo_timeline_without_carrier_scans(monkeypatch):
    sandbox(monkeypatch, SHIPSTATION_API_KEY="TEST_shipstation_key")
    monkeypatch.setenv("SHIPPING_TEST_STEP_SECONDS", "60")
    seen: dict = {}
    use_transport(monkeypatch, shipstation_handler(seen))
    shipment = shipping.new_partner_shipment("order-1", "standard", RECIPIENT)

    booked = carrier_gateway.book_for_order({"order_id": "order-1", "shipment": shipment})

    assert booked["provider"] == "shipstation" and booked["mode"] == "sandbox"
    assert booked["demo_tracking"] is True
    assert "tracking_events" not in booked
    # No remote tracking call: the ShipStation sandbox has no scans to return.
    assert carrier_gateway.refresh_tracking({"order_id": "order-1", "shipment": booked}) is False
    assert ("GET", "/v2/labels/lbl_1/track") not in seen["calls"]

    paid = 1_700_000_000_000
    booked["shipped_at"] = paid
    step = 60 * 1000
    early = shipping.tracking_events(booked, paid, paid + 2 * step)
    assert [event["code"] for event in early] == [
        shipping.LABEL_CREATED, shipping.DROPPED_OFF, shipping.IN_TRANSIT,
        shipping.OUT_FOR_DELIVERY,
    ]
    delivered = shipping.public_shipment(booked, paid, paid + 4 * step)
    assert delivered["status"] == shipping.DELIVERED
    assert delivered["tracking_number"] == "1Z999AA10123456784"
    assert delivered["mode"] == "sandbox"


def test_partner_checkout_keeps_buyer_address_outside_sandbox(monkeypatch):
    clear_shipstation_env(monkeypatch)
    monkeypatch.setenv("CARRIER_MODE", "mock")
    monkeypatch.setenv("SHIPPING_TEST_STEP_SECONDS", "60")
    fake = FakeStore()
    fake.items = {
        ("part", "pump-1"): {
            "title": "Drain pump", "price_cents": 2500, "stock": 5,
            "partner_id": "voltacasa", "partner_name": "VoltaCasa",
        },
    }
    fake.set_cart(BUYER, [
        {"cart_item_id": "c1", "product_type": "part", "product_id": "pump-1", "quantity": 1},
    ])
    monkeypatch.setattr(checkout_service, "get_store", lambda: fake)
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)

    response = client.post(CHECKOUT, json={
        "shipping_address": {"name": "Laia Puig", "zip": "28001", "city": "Madrid"},
    })

    assert response.status_code == 200, response.text
    order = fake.orders[response.json()["order_ids"][0]]
    recipient = order["shipment"]["recipient"]
    # Buyer fields are kept; missing ones come from the configurable demo defaults.
    assert recipient["name"] == "Laia Puig"
    assert recipient["zip"] == "28001" and recipient["city"] == "Madrid"
    assert recipient["province"] == "Madrid"
    assert recipient["street"] == "Carrer de la Prova 5"
    assert recipient["country"] == "ES"


def test_sandbox_keeps_a_us_buyer_address(monkeypatch):
    sandbox(monkeypatch, SHIPSTATION_API_KEY="TEST_shipstation_key")
    recipient = checkout_service._partner_recipient({
        "name": "Ada Lovelace", "street": "1 Main St", "zip": "73301",
        "city": "Austin", "province": "TX", "country": "US", "phone": "+1 512 555 0199",
    })
    assert recipient["name"] == "Ada Lovelace"
    assert recipient["street"] == "1 Main St"
    assert recipient["city"] == "Austin" and recipient["province"] == "TX"
    assert recipient["zip"] == "73301" and recipient["country"] == "US"


def test_partner_order_without_key_falls_back_to_mock(monkeypatch):
    sandbox(monkeypatch)
    shipment = shipping.new_partner_shipment("order-1", "express", RECIPIENT)

    booked = carrier_gateway.book_for_order({"order_id": "order-1", "shipment": shipment})

    assert booked["mode"] == "mock"
    assert booked["fallback_reason"] == "credentials not configured"
    assert booked["tracking_number"] == shipment["tracking_number"]
    assert "provider" not in booked


def test_partner_checkout_books_the_label_and_buyer_sees_the_timeline(monkeypatch):
    sandbox(
        monkeypatch,
        SHIPSTATION_API_KEY="TEST_shipstation_key",
        SHIPSTATION_DEMO_TRACKING="false",
    )
    seen: dict = {}
    use_transport(monkeypatch, shipstation_handler(seen))
    fake = FakeStore()
    fake.items = {
        ("part", "pump-1"): {
            "title": "Drain pump", "price_cents": 2500, "stock": 5,
            "partner_id": "voltacasa", "partner_name": "VoltaCasa",
        },
    }
    fake.set_cart(BUYER, [
        {"cart_item_id": "c1", "product_type": "part", "product_id": "pump-1", "quantity": 1},
    ])
    monkeypatch.setattr(checkout_service, "get_store", lambda: fake)
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)

    response = client.post(CHECKOUT, json={
        "shipping_address": {"name": "Laia Puig", "zip": "28001", "city": "Madrid"},
    })

    assert response.status_code == 200, response.text
    body = response.json()
    order = fake.orders[body["order_ids"][0]]
    assert order["seller_id"] == "voltacasa"
    assert order["shipment"]["provider"] == "shipstation"
    assert order["shipment"]["provider_reference"] == "lbl_1"
    assert order["shipment"]["tracking_number"] == "1Z999AA10123456784"
    assert base64.b64decode(order["shipment"]["label"]["base64"]) == PDF_BYTES
    # The sandbox carriers are US-only: the Spanish buyer address is replaced
    # by the US demo recipient.
    ship_to = seen["payload"]["shipment"]["ship_to"]
    assert ship_to["postal_code"] == "78701" and ship_to["city_locality"] == "Austin"
    assert ship_to["address_line1"] == "200 Congress Ave"
    assert ship_to["country_code"] == "US"

    buyer_view = client.get(f"/api/marketplace/orders/{body['order_ids'][0]}").json()
    shipment = buyer_view["shipment"]
    assert shipment["carrier"] == "shipstation"
    assert shipment["carrier_name"] == "UPS"
    assert shipment["status"] == shipping.DELIVERED
    assert shipment["provider"] == "shipstation"
    assert [event["code"] for event in shipment["events"]] == [
        shipping.LABEL_CREATED, shipping.DELIVERED,
    ]
    # The refreshed events were saved on the order, not only in the response.
    persisted = fake.orders[body["order_ids"][0]]["shipment"]
    assert persisted["tracking_events"][-1]["code"] == shipping.DELIVERED
