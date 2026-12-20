"""Sponsored campaigns (#96): API, isolation, dates, budgets and ranking."""

from __future__ import annotations

import copy
import datetime as dt
import json
import pathlib

import pytest
from fastapi.testclient import TestClient

import campaigns
import firebase_store
import notifications_service
import partner_products
import partner_store
from index import app
from jwt_helpers import bearer, make_token
from marketplace_fakes import FakePartnerStore
from test_forum_store import Db

API = "/api/partner/campaigns"
NOW = dt.datetime(2026, 12, 15, 12, 0, tzinfo=dt.timezone.utc)
NOW_MS = int(NOW.timestamp() * 1000)


def client_for(uid, **claims):
    return TestClient(app, headers=bearer(make_token(sub=uid, **claims)))


user = client_for("user-1")
volta = client_for("volta-staff", role="partner", partner_id="voltacasa")
nord = client_for("nord-staff", role="partner", partner_id="nordhome")
admin = client_for("admin-1", role="admin")
viewer = client_for("volta-viewer", role="partner_viewer", partner_id="voltacasa")
editor = client_for("volta-editor", role="partner_editor", partner_id="voltacasa")


def product(partner_id, sku, **fields):
    tier = 3 if partner_id == "voltacasa" else 2
    doc = {
        "partner_id": partner_id,
        "partner_name": partner_id.title(),
        "partner_tier": tier,
        "sku": sku,
        "title": f"Product {sku}",
        "brand": "Bosch",
        "model": "M1",
        "category": "washing machine",
        "description": "",
        "price_cents": 39900,
        "stock": 3,
        "image_url": None,
        "sponsored": False,
        "created_at": 1,
    }
    doc.update(fields)
    return f"{partner_id}_{sku}", doc


@pytest.fixture
def store(monkeypatch):
    fake = FakePartnerStore(
        partners={
            "voltacasa": {"name": "VoltaCasa", "partner_tier": 3, "active": True, "status": "approved"},
            "nordhome": {"name": "NordHome", "partner_tier": 2, "active": True, "status": "approved"},
        },
        products=dict([
            product("voltacasa", "WASH", title="Aurora washing machine", partner_tier=1, created_at=1),
            product("voltacasa", "OVEN", title="Aurora oven", category="oven", partner_tier=2,
                    created_at=2, sponsored=True),
            product("nordhome", "DRY", title="Nord dryer", category="dryer", partner_tier=3, created_at=3),
        ]),
    )
    monkeypatch.setattr(campaigns, "get_store", lambda: fake)
    monkeypatch.setattr(partner_products, "get_store", lambda: fake)
    monkeypatch.setattr(campaigns, "now_ms", lambda: NOW_MS)
    return fake


def payload(**overrides):
    data = {
        "name": "Winter promo",
        "products": ["voltacasa_WASH"],
        "start_date": "2026-12-14",
        "end_date": "2026-12-20",
        "daily_budget_cents": 1000,
        "cost_per_click_cents": 50,
        "status": "active",
    }
    data.update(overrides)
    return data


def create_campaign(client=volta, **overrides):
    return client.post(API, json=payload(**overrides))


def search(store, monkeypatch):
    db = Db()
    for product_id, doc in store.products.items():
        db.docs[f"partner_products/{product_id}"] = copy.deepcopy(doc)
    monkeypatch.setattr(firebase_store, "get_firestore_client", lambda: db)
    return firebase_store.search_marketplace("", "all", None, None, None, None, None, 20)["items"]


def by_id(items, product_id):
    return next(item for item in items if item["id"] == product_id)


# ---------- partner endpoints ----------


