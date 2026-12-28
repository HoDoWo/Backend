"""Partner tier entitlements and seller-portal feature restrictions."""

from __future__ import annotations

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
_BOSCH_TIER = sellers._registered_companies[COMPANY]["partner_tier"]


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
    sellers._registered_companies[COMPANY]["partner_tier"] = _BOSCH_TIER
    seller_telemetry.reset()
    sellers._company_products.clear()
    sellers._company_orders.clear()
    sellers._company_brands.clear()


def set_tier(tier: int) -> None:
    sellers._registered_companies[COMPANY]["partner_tier"] = tier


def seed_sales_and_ai_events() -> None:
    now = dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    sellers._company_products[COMPANY] = [
        {
            "id": "p1",
            "sku": "BSH-1",
            "title": "Drain pump",
            "category": "Pumps",
            "stock": 10,
            "price": 30.0,
            "sales": 2,
            "status": "Active",
        }
    ]
    sellers._company_orders[COMPANY] = [
        {
            "id": "o1",
            "sku": "BSH-1",
            "part_needed": "Drain pump",
            "total": 30.0,
            "status": "Delivered",
            "created_at": now,
        }
    ]
    for event_type in ("product_view", "ai_diagnostic", "ai_match"):
        response = client.post(
            "/api/sellers/telemetry",
            json={"company_id": COMPANY, "event_type": event_type, "product_id": "p1", "sku": "BSH-1", "session_id": "s1"},
            headers=_AUTH,
        )
        assert response.status_code == 201, response.text


def test_login_returns_tier_entitlements():
    response = client.post(
        "/api/sellers/login",
        json={"email": "marcus.vance@bsh-distribution.de", "password": "Password123!"},
    )
    assert response.status_code == 200, response.text
    company = response.json()["company"]
    assert company["partner_tier"] == 1
    assert company["commission_pct"] == 0.05
    assert company["benefits"]["analytics"] is True
    assert company["benefits"]["ai_diagnostic_demand"] is True
    assert "ai_diagnostic_demand" in company["features"]

    tier2 = client.post(
        "/api/sellers/login",
        json={"email": "elena.rostova@apexappliancespares.com", "password": "Password123!"},
    )
    assert tier2.status_code == 200, tier2.text
    apex = tier2.json()["company"]
    assert apex["partner_tier"] == 2
    assert apex["commission_pct"] == 0.03
    assert apex["benefits"]["analytics"] is True
    assert apex["benefits"]["ai_diagnostic_demand"] is False
    assert "ai_diagnostic_demand" not in apex["features"]


def test_entitlements_endpoint_reports_company_plan():
    response = client.get("/api/sellers/entitlements", headers=_AUTH)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["company_id"] == COMPANY
    assert body["partner_tier"] == 1
    assert body["plan"]["monthly_price_usd"] == 199
    assert body["benefits"]["overview"] is True
    assert body["benefits"]["analytics"] is True
    assert body["benefits"]["ai_diagnostic_demand"] is True


def test_analytics_is_forbidden_for_tier_3():
    set_tier(3)
    response = client.get(
        "/api/sellers/analytics",
        params={"company_id": COMPANY},
        headers=_AUTH,
    )
    assert response.status_code == 403
    assert "Tier 3" in response.json()["detail"]

    entitlements = client.get("/api/sellers/entitlements", headers=_AUTH).json()
    assert entitlements["benefits"]["overview"] is False
    assert entitlements["benefits"]["analytics"] is False
    assert entitlements["benefits"]["ai_diagnostic_demand"] is False
    assert entitlements["benefits"]["inventory"] is True
    assert entitlements["benefits"]["orders"] is True


def test_tier_2_analytics_redacts_all_ai_demand_metrics():
    set_tier(2)
    seed_sales_and_ai_events()

    response = client.get(
        "/api/sellers/analytics",
        params={"company_id": COMPANY},
        headers=_AUTH,
    )
    assert response.status_code == 200, response.text
    body = response.json()

    # Tier 2 keeps basic analytics but loses AI diagnostic demand.
    assert body["ai_demand_restricted"] is True
    assert body["kpis"]["gmv"] == 30.0
    assert body["kpis"]["total_orders"] == 1
    assert body["total_ai_diagnostics"] == 0
    assert body["total_ai_matches"] == 0
    assert body["kpis"]["ai_diagnostics"] == 0
    assert body["kpis"]["ai_matches"] == 0
    assert body["kpis"]["ai_matched_orders"] == 0
    assert body["kpis"]["ai_matched_share"] == 0.0
    assert body["kpis"]["ai_matched_delta_pp"] is None
    assert body["kpis"]["ai_matched_sparkline"] == [0.0] * len(body["series"])
    assert all(point["ai_matches"] == 0 for point in body["series"])
    assert all(row["ai_matches"] == 0 for row in body["top_skus"])


def test_tier_1_analytics_keeps_ai_demand_metrics():
    set_tier(1)
    seed_sales_and_ai_events()

    response = client.get(
        "/api/sellers/analytics",
        params={"company_id": COMPANY},
        headers=_AUTH,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ai_demand_restricted"] is False
    assert body["kpis"]["ai_diagnostics"] == 1
    assert body["kpis"]["ai_matches"] == 1
    assert body["kpis"]["ai_matched_share"] == 100.0


def test_patch_tier_updates_commission_and_benefits():
    for tier, commission, analytics, ai_demand in (
        (2, 0.03, True, False),
        (3, 0.01, False, False),
        (1, 0.05, True, True),
    ):
        response = client.patch(
            f"/api/sellers/companies/{COMPANY}/tier",
            params={"tier": tier},
            headers=_AUTH,
        )
        assert response.status_code == 200, response.text
        company = response.json()["company"]
        assert company["partner_tier"] == tier
        assert company["commission_pct"] == commission
        assert company["benefits"]["analytics"] is analytics
        assert company["benefits"]["ai_diagnostic_demand"] is ai_demand
