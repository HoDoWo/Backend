"""Seller identity verification: corporate email, OTP, domain and admin approval."""

from __future__ import annotations

import copy

import pytest
from fastapi.testclient import TestClient

import seller_auth
from endpoints import sellers
from index import app

BOSCH = "bosch-home-appliances"
APEX = "apex-appliance-spares"
client = TestClient(app)

BASE_REGISTRATION = {
    "company_name": "Bosch Home Appliances",
    "classification": "oem",
    "vat_id": "DE123456789",
    "warehouse_location": "Munich Depot",
    "phone": "+49 89 000",
    "contact_name": "New Colleague",
    "password": "S3curePassword!",
}


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch):
    """Reset seller/company/challenge stores and never touch Firestore."""
    monkeypatch.setattr(sellers, "_db", lambda: None)
    monkeypatch.setenv("HODOWO_ENV", "dev")
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("VERCEL_ENV", raising=False)
    original_companies = copy.deepcopy(sellers._registered_companies)
    original_sellers = copy.deepcopy(sellers._registered_sellers)
    sellers._registration_challenges.clear()
    sellers._registration_attempts.clear()
    yield
    sellers._registered_companies.clear()
    sellers._registered_companies.update(copy.deepcopy(original_companies))
    sellers._registered_sellers.clear()
    sellers._registered_sellers.update(copy.deepcopy(original_sellers))
    sellers._registration_challenges.clear()
    sellers._registration_attempts.clear()


def admin_headers() -> dict[str, str]:
    seller = sellers._registered_sellers["marcus.vance@bsh-distribution.de"]
    return {"Authorization": f"Bearer {seller_auth.create_seller_token(seller)}"}


def start(email: str, **overrides) -> dict:
    payload = {**BASE_REGISTRATION, "email": email, **overrides}
    response = client.post("/api/sellers/register/start", json=payload)
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["dev_code"], "local development must expose the OTP"
    return body


def verify(started: dict, code: str | None = None) -> dict:
    response = client.post(
        "/api/sellers/register/verify",
        json={
            "registration_id": started["registration_id"],
            "code": code or started["dev_code"],
        },
    )
    return response


def test_consumer_and_disposable_email_domains_are_rejected():
    assert seller_auth.is_corporate_email("person@bosch.com")
    assert not seller_auth.is_corporate_email("person@gmail.com")
    assert not seller_auth.is_corporate_email("person@mailinator.com")
    assert not seller_auth.is_corporate_email("not-an-email")

    response = client.post(
        "/api/sellers/register/start",
        json={**BASE_REGISTRATION, "email": "person@gmail.com"},
    )
    assert response.status_code == 422
    assert "corporate work email" in response.json()["detail"]


def test_verified_companies_only_in_autocomplete():
    pending = {
        "id": "comp-pending",
        "legal_name": "Unverified Parts Ltd",
        "status": "pending_domain",
        "verified": False,
        "vat_id": "DE000000000",
    }
    sellers._registered_companies["comp-pending"] = pending

    response = client.get("/api/sellers/companies")
    assert response.status_code == 200
    ids = {company["id"] for company in response.json()["companies"]}
    assert BOSCH in ids
    assert "comp-pending" not in ids