def test_create_list_edit_and_pause_my_campaign(store):
    created = create_campaign()

    assert created.status_code == 201
    body = created.json()
    assert body["partner_id"] == "voltacasa" and body["partner_name"] == "VoltaCasa"
    assert body["products"] == ["voltacasa_WASH"]
    assert body["status"] == "active" and body["active"] is True
    assert body["daily_budget_cents"] == 1000 and body["budget_remaining_cents"] == 1000
    campaign_id = body["id"]

    listed = volta.get(API).json()["items"]
    assert [item["id"] for item in listed] == [campaign_id]
    assert volta.get(f"{API}/{campaign_id}").json()["name"] == "Winter promo"

    edited = volta.patch(
        f"{API}/{campaign_id}",
        json={"name": "Winter promo 2", "end_date": "2026-12-24", "daily_budget_cents": 2000},
    )
    assert edited.status_code == 200
    assert edited.json()["name"] == "Winter promo 2"
    assert edited.json()["end_date"] == "2026-12-24" and edited.json()["daily_budget_cents"] == 2000

    paused = volta.post(f"{API}/{campaign_id}/pause")
    assert paused.status_code == 200
    assert paused.json()["status"] == "paused" and paused.json()["active"] is False

    resumed = volta.patch(f"{API}/{campaign_id}", json={"status": "active"})
    assert resumed.status_code == 200 and resumed.json()["active"] is True
    assert [row["id"] for row in volta.get(API, params={"status": "paused"}).json()["items"]] == []
    assert [row["id"] for row in volta.get(API, params={"status": "active"}).json()["items"]] == [
        campaign_id
    ]


def test_a_partner_cannot_touch_another_partners_campaign(store):
    other = create_campaign(
        client=nord,
        products=["nordhome_DRY"],
        name="Nord campaign",
    ).json()
    campaign_id = other["id"]

    assert volta.get(f"{API}/{campaign_id}").status_code == 403
    assert volta.patch(f"{API}/{campaign_id}", json={"status": "paused"}).status_code == 403
    assert volta.post(f"{API}/{campaign_id}/pause").status_code == 403
    assert volta.get(API, params={"partner": "nordhome"}).status_code == 403
    assert volta.get(API).json()["items"] == []
    assert store.campaigns[campaign_id]["status"] == "active"

    # An admin may manage any partner, but must name the partner when creating.
    assert admin.get(f"{API}/{campaign_id}").status_code == 200
    assert admin.post(API, json=payload(products=["nordhome_DRY"])).status_code == 422
    admin_created = admin.post(
        API, json=payload(partner_id="nordhome", products=["nordhome_DRY"])
    )
    assert admin_created.status_code == 201 and admin_created.json()["partner_id"] == "nordhome"


def test_validation_and_permissions(store):
    assert TestClient(app).get(API).status_code == 401
    assert user.get(API).status_code == 403
    assert user.post(API, json=payload()).status_code == 403
    assert viewer.get(API).status_code == 200
    assert viewer.post(API, json=payload()).status_code == 403
    assert editor.post(API, json=payload()).status_code == 201

    assert create_campaign(products=["nordhome_DRY"]).status_code == 422
    assert create_campaign(products=["voltacasa_MISSING"]).status_code == 422
    assert create_campaign(products=[]).status_code == 422
    assert create_campaign(start_date="2026-12-20", end_date="2026-12-14").status_code == 422
    assert create_campaign(daily_budget_cents=-1).status_code == 422
    assert create_campaign(cost_per_click_cents=0).status_code == 422
    assert create_campaign(status="running").status_code == 422
    assert create_campaign(partner_id="nordhome").status_code == 403
    assert volta.post(API, json={**payload(), "partner_tier": 99}).status_code == 422

    created = create_campaign().json()
    assert volta.patch(f"{API}/{created['id']}", json={}).status_code == 422
    assert volta.patch(f"{API}/{created['id']}", json={"start_date": None}).status_code == 422
    assert volta.patch(f"{API}/{created['id']}", json={"products": ["nordhome_DRY"]}).status_code == 422
    assert volta.patch(f"{API}/missing", json={"name": "x"}).status_code == 404
    items = partner_products.list_products(user, partner="voltacasa")["items"]
    assert {product["id"] for product in items} == {"voltacasa_WASH", "voltacasa_OVEN"}


