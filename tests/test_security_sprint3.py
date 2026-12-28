"""Fixes of the Sprint 3 security review and OWASP ZAP scan (#277)."""

from __future__ import annotations


import pytest
from fastapi.testclient import TestClient

import auth
import reviews_service
import seller_auth
import seller_telemetry
from endpoints import sellers
from index import app
from jwt_helpers import bearer, make_token

client = TestClient(app)
COMPANY = "bosch-home-appliances"
DEMO_EMAIL = "marcus.vance@bsh-distribution.de"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    """In-memory seller stores, no Firestore, empty login counters."""
    monkeypatch.setattr(sellers, "_db", lambda: None)
    monkeypatch.setattr(seller_telemetry, "_db", lambda: None)
    seller_telemetry.reset()
    sellers._login_failures.clear()
    original = {email: dict(seller) for email, seller in sellers._registered_sellers.items()}
    companies = {cid: dict(company) for cid, company in sellers._registered_companies.items()}
    yield
    sellers._login_failures.clear()
    sellers._registered_sellers.clear()
    sellers._registered_sellers.update(original)
    sellers._registered_companies.clear()
    sellers._registered_companies.update(companies)
    seller_telemetry.reset()


def _seller(email: str = DEMO_EMAIL) -> dict:
    return sellers._registered_sellers[email]


def _staff() -> dict:
    staff = {**_seller(), "id": "staff-1", "email": "staff@bsh-distribution.de", "is_admin": False,
             "role": "Catalog"}
    sellers._registered_sellers[staff["email"]] = staff
    return staff


def _session(seller: dict) -> dict[str, str]:
    return bearer(seller_auth.create_seller_token(seller))


# --- Demo administrator: no password in the code -------------------------------

def test_the_demo_administrator_has_no_password_in_the_code(monkeypatch):
    monkeypatch.delenv("HODOWO_DEMO_SELLER_PASSWORD", raising=False)
    assert sellers._demo_seller_password_hash() is None
    _seller()["password_hash"] = sellers._demo_seller_password_hash()

    response = client.post("/api/sellers/login", json={"email": DEMO_EMAIL, "password": "Password123!"})

    assert response.status_code == 401


def test_the_demo_administrator_signs_in_with_the_password_of_the_environment(monkeypatch):
    monkeypatch.setenv("HODOWO_DEMO_SELLER_PASSWORD", "a-long-demo-password")
    _seller()["password_hash"] = sellers._demo_seller_password_hash()

    response = client.post("/api/sellers/login", json={"email": DEMO_EMAIL, "password": "a-long-demo-password"})

    assert response.status_code == 200
    assert response.json()["token"]


def test_a_short_demo_password_is_ignored(monkeypatch):
    monkeypatch.setenv("HODOWO_DEMO_SELLER_PASSWORD", "short")
    assert sellers._demo_seller_password_hash() is None


# --- Sign-in attempts are limited ----------------------------------------------

def test_too_many_wrong_passwords_are_refused_with_429():
    body = {"email": DEMO_EMAIL, "password": "wrong-password"}
    codes = [client.post("/api/sellers/login", json=body).status_code for _ in range(sellers._LOGIN_MAX_FAILURES + 1)]

    assert codes[:-1] == [401] * sellers._LOGIN_MAX_FAILURES
    assert codes[-1] == 429


def test_the_limit_counts_only_wrong_passwords(monkeypatch):
    monkeypatch.setenv("HODOWO_DEMO_SELLER_PASSWORD", "a-long-demo-password")
    _seller()["password_hash"] = sellers._demo_seller_password_hash()
    for _ in range(sellers._LOGIN_MAX_FAILURES - 1):
        client.post("/api/sellers/login", json={"email": DEMO_EMAIL, "password": "wrong"})

    response = client.post("/api/sellers/login", json={"email": DEMO_EMAIL, "password": "a-long-demo-password"})

    assert response.status_code == 200


# --- Seller sessions are not app users -----------------------------------------

@pytest.mark.parametrize("kind", ["seller", "company_review"])
def test_a_seller_portal_token_is_not_an_app_user(kind):
    token = make_token(type=kind)

    response = client.get("/api/marketplace/cart", headers=bearer(token))

    assert response.status_code == 401


def test_an_app_user_token_still_works():
    with pytest.raises(auth.AuthError):
        auth.decode_token(make_token(type="seller"))
    assert auth.decode_token(make_token())["sub"] == "user-123"


# --- Reviews only from buyers -------------------------------------------------

REVIEW = {"company_id": COMPANY, "product_id": "HDW-P-001", "product_type": "part", "author_name": "Ana",
          "rating": 1, "text": "Bad"}


def test_a_review_without_signing_in_is_refused():
    assert client.post("/api/sellers/reviews", json=REVIEW).status_code == 401


def test_a_review_from_someone_who_did_not_buy_is_refused(monkeypatch):
    monkeypatch.setattr(reviews_service, "bought", lambda uid, kind, product: False)

    response = client.post("/api/sellers/reviews", json=REVIEW, headers=bearer(make_token()))

    assert response.status_code == 403


def test_a_buyer_can_review(monkeypatch):
    seen = {}

    def bought(uid, kind, product):
        seen.update(uid=uid, kind=kind, product=product)
        return True

    monkeypatch.setattr(reviews_service, "bought", bought)
    monkeypatch.setattr(sellers, "_save_review_doc", lambda review: None)

    response = client.post("/api/sellers/reviews", json=REVIEW, headers=bearer(make_token()))

    assert response.status_code == 201
    assert seen == {"uid": "user-123", "kind": "part", "product": "HDW-P-001"}


# --- Telemetry only from a signed-in user or the company's sellers -------------

EVENT = {"company_id": COMPANY, "event_type": "checkout", "revenue": 99999, "session_id": "s-1",
         "user_id": "someone-else"}


def test_telemetry_without_signing_in_is_refused():
    assert client.post("/api/sellers/telemetry", json=EVENT).status_code == 401


def test_telemetry_from_another_company_is_refused():
    other = {**_seller(), "id": "other-1", "email": "admin@other.example", "company_id": "other-company"}
    sellers._registered_sellers[other["email"]] = other
    sellers._registered_companies["other-company"] = {"id": "other-company", "status": "verified",
                                                      "verified": True}

    response = client.post("/api/sellers/telemetry", json=EVENT, headers=_session(other))

    assert response.status_code == 403


def test_telemetry_takes_the_user_from_the_token():
    response = client.post("/api/sellers/telemetry", json=EVENT, headers=bearer(make_token()))

    assert response.status_code == 201
    assert response.json()["event"]["user_id"] == "user-123"


def test_the_company_seller_can_send_telemetry():
    response = client.post("/api/sellers/telemetry", json=EVENT, headers=_session(_seller()))

    assert response.status_code == 201


# --- Partner tier: company administrators only ---------------------------------

def test_a_seller_who_is_not_administrator_cannot_change_the_tier():
    response = client.patch(f"/api/sellers/companies/{COMPANY}/tier", params={"tier": 1}, headers=_session(_staff()))

    assert response.status_code == 403


def test_an_administrator_cannot_change_the_tier_of_another_company():
    response = client.patch("/api/sellers/companies/other-company/tier", params={"tier": 1},
                            headers=_session(_seller()))

    assert response.status_code == 403


def test_the_company_administrator_changes_the_tier():
    response = client.patch(f"/api/sellers/companies/{COMPANY}/tier", params={"tier": 2}, headers=_session(_seller()))

    assert response.status_code == 200
    assert response.json()["company"]["partner_tier"] == 2