def test_domain_match_requires_admin_approval_then_activates_seller():
    started = start("new.colleague@bsh-distribution.de", company_id=BOSCH)
    assert started["verification_path"] == "admin_approval"

    response = verify(started)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "pending_admin_approval"
    seller_id = body["seller"]["id"]

    # Login is blocked until an administrator approves the account.
    login = client.post(
        "/api/sellers/login",
        json={"email": "new.colleague@bsh-distribution.de", "password": "S3curePassword!"},
    )
    assert login.status_code == 403
    assert login.json()["detail"]["status"] == "pending_admin_approval"

    headers = admin_headers()
    approvals = client.get("/api/sellers/approvals", headers=headers)
    assert approvals.status_code == 200, approvals.text
    assert seller_id in {row["id"] for row in approvals.json()["approvals"]}

    approved = client.post(
        f"/api/sellers/approvals/{seller_id}/approve", headers=headers
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["seller"]["status"] == "active"

    login = client.post(
        "/api/sellers/login",
        json={"email": "new.colleague@bsh-distribution.de", "password": "S3curePassword!"},
    )
    assert login.status_code == 200, login.text
    assert login.json()["token"]
    assert login.json()["company"]["id"] == BOSCH


def test_unlisted_domain_goes_to_manual_review():
    started = start("person@unlisted-parts.com", company_id=BOSCH)
    assert started["verification_path"] == "manual_review"

    response = verify(started)
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "pending_review"


def test_duplicate_registration_is_rejected():
    response = client.post(
        "/api/sellers/register/start",
        json={
            **BASE_REGISTRATION,
            "email": "marcus.vance@bsh-distribution.de",
            "company_id": BOSCH,
        },
    )
    assert response.status_code == 409


def test_wrong_code_is_counted_and_does_not_create_seller():
    started = start("new.colleague@bsh-distribution.de", company_id=BOSCH)
    wrong = "000000" if started["dev_code"] != "000000" else "111111"

    response = verify(started, code=wrong)
    assert response.status_code == 400
    challenge = sellers._registration_challenges[started["registration_id"]]
    assert challenge["attempts"] == 1
    assert not sellers._find_seller_by_email("new.colleague@bsh-distribution.de")


def test_new_company_activates_after_dns_txt_verification(monkeypatch):
    async def fake_vat(_vat_id: str) -> dict:
        return {"supported": True, "valid": True, "country": "DE", "vat_number": "123456789"}

    monkeypatch.setattr(seller_auth, "validate_vat", fake_vat)

    started = start("founder@newco-parts.com", company_name="NewCo Parts")
    assert started["verification_path"] == "domain_verification"

    response = verify(started)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "pending_domain"
    verification = body["verification"]
    assert verification["company_status"] == "pending_domain"
    assert verification["record_name"].startswith("_hodowo-challenge.")
    assert verification["record_value"].startswith("hodowo-verify=")

    company_id = verification["company_id"]
    company = sellers._registered_companies[company_id]
    assert company["verified"] is False

    # The record is not published yet: verification must fail without activating.
    missing = client.post(
        f"/api/sellers/companies/{company_id}/domain/check",
        json={"domain": "newco-parts.com", "token": verification["token"]},
    )
    assert missing.status_code == 422
    assert sellers._registered_companies[company_id]["status"] == "pending_domain"

    monkeypatch.setattr(seller_auth, "verify_domain_txt", lambda domain, token: True)
    checked = client.post(
        f"/api/sellers/companies/{company_id}/domain/check",
        json={"domain": "newco-parts.com", "token": verification["token"]},
    )
    assert checked.status_code == 200, checked.text
    assert checked.json()["company"]["status"] == "verified"
    assert checked.json()["activated_sellers"][0]["status"] == "active"

    login = client.post(
        "/api/sellers/login",
        json={"email": "founder@newco-parts.com", "password": "S3curePassword!"},
    )
    assert login.status_code == 200, login.text
    assert login.json()["company"]["id"] == company_id


def test_invalid_vat_keeps_new_company_in_manual_review(monkeypatch):
    async def invalid_vat(_vat_id: str) -> dict:
        return {"supported": True, "valid": False, "country": "DE"}

    monkeypatch.setattr(seller_auth, "validate_vat", invalid_vat)

    started = start("founder@bad-vat-parts.com", company_name="Bad VAT Parts")
    response = verify(started)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["verification"]["company_status"] == "pending_review"

    company_id = body["verification"]["company_id"]
    monkeypatch.setattr(seller_auth, "verify_domain_txt", lambda domain, token: True)
    checked = client.post(
        f"/api/sellers/companies/{company_id}/domain/check",
        json={"domain": "bad-vat-parts.com", "token": body["verification"]["token"]},
    )
    assert checked.status_code == 200, checked.text
    assert checked.json()["company"]["status"] == "pending_review"
    assert checked.json()["activated_sellers"] == []


def test_private_seller_endpoints_require_a_token_and_scope_company():
    anonymous = client.get("/api/sellers/products", params={"company_id": BOSCH})
    assert anonymous.status_code == 401

    headers = admin_headers()
    own = client.get("/api/sellers/products", params={"company_id": BOSCH}, headers=headers)
    assert own.status_code == 200, own.text

    other = client.get("/api/sellers/products", params={"company_id": APEX}, headers=headers)
    assert other.status_code == 403

    # Omitting company_id falls back to the session company instead of a default.
    implicit = client.get("/api/sellers/products", headers=headers)
    assert implicit.status_code == 200, implicit.text


def test_password_hashes_are_salted_and_legacy_plaintext_still_logs_in():
    first = seller_auth.hash_password("Password123!")
    second = seller_auth.hash_password("Password123!")
    assert first != second
    assert first.startswith("pbkdf2_sha256$")
    assert seller_auth.verify_password("Password123!", first)
    assert not seller_auth.verify_password("wrong", first)
    assert seller_auth.verify_password("Password123!", "Password123!")

    legacy = {
        "id": "9999",
        "company_id": BOSCH,
        "full_name": "Legacy Seller",
        "email": "legacy@bsh-distribution.de",
        "phone": "",
        "role": "Parts Specialist",
        "password": "Password123!",
        "status": "active",
        "is_admin": False,
    }
    sellers._registered_sellers[legacy["email"]] = legacy

    response = client.post(
        "/api/sellers/login",
        json={"email": legacy["email"], "password": "Password123!"},
    )
    assert response.status_code == 200, response.text
    stored = sellers._registered_sellers[legacy["email"]]
    assert stored["password_hash"].startswith("pbkdf2_sha256$")
    assert "password" not in stored


def test_pending_seller_can_resume_domain_verification(monkeypatch):
    async def fake_vat(_vat_id: str) -> dict:
        return {"supported": True, "valid": True, "country": "DE"}

    monkeypatch.setattr(seller_auth, "validate_vat", fake_vat)
    started = start("founder@resume-parts.com", company_name="Resume Parts")
    response = verify(started)
    assert response.status_code == 201, response.text

    resumed = client.post(
        "/api/sellers/register/resume",
        json={"email": "founder@resume-parts.com", "password": "S3curePassword!"},
    )
    assert resumed.status_code == 200, resumed.text
    body = resumed.json()
    assert body["status"] == "pending_domain"
    assert body["verification"]["token"] == response.json()["verification"]["token"]
    assert body["verification"]["record_name"].startswith("_hodowo-challenge.")

    wrong = client.post(
        "/api/sellers/register/resume",
        json={"email": "founder@resume-parts.com", "password": "wrong-password"},
    )
    assert wrong.status_code == 401


def test_admin_invitation_activates_on_registration():
    headers = admin_headers()
    invited = client.post(
        "/api/sellers/invitations",
        json={"email": "invited.colleague@bsh-distribution.de", "full_name": "Invited Colleague"},
        headers=headers,
    )
    assert invited.status_code == 201, invited.text
    assert invited.json()["invitation"]["email"] == "invited.colleague@bsh-distribution.de"

    started = start("invited.colleague@bsh-distribution.de", company_id=BOSCH)
    assert started["verification_path"] == "invitation"

    response = verify(started)
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "active"

    login = client.post(
        "/api/sellers/login",
        json={"email": "invited.colleague@bsh-distribution.de", "password": "S3curePassword!"},
    )
    assert login.status_code == 200, login.text


def test_non_admin_cannot_invite_or_approve():
    seller = {
        "id": "8888",
        "company_id": BOSCH,
        "full_name": "Regular Seller",
        "email": "regular@bsh-distribution.de",
        "phone": "",
        "role": "Parts Specialist",
        "password_hash": seller_auth.hash_password("Password123!"),
        "status": "active",
        "is_admin": False,
    }
    sellers._registered_sellers[seller["email"]] = seller
    headers = {"Authorization": f"Bearer {seller_auth.create_seller_token(seller)}"}

    invite = client.post(
        "/api/sellers/invitations",
        json={"email": "someone@bsh-distribution.de"},
        headers=headers,
    )
    assert invite.status_code == 403
    assert client.get("/api/sellers/approvals", headers=headers).status_code == 403


def test_registration_rate_limit_blocks_after_repeated_attempts():
    email = "person@rate-limit-parts.com"
    for _ in range(sellers._REGISTRATION_MAX_PER_EMAIL):
        started = start(email)
        assert started["registration_id"]
    response = client.post(
        "/api/sellers/register/start",
        json={**BASE_REGISTRATION, "email": email},
    )
    assert response.status_code == 429


def test_dev_code_is_hidden_on_production_deployments(monkeypatch):
    monkeypatch.delenv("HODOWO_ENV", raising=False)
    monkeypatch.setenv("VERCEL_ENV", "production")
    response = client.post(
        "/api/sellers/register/start",
        json={**BASE_REGISTRATION, "email": "person@production-parts.com"},
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert "dev_code" not in body
    assert body["email_configured"] is False
    assert body["email_sent"] is False


def test_dev_code_is_returned_on_preview_deployments(monkeypatch):
    monkeypatch.delenv("HODOWO_ENV", raising=False)
    monkeypatch.setenv("VERCEL_ENV", "preview")
    started = start("person@preview-parts.com")
    assert started["dev_code"]
    assert started["email_configured"] is False


def test_resend_rotates_the_code_and_old_code_stops_working():
    started = start("person@resend-parts.com")
    old_code = started["dev_code"]

    resent = client.post(
        "/api/sellers/register/resend",
        json={"registration_id": started["registration_id"]},
    )
    assert resent.status_code == 200, resent.text
    new_code = resent.json()["dev_code"]
    assert new_code and new_code != old_code

    stale = verify(started, code=old_code)
    assert stale.status_code == 400

    fresh = verify(started, code=new_code)
    assert fresh.status_code == 201, fresh.text


def test_resend_rejects_an_unknown_registration():
    response = client.post(
        "/api/sellers/register/resend",
        json={"registration_id": "does-not-exist-123"},
    )
    assert response.status_code == 404


def _platform_admin_env(monkeypatch) -> None:
    monkeypatch.setenv(
        "HODOWO_PLATFORM_ADMIN_EMAILS", "marcus.vance@bsh-distribution.de"
    )


def _register_plain_seller() -> dict[str, str]:
    plain = {
        "id": "plain-seller-1",
        "company_id": BOSCH,
        "full_name": "Plain Colleague",
        "email": "plain.colleague@bsh-distribution.de",
        "role": "Parts Specialist",
        "password_hash": seller_auth.hash_password("Password123!"),
        "status": "active",
        "is_admin": False,
    }
    sellers._registered_sellers[plain["email"]] = plain
    return {"Authorization": f"Bearer {seller_auth.create_seller_token(plain)}"}


def test_university_subdomain_can_escalate_to_manual_review(monkeypatch):
    async def fake_vat(_vat_id: str) -> dict:
        return {"supported": True, "valid": True, "country": "ES", "vat_number": "12345678Z"}

    monkeypatch.setattr(seller_auth, "validate_vat", fake_vat)
    _platform_admin_env(monkeypatch)

    started = start(
        "student@alumnes.udl.cat", company_name="Universitat de Lleida"
    )
    assert started["verification_path"] == "domain_verification"

    body = verify(started).json()
    assert body["status"] == "pending_domain"
    info = body["verification"]
    company_id = info["company_id"]
    domain = info["domain"]
    assert domain == "alumnes.udl.cat"

    # A wrong token can never escalate someone else's pending company.
    wrong = client.post(
        f"/api/sellers/companies/{company_id}/review-request",
        json={
            "domain": domain,
            "token": "wrong-token-123",
            "reason": "Central IT controls the university DNS zone.",
        },
    )
    assert wrong.status_code == 403

    # A regular seller is not allowed to see or decide platform reviews.
    assert (
        client.get(
            "/api/sellers/companies/pending-review",
            headers=_register_plain_seller(),
        ).status_code
        == 403
    )

    requested = client.post(
        f"/api/sellers/companies/{company_id}/review-request",
        json={
            "domain": domain,
            "token": info["token"],
            "reason": "This is a university subdomain; central IT controls DNS.",
        },
    )
    assert requested.status_code == 200, requested.text
    assert requested.json()["company"]["status"] == "pending_review"
    assert (
        sellers._registered_companies[company_id]["review"]["status"] == "pending"
    )
    assert (
        sellers._registered_sellers["student@alumnes.udl.cat"]["status"]
        == "pending_review"
    )

    pending = client.get(
        "/api/sellers/companies/pending-review", headers=admin_headers()
    )
    assert pending.status_code == 200, pending.text
    listed = {row["id"]: row for row in pending.json()["companies"]}
    assert company_id in listed
    assert listed[company_id]["contacts"][0]["email"] == "student@alumnes.udl.cat"

    approved = client.post(
        f"/api/sellers/companies/{company_id}/review/approve",
        headers=admin_headers(),
        json={"note": "Registry and domain ownership checked manually."},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["company"]["status"] == "verified"
    assert approved.json()["activated_sellers"][0]["status"] == "active"
    assert (
        sellers._registered_companies[company_id]["verification_method"]
        == "manual_review"
    )
    # The verified domain becomes part of the company allowlist.
    assert "alumnes.udl.cat" in sellers._registered_companies[company_id]["domains"]

    login = client.post(
        "/api/sellers/login",
        json={"email": "student@alumnes.udl.cat", "password": "S3curePassword!"},
    )
    assert login.status_code == 200, login.text
    assert login.json()["seller"]["status"] == "active"


def test_platform_admin_can_reject_a_company(monkeypatch):
    async def fake_vat(_vat_id: str) -> dict:
        return {"supported": True, "valid": True, "country": "DE", "vat_number": "123456789"}

    monkeypatch.setattr(seller_auth, "validate_vat", fake_vat)
    _platform_admin_env(monkeypatch)

    started = start("founder@reject-me-parts.com", company_name="Reject Me Parts")
    body = verify(started).json()
    company_id = body["verification"]["company_id"]
    info = body["verification"]

    requested = client.post(
        f"/api/sellers/companies/{company_id}/review-request",
        json={
            "domain": info["domain"],
            "token": info["token"],
            "reason": "Please review this company manually.",
        },
    )
    assert requested.status_code == 200, requested.text

    rejected = client.post(
        f"/api/sellers/companies/{company_id}/review/reject",
        headers=admin_headers(),
        json={"note": "Could not confirm the legal entity."},
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["company"]["status"] == "rejected"
    assert rejected.json()["rejected_sellers"][0]["status"] == "rejected"

    login = client.post(
        "/api/sellers/login",
        json={"email": "founder@reject-me-parts.com", "password": "S3curePassword!"},
    )
    assert login.status_code == 403