def test_partner_status_and_viewer_are_enforced(store):
    store.partners["voltacasa"]["status"] = "suspended"
    blocked = create_campaign()
    assert blocked.status_code == 403 and "suspended" in blocked.json()["detail"]
    assert volta.get(API).status_code == 200  # reading stays available
    assert partner_products.list_products(user)["items"]  # public catalogue unaffected

    store.partners["voltacasa"]["status"] = "pending"
    assert create_campaign().status_code == 403

    store.partners["voltacasa"]["status"] = "approved"
    created = create_campaign().json()
    store.partners["voltacasa"]["status"] = "suspended"
    assert volta.patch(f"{API}/{created['id']}", json={"name": "No"}).status_code == 403
    assert volta.post(f"{API}/{created['id']}/pause").status_code == 403

    store.partners["voltacasa"]["status"] = "approved"
    assert viewer.patch(f"{API}/{created['id']}", json={"name": "No"}).status_code == 403
    assert viewer.post(f"{API}/{created['id']}/pause").status_code == 403


def test_campaign_status_transitions(store):
    draft = create_campaign(status="draft").json()
    assert draft["active"] is False
    assert volta.post(f"{API}/{draft['id']}/pause").status_code == 409

    ended = create_campaign(status="ended").json()
    assert ended["status"] == "ended" and ended["active"] is False
    assert volta.post(f"{API}/{ended['id']}/pause").status_code == 409
    assert volta.patch(f"{API}/{ended['id']}", json={"name": "Revive"}).status_code == 409

    paused = create_campaign(status="paused").json()
    assert volta.post(f"{API}/{paused['id']}/pause").json()["status"] == "paused"


# ---------- ranking and notifications ----------


def test_an_active_campaign_makes_a_product_sponsored_in_search(store, monkeypatch):
    before = search(store, monkeypatch)
    assert by_id(before, "voltacasa_WASH")["sponsored"] is False
    # Before the campaign the higher-tier dryer ranks above the tier-1 washer.
    assert [item["id"] for item in before].index("nordhome_DRY") < [
        item["id"] for item in before
    ].index("voltacasa_WASH")

    created = create_campaign().json()
    after = search(store, monkeypatch)
    washer = by_id(after, "voltacasa_WASH")
    assert washer["sponsored"] is True and washer["campaign"] == created["id"]
    assert [item["id"] for item in after].index("voltacasa_WASH") < [
        item["id"] for item in after
    ].index("nordhome_DRY")

    catalogue = volta.get("/api/marketplace/products", params={"partner": "voltacasa"}).json()["items"]
    assert next(p for p in catalogue if p["id"] == "voltacasa_WASH")["sponsored"] is True
    assert volta.get("/api/marketplace/products/voltacasa_WASH").json()["campaign"] == created["id"]

    # Pausing stops affecting ranking at once, without a deploy.
    volta.post(f"{API}/{created['id']}/pause")
    paused = search(store, monkeypatch)
    assert by_id(paused, "voltacasa_WASH")["sponsored"] is False
    assert by_id(paused, "voltacasa_WASH")["campaign"] is None
    assert [item["id"] for item in paused].index("nordhome_DRY") < [
        item["id"] for item in paused
    ].index("voltacasa_WASH")


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "paused"},
        {"status": "draft"},
        {"status": "ended"},
        {"status": "active", "start_date": "2026-12-16", "end_date": "2026-12-20"},
        {"status": "active", "start_date": "2026-12-01", "end_date": "2026-12-14"},
    ],
)
def test_only_active_in_date_campaigns_rank(store, monkeypatch, overrides):
    created = create_campaign(**overrides).json()
    if overrides["status"] == "active" and overrides["end_date"] == "2026-12-14":
        assert created["status"] == "ended" and created["active"] is False
    else:
        assert created["active"] is False

    items = search(store, monkeypatch)
    washer = by_id(items, "voltacasa_WASH")
    assert washer["sponsored"] is False and washer["campaign"] is None


