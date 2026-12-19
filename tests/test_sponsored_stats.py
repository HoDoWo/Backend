"""Sponsored statistics (#97): ingestion, aggregation, filters, CSV, isolation."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

import sponsored_stats
from index import app
from jwt_helpers import bearer, make_token

PARTNERS = {"voltacasa": "VoltaCasa", "nordhome": "NordHome"}


class FakeStatsStore:
    """In-memory aggregate rows; ``record`` mirrors the Firestore increments."""

    def __init__(self, partners=None, docs=None):
        self.partners = dict(PARTNERS if partners is None else partners)
        self.docs = list(docs or [])

    def partner_name_map(self):
        return {name.lower(): partner_id for partner_id, name in self.partners.items()}

    def record(self, rows):
        for row in rows:
            doc = {
                "partner_id": row["partner_id"],
                "date": row["date"],
                "product_id": row["product_id"],
                "campaign": row.get("campaign"),
            }
            doc[row["type"]] = 1
            self.docs.append(doc)

    def read(self, partner_id, start, end):
        return [
            doc
            for doc in self.docs
            if doc["partner_id"] == partner_id and start <= doc["date"] <= end
        ]


@pytest.fixture
def store(monkeypatch):
    fake = FakeStatsStore()
    monkeypatch.setattr(sponsored_stats, "get_store", lambda: fake)
    return fake


def now_ms():
    return int(time.time() * 1000)


def event(**overrides):
    row = {
        "type": "impression",
        "product_id": "voltacasa_VOL-1",
        "partner": "VoltaCasa",
        "campaign": "spring",
        "surface": "search",
        "timestamp": now_ms(),
    }
    row.update(overrides)
    return row


def client(uid="user-1", **claims):
    return TestClient(app, headers=bearer(make_token(sub=uid, **claims)))


partner = client("volta-staff", role="partner", partner_id="voltacasa")
other = client("nord-staff", role="partner", partner_id="nordhome")
user = client("user-1")


# ---------- ingestion ----------

def test_events_require_authentication():
    response = TestClient(app).post("/api/events", json={"events": [event()]})
    assert response.status_code == 401


def test_a_batch_is_attributed_to_the_named_partner(store):
    response = user.post("/api/events", json={"events": [event(), event(type="click")]})

    assert response.status_code == 200
    assert response.json() == {"accepted": 2, "rejected": 0}
    stats = partner.get("/api/partner/stats").json()
    assert stats["partner_id"] == "voltacasa"
    assert stats["totals"]["impressions"] == 1
    assert stats["totals"]["clicks"] == 1


def test_a_partner_id_is_preferred_over_the_name(store):
    user.post("/api/events", json={"events": [event(partner_id="nordhome", partner="Whatever")]})

    assert partner.get("/api/partner/stats").json()["totals"]["impressions"] == 0
    assert other.get("/api/partner/stats").json()["totals"]["impressions"] == 1


def test_a_malformed_batch_is_rejected(store):
    response = user.post(
        "/api/events",
        json={"events": [event(type="view"), event(), event(product_id="")]},
    )

    assert response.status_code == 422
    assert partner.get("/api/partner/stats").json()["totals"]["impressions"] == 0


def test_old_and_future_events_are_skipped(store):
    old = now_ms() - 8 * 24 * 60 * 60 * 1000
    future = now_ms() + 2 * 24 * 60 * 60 * 1000

    response = user.post("/api/events", json={"events": [event(timestamp=old), event(timestamp=future)]})

    assert response.json() == {"accepted": 0, "rejected": 2}
    assert partner.get("/api/partner/stats").json()["totals"]["impressions"] == 0


def test_no_personal_data_is_stored(store):
    user.post("/api/events", json={"events": [event()]})

    assert store.docs
    assert all("uid" not in doc and "user" not in doc for doc in store.docs)


def test_more_than_the_batch_limit_is_refused(store):
    response = user.post("/api/events", json={"events": [event() for _ in range(201)]})
    assert response.status_code == 422


# ---------- aggregation ----------

def test_ctr_and_leads(store):
    user.post(
        "/api/events",
        json={
            "events": [
                event(),
                event(),
                event(type="click"),
                event(type="add_to_cart"),
                event(type="checkout"),
            ]
        },
    )

    totals = partner.get("/api/partner/stats").json()["totals"]
    assert totals["impressions"] == 2
    assert totals["clicks"] == 1
    assert totals["ctr"] == 0.5
    assert totals["leads"] == 2


def test_products_and_campaigns_are_ranked(store):
    user.post(
        "/api/events",
        json={
            "events": [
                event(product_id="voltacasa_VOL-1", campaign="spring"),
                event(product_id="voltacasa_VOL-2", campaign="summer"),
                event(product_id="voltacasa_VOL-2", campaign="summer"),
                event(product_id="voltacasa_VOL-2", campaign="summer", type="click"),
            ]
        },
    )

    stats = partner.get("/api/partner/stats").json()
    assert [row["product_id"] for row in stats["products"]] == ["voltacasa_VOL-2", "voltacasa_VOL-1"]
    assert stats["products"][0]["impressions"] == 2
    assert stats["products"][0]["ctr"] == 0.5
    assert [row["campaign"] for row in stats["campaigns"]] == ["summer", "spring"]


def test_an_unknown_partner_name_is_not_attributed(store):
    response = user.post("/api/events", json={"events": [event(partner="Mystery Vendor")]})

    assert response.json() == {"accepted": 1, "rejected": 0}
    assert partner.get("/api/partner/stats").json()["totals"]["impressions"] == 0
    assert other.get("/api/partner/stats").json()["totals"]["impressions"] == 0


# ---------- filters and isolation ----------

def test_partners_only_see_their_own_numbers(store):
    user.post(
        "/api/events",
        json={"events": [event(), event(product_id="nordhome_NOR-1", partner="NordHome")]},
    )

    voltacasa = partner.get("/api/partner/stats").json()
    nordhome = other.get("/api/partner/stats").json()

    assert voltacasa["totals"]["impressions"] == 1
    assert [row["product_id"] for row in voltacasa["products"]] == ["voltacasa_VOL-1"]
    assert nordhome["totals"]["impressions"] == 1
    assert [row["product_id"] for row in nordhome["products"]] == ["nordhome_NOR-1"]


def test_date_filters_are_inclusive(store):
    store.docs = [
        {"partner_id": "voltacasa", "date": "2026-12-01", "product_id": "p1", "campaign": None, "impression": 5},
        {"partner_id": "voltacasa", "date": "2026-12-10", "product_id": "p1", "campaign": None, "impression": 2},
        {"partner_id": "voltacasa", "date": "2026-12-20", "product_id": "p1", "campaign": None, "impression": 7},
    ]

    stats = partner.get("/api/partner/stats", params={"from": "2026-12-09", "to": "2026-12-10"}).json()

    assert stats["from"] == "2026-12-09" and stats["to"] == "2026-12-10"
    assert stats["totals"]["impressions"] == 2


def test_a_bad_date_format_is_refused(store):
    response = partner.get("/api/partner/stats", params={"from": "01/12/2026"})
    assert response.status_code == 422


def test_a_range_longer_than_a_year_is_refused(store):
    response = partner.get("/api/partner/stats", params={"from": "2024-01-01", "to": "2026-01-01"})
    assert response.status_code == 422


def test_reading_stats_needs_a_partner_account(store):
    assert user.get("/api/partner/stats").status_code == 403


# ---------- CSV ----------

def test_csv_exports_the_same_numbers_and_only_this_partner(store):
    store.docs = [
        {"partner_id": "voltacasa", "date": "2026-12-10", "product_id": "p1", "campaign": "spring",
         "impression": 4, "click": 1, "add_to_cart": 1},
        {"partner_id": "nordhome", "date": "2026-12-10", "product_id": "p9", "campaign": None,
         "impression": 99},
    ]

    response = partner.get("/api/partner/stats.csv", params={"from": "2026-12-10", "to": "2026-12-10"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    lines = response.text.strip().splitlines()
    assert lines[0] == "product_id,campaign,impressions,clicks,ctr,add_to_cart,checkout,leads"
    assert lines[1] == "p1,spring,4,1,0.25,1,0,1"
    assert "p9" not in response.text
