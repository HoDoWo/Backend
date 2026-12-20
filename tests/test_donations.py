"""Donations (#20): PaymentIntent creation, history and Stripe webhook.

Stripe is never called: creation is faked, while webhooks are signed here with
the test secret and verified by the real Stripe SDK.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient

import checkout_service
import donations_service
import stripe_gateway
from index import app
from jwt_helpers import bearer, make_token
from marketplace_fakes import FakeStore

WEBHOOK = "/api/marketplace/stripe/webhook"
WEBHOOK_SECRET = "whsec_test_secret"
DONOR = "donor-1"
OTHER = "other-1"

donor = TestClient(app, headers=bearer(make_token(sub=DONOR)))
other = TestClient(app, headers=bearer(make_token(sub=OTHER)))


class FakeGateway:
    def __init__(self):
        self.calls: list[dict] = []

    def create_payment_intent(self, **kwargs):
        self.calls.append(kwargs)
        number = len(self.calls)
        return {"id": f"pi_{number}", "client_secret": f"pi_{number}_secret_abc"}


class FakeDonationStore:
    def __init__(self):
        self.donations: dict[str, dict] = {}

    def save_donation(self, donation):
        self.donations[donation["donation_id"]] = dict(donation)

    def get_donation(self, donation_id):
        donation = self.donations.get(donation_id)
        return dict(donation) if donation else None

    def update_donation(self, donation_id, fields):
        self.donations[donation_id].update(fields)

    def list_donations(self, uid):
        return [dict(d) for d in self.donations.values() if d["uid"] == uid]


@pytest.fixture
def store(monkeypatch):
    fake = FakeDonationStore()
    monkeypatch.setattr(donations_service, "get_store", lambda: fake)
    return fake


@pytest.fixture
def gateway(monkeypatch):
    fake = FakeGateway()
    monkeypatch.setattr(donations_service, "get_gateway", lambda: fake)
    return fake


@pytest.fixture
def webhook_store(monkeypatch):
    """The shared webhook claims events in the marketplace store."""
    fake = FakeStore()
    monkeypatch.setattr(checkout_service, "get_store", lambda: fake)
    return fake


@pytest.fixture
def stripe_on(monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_123")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.delenv("STRIPE_CURRENCY", raising=False)


@pytest.fixture
def stripe_off(monkeypatch):
    for name in ("STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "STRIPE_CURRENCY"):
        monkeypatch.delenv(name, raising=False)


def signed(event: dict, secret: str = WEBHOOK_SECRET) -> tuple[bytes, dict]:
    payload = json.dumps(event).encode()
    timestamp = int(time.time())
    signature = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return payload, {"Stripe-Signature": f"t={timestamp},v1={signature}", "Content-Type": "application/json"}


def post_webhook(event: dict, secret: str = WEBHOOK_SECRET):
    payload, headers = signed(event, secret)
    return TestClient(app).post(WEBHOOK, content=payload, headers=headers)


def intent_event(event_type: str, donation: dict, event_id: str = "evt_donation_1", **overrides) -> dict:
    intent = {
        "id": donation["payment_intent_id"],
        "object": "payment_intent",
        "amount": donation["amount_cents"],
        "amount_received": donation["amount_cents"],
        "currency": donation["currency"],
        "metadata": {"kind": "donation", "donation_id": donation["donation_id"], "uid": DONOR},
    }
    intent.update(overrides)
    return {"id": event_id, "object": "event", "type": event_type, "data": {"object": intent}}


def start_donation(amount_cents: int = 500) -> dict:
    response = donor.post("/api/donations", json={"amount_cents": amount_cents})
    assert response.status_code == 201, response.text
    return response.json()


# ---------- creation ----------

def test_a_donation_starts_a_payment_intent_and_stays_pending(store, gateway, stripe_on):
    body = start_donation(500)

    assert body["amount_cents"] == 500
    assert body["currency"] == "eur"
    assert body["client_secret"].endswith("_secret_abc")
    call = gateway.calls[0]
    assert call["amount_cents"] == 500 and call["currency"] == "eur"
    assert call["metadata"]["kind"] == "donation"
    assert call["metadata"]["donation_id"] == body["donation_id"]
    assert store.donations[body["donation_id"]]["status"] == "pending"


def test_amount_limits_are_enforced(store, gateway, stripe_on):
    assert donor.post("/api/donations", json={"amount_cents": 99}).status_code == 422
    assert donor.post("/api/donations", json={"amount_cents": 50_001}).status_code == 422
    assert gateway.calls == []


def test_unknown_fields_are_refused(store, gateway, stripe_on):
    response = donor.post("/api/donations", json={"amount_cents": 500, "total_cents": 1})
    assert response.status_code == 422


def test_without_stripe_the_donation_is_unavailable(store, gateway, stripe_off):
    assert donor.post("/api/donations", json={"amount_cents": 500}).status_code == 503


def test_donations_need_a_signed_in_user(store, gateway, stripe_on):
    assert TestClient(app).post("/api/donations", json={"amount_cents": 500}).status_code == 401


# ---------- history ----------

def test_history_only_shows_the_users_own_donations(store, gateway, stripe_on):
    start_donation(500)
    other.post("/api/donations", json={"amount_cents": 1000})

    mine = donor.get("/api/donations").json()["donations"]
    theirs = other.get("/api/donations").json()["donations"]

    assert len(mine) == 1 and mine[0]["amount_cents"] == 500
    assert len(theirs) == 1 and theirs[0]["amount_cents"] == 1000


# ---------- webhook ----------

def test_a_paid_donation_is_marked_paid(store, gateway, stripe_on, webhook_store):
    body = start_donation(500)
    donation = store.donations[body["donation_id"]]

    response = post_webhook(intent_event("payment_intent.succeeded", donation))

    assert response.status_code == 200
    assert store.donations[body["donation_id"]]["status"] == "paid"
    assert store.donations[body["donation_id"]]["paid_at"]


def test_an_amount_mismatch_never_marks_the_donation_paid(store, gateway, stripe_on, webhook_store):
    body = start_donation(500)
    donation = store.donations[body["donation_id"]]

    post_webhook(intent_event("payment_intent.succeeded", donation, amount=1, amount_received=1))

    assert store.donations[body["donation_id"]]["status"] == "pending"


def test_a_failed_donation_can_be_retried(store, gateway, stripe_on, webhook_store):
    body = start_donation(500)
    donation = store.donations[body["donation_id"]]

    post_webhook(intent_event("payment_intent.payment_failed", donation))
    assert store.donations[body["donation_id"]]["status"] == "failed"

    post_webhook(intent_event("payment_intent.succeeded", donation, event_id="evt_donation_2"))
    assert store.donations[body["donation_id"]]["status"] == "paid"


def test_a_duplicate_event_is_not_applied_twice(store, gateway, stripe_on, webhook_store):
    body = start_donation(500)
    donation = store.donations[body["donation_id"]]
    event = intent_event("payment_intent.succeeded", donation)

    first = post_webhook(event).json()
    second = post_webhook(event).json()

    assert first["handled"] is True
    assert second.get("duplicate") is True
    assert store.donations[body["donation_id"]]["status"] == "paid"


def test_a_donation_never_becomes_a_marketplace_order(store, gateway, stripe_on, webhook_store):
    body = start_donation(500)
    donation = store.donations[body["donation_id"]]

    post_webhook(intent_event("payment_intent.succeeded", donation))

    assert webhook_store.orders == {}