def test_daily_budget_left_controls_sponsorship(store, monkeypatch):
    created = create_campaign(daily_budget_cents=100, cost_per_click_cents=50).json()
    campaign_id = created["id"]

    store.clicks_today = {campaign_id: 1}
    one_click = volta.get(f"{API}/{campaign_id}").json()
    assert one_click["active"] is True
    assert one_click["clicks_today"] == 1
    assert one_click["spent_today_cents"] == 50 and one_click["budget_remaining_cents"] == 50
    assert by_id(search(store, monkeypatch), "voltacasa_WASH")["sponsored"] is True

    store.clicks_today = {campaign_id: 2}
    exhausted = volta.get(f"{API}/{campaign_id}").json()
    assert exhausted["active"] is False
    assert exhausted["spent_today_cents"] == 100 and exhausted["budget_remaining_cents"] == 0
    assert by_id(search(store, monkeypatch), "voltacasa_WASH")["sponsored"] is False


def test_static_sponsored_flag_keeps_working_for_unmanaged_products(store, monkeypatch):
    items = search(store, monkeypatch)
    oven = by_id(items, "voltacasa_OVEN")
    assert oven["sponsored"] is True and oven["campaign"] is None

    # A campaign governs the products it references, even when paused.
    created = create_campaign(products=["voltacasa_OVEN"], status="paused").json()
    oven = by_id(search(store, monkeypatch), "voltacasa_OVEN")
    assert oven["sponsored"] is False and oven["campaign"] is None

    create_campaign(products=["voltacasa_OVEN"], status="active")
    oven = by_id(search(store, monkeypatch), "voltacasa_OVEN")
    assert oven["sponsored"] is True and oven["campaign"] != created["id"]


def test_sponsored_notification_follows_active_campaigns(store):
    store.products.pop("voltacasa_OVEN")
    created = create_campaign().json()

    items = notifications_service._sponsored({"uid": "u1"}, NOW_MS, [], [], "en")

    assert [item["kind"] for item in items] == ["sponsored"]
    assert items[0]["target"]["product"]["id"] == "voltacasa_WASH"
    assert items[0]["target"]["product"]["campaign"] == created["id"]

    volta.post(f"{API}/{created['id']}/pause")
    assert notifications_service._sponsored({"uid": "u1"}, NOW_MS, [], [], "en") == []


# ---------- Firestore store and configuration ----------


def test_partner_store_campaign_crud_and_clicks(monkeypatch):
    db = Db()
    monkeypatch.setattr(firebase_store, "get_firestore_client", lambda: db)

    campaign_id = partner_store.create_campaign(
        {"partner_id": "voltacasa", "status": "active", "products": ["voltacasa_WASH"]}
    )
    assert partner_store.get_campaign(campaign_id)["id"] == campaign_id
    assert [row["id"] for row in partner_store.list_campaigns("voltacasa")] == [campaign_id]
    assert partner_store.list_campaigns("nordhome") == []

    partner_store.update_campaign(campaign_id, {"status": "paused"})
    assert partner_store.get_campaign(campaign_id)["status"] == "paused"
    assert partner_store.get_campaign("missing") is None

    db.docs["partner_stats/a"] = {
        "date": "2026-12-15", "campaign": campaign_id, "click": 2, "impression": 80,
    }
    db.docs["partner_stats/b"] = {
        "date": "2026-12-15", "campaign": campaign_id, "click": 3, "impression": 90,
    }
    db.docs["partner_stats/c"] = {
        "date": "2026-12-14", "campaign": campaign_id, "click": 7, "impression": 70,
    }
    db.docs["partner_stats/d"] = {
        "date": "2026-12-15", "campaign": None, "click": 5, "impression": 50,
    }

    assert partner_store.today_clicks("2026-12-15") == {campaign_id: 5}


def test_firestore_rules_and_indexes_cover_campaigns():
    root = pathlib.Path(__file__).resolve().parent.parent
    rules = (root / "firestore.rules").read_text()
    assert "match /campaigns/{id}" in rules
    assert "match /campaigns/{id} {\n      allow read, write: if false;" in rules

    indexes = json.loads((root / "firestore.indexes.json").read_text())["indexes"]
    campaign_indexes = [index for index in indexes if index["collectionGroup"] == "campaigns"]
    assert campaign_indexes
    assert {field["fieldPath"] for field in campaign_indexes[0]["fields"]} >= {
        "partner_id", "status", "created_at"
    }
