"""Store analytics fed by real product views, AI events and order statuses."""

from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient

import seller_telemetry
import seller_auth
from endpoints import sellers
from index import app

COMPANY = "bosch-home-appliances"
client = TestClient(app)
_AUTH: dict[str, str] = {}


@pytest.fixture(autouse=True)
def seller_auth_headers():
    """Sign in as the seeded Bosch administrator for private seller endpoints."""
    seller = sellers._registered_sellers["marcus.vance@bsh-distribution.de"]
    _AUTH.clear()
    _AUTH["Authorization"] = f"Bearer {seller_auth.create_seller_token(seller)}"
    yield
    _AUTH.clear()


@pytest.fixture(autouse=True)
def isolated_store(monkeypatch):
    """Keep analytics tests on the in-memory event and seller stores."""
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


def seed_catalog() -> None:
    sellers._company_products[COMPANY] = [
        {
            "id": "p1",
            "sku": "BSH-1",
            "title": "Drain pump",
            "category": "Pumps",
            "stock": 10,
            "price": 30.0,
            "sales": 4,
            "status": "Active",
        },
        {
            "id": "p2",
            "sku": "BSH-2",
            "title": "Inlet valve",
            "category": "Valves",
            "stock": 5,
            "price": 20.0,
            "sales": 2,
            "status": "Active",
        },
    ]


def seed_orders(*, days_ago: int = 0) -> None:
    created = (dt.datetime.now() - dt.timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S")
    sellers._company_orders[COMPANY] = [
        {
            "id": "o1",
            "sku": "BSH-1",
            "part_needed": "Drain pump",
            "total": 30.0,
            "status": "Dispatched",
            "created_at": created,
        },
        {
            "id": "o2",
            "sku": "BSH-2",
            "part_needed": "Inlet valve",
            "total": 20.0,
            "status": "Delivered",
            "created_at": created,
        },
    ]


def analytics(range_key: str = "30d") -> dict:
    response = client.get(
        "/api/sellers/analytics",
        params={"company_id": COMPANY, "range": range_key},
        headers=_AUTH,
    )
    assert response.status_code == 200, response.text
    return response.json()


def post_event(**fields) -> None:
    response = client.post(
        "/api/sellers/telemetry", json={"company_id": COMPANY, **fields}, headers=_AUTH
    )
    assert response.status_code == 201, response.text


def test_analytics_uses_real_orders_and_catalog():
    seed_catalog()
    seed_orders()

    body = analytics()

    assert body["range"]["key"] == "30d"
    assert body["kpis"]["gmv"] == 50.0
    assert body["kpis"]["total_orders"] == 2
    assert body["kpis"]["fulfilled_orders"] == 2
    assert body["kpis"]["average_order_value"] == 25.0
    assert body["total_skus"] == 2
    assert body["top_skus"][0]["sku"] == "BSH-1"
    assert body["top_skus"][0]["revenue"] == 30.0
    # No telemetry was recorded, so views, sessions and AI events stay at zero.
    assert body["kpis"]["product_views"] == 0
    assert body["kpis"]["unique_sessions"] == 0
    assert body["kpis"]["ai_diagnostics"] == 0
    assert body["total_views"] == 0


def test_product_views_sessions_and_ai_matches_come_from_telemetry():
    seed_catalog()
    seed_orders()

    post_event(event_type="product_view", session_id="s1", product_id="p1", sku="BSH-1")
    post_event(event_type="product_view", session_id="s1", product_id="p2", sku="BSH-2")
    post_event(event_type="ai_diagnostic", session_id="s1")
    post_event(event_type="ai_match", session_id="s1", product_id="p1", sku="BSH-1")

    body = analytics()

    assert body["kpis"]["product_views"] == 2
    assert body["kpis"]["viewed_skus"] == 2
    assert body["kpis"]["unique_sessions"] == 1
    assert body["total_views"] == 2
    # Both viewed SKUs sold in the period.
    assert body["kpis"]["catalog_conversion"] == 100.0
    assert body["kpis"]["ai_diagnostics"] == 1
    assert body["kpis"]["ai_matches"] == 1
    assert body["kpis"]["ai_matched_share"] == 100.0
    assert body["total_ai_diagnostics"] == 1
    assert body["total_ai_matches"] == 1

    rows = {row["sku"]: row for row in body["top_skus"]}
    assert rows["BSH-1"]["views"] == 1
    assert rows["BSH-1"]["ai_matches"] == 1


def test_analytics_filters_by_range():
    seed_catalog()
    seed_orders(days_ago=40)

    assert analytics("7d")["kpis"]["total_orders"] == 0
    assert analytics("90d")["kpis"]["total_orders"] == 2


def test_order_status_change_records_return_and_warranty_events():
    seed_catalog()
    seed_orders()

    response = client.patch(
        "/api/sellers/orders/o1",
        params={"company_id": COMPANY},
        json={"status": "Returned"},
        headers=_AUTH,
    )
    assert response.status_code == 200, response.text
    assert response.json()["order"]["status"] == "Returned"

    body = analytics()
    assert body["quality"]["returned_orders"] == 1
    assert body["quality"]["return_rate"] == 50.0
    assert body["quality"]["warranty_escalations"] == 0

    response = client.patch(
        "/api/sellers/orders/o2",
        params={"company_id": COMPANY},
        json={"status": "Warranty Escalation"},
        headers=_AUTH,
    )
    assert response.status_code == 200, response.text

    body = analytics()
    assert body["quality"]["warranty_escalations"] == 1
    assert body["quality"]["returned_orders"] == 1

    events = seller_telemetry.list_events(
        COMPANY,
        int((dt.datetime.now() - dt.timedelta(minutes=5)).timestamp() * 1000),
        int((dt.datetime.now() + dt.timedelta(minutes=5)).timestamp() * 1000),
    )
    kinds = {event["event_type"] for event in events}
    assert "return_request" in kinds
    assert "warranty_escalation" in kinds


def test_dispatch_endpoint_keeps_working_without_a_body():
    seed_catalog()
    seed_orders()

    response = client.patch(
        "/api/sellers/orders/o1", params={"company_id": COMPANY}, headers=_AUTH
    )
    assert response.status_code == 200, response.text
    assert response.json()["order"]["status"] == "Dispatched"
