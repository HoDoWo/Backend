"""Official seller onboarding, authentication, company directory, and inventory CRUD endpoints.

Business model:
    - Official sellers are commercial partners / OEM representatives, distinct from
      regular app users (who are end consumers in `users/{uid}`).
    - A seller person works for a company.
    - Multiple seller representatives can belong to the same company.
    - When a seller registers a company (e.g. Bosch), that company is saved in the
      company registry. Subsequent sellers can type to search and select it to
      automatically autofill company legal name, classification, VAT ID,
      and warehouse dispatch location.
"""

from __future__ import annotations

import base64
import datetime as dt
import html
import os
import re
import secrets
import time
import uuid
from typing import Any, Literal, Optional
from urllib.parse import quote

import fastapi
from fastapi import responses
from fastapi.responses import HTMLResponse
import carrier_gateway
import logging_config
import partner_tiers
import auth
import reviews_service
import seller_auth
import seller_telemetry
import shipping
import shipping_label
from pydantic import BaseModel, Field

logger = logging_config.get_logger(__name__)

sellers_router = fastapi.APIRouter(prefix="/api/sellers", tags=["official sellers"])


def _db():
    """Return Firestore client when Firebase env vars are configured, else None."""
    try:
        if not os.getenv("FIREBASE_PROJECT_ID", "").strip() and not os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip():
            return None
        import firebase_store

        return firebase_store.get_firestore_client()
    except Exception:
        return None

# Seed companies registry to provide immediate autofill for verified partners like Bosch
INITIAL_COMPANIES: list[dict[str, Any]] = [
    {
        "id": "bosch-home-appliances",
        "legal_name": "Bosch Home Appliances Distribution GmbH",
        "short_name": "Bosch Official Partner",
        "display_hub": "Bosch Logistics EU",
        "classification": "oem",
        "classification_label": "OEM Manufacturer & Tier 1 Supplier",
        "vat_id": "DE283910482",
        "phone": "+49 89 4590 2810",
        "warehouse_location": "Munich Central Depot #1 (Postal Code 81739)",
        "partner_tier": 1,
        "domains": ["bsh-distribution.de", "bsh-group.com"],
        "status": "verified",
        "verified": True,
    },
    {
        "id": "apex-appliance-spares",
        "legal_name": "Apex Appliance Spares LLC",
        "short_name": "Apex Spares Partner",
        "display_hub": "Apex Logistics US",
        "classification": "depot",
        "classification_label": "Independent Repair Depot (Large Scale)",
        "vat_id": "US-94819201",
        "phone": "+1 312 555 0199",
        "warehouse_location": "Chicago Logistics Hub #3 (IL 60607)",
        "partner_tier": 2,
        "domains": ["apexappliancespares.com", "apexspares.com"],
        "status": "verified",
        "verified": True,
    },
    {
        "id": "electrolux-nordic-refurb",
        "legal_name": "Electrolux Certified Refurbishment Europe",
        "short_name": "Electrolux Official",
        "display_hub": "Electrolux Nordic Hub",
        "classification": "refurb",
        "classification_label": "Authorized Refurbisher (Certified Grade-A)",
        "vat_id": "SE5560091802",
        "phone": "+46 8 738 6000",
        "warehouse_location": "Stockholm Nordic Hub #2 (SE-105 45)",
        "partner_tier": 1,
        "domains": ["electrolux.com", "electrolux.se"],
        "status": "verified",
        "verified": True,
    },
]

_registered_companies: dict[str, dict[str, Any]] = {c["id"]: dict(c) for c in INITIAL_COMPANIES}

def _demo_seller_password_hash() -> str | None:
    """The demo administrator can sign in only with a password set in the environment (#277).

    The password used to be written in this file, so anyone reading the code could
    sign in to Seller Central as the demo company's administrator.
    """
    password = os.getenv("HODOWO_DEMO_SELLER_PASSWORD", "")
    return seller_auth.hash_password(password) if len(password) >= 12 else None


_registered_sellers: dict[str, dict[str, Any]] = {
    "marcus.vance@bsh-distribution.de": {
        "id": "4920",
        "company_id": "bosch-home-appliances",
        "full_name": "Marcus Vance",
        "email": "marcus.vance@bsh-distribution.de",
        "phone": "+49 89 4590 2810",
        "role": "Admin • Parts Specialist",
        "password_hash": _demo_seller_password_hash(),
        "status": "active",
        "is_admin": True,
        "email_verified_at": "seed",
        "verification_method": "seed",
    },
    "elena.rostova@apexappliancespares.com": {
        "id": "4921",
        "company_id": "apex-appliance-spares",
        "full_name": "Elena Rostova",
        "email": "elena.rostova@apexappliancespares.com",
        "phone": "+1 312 555 0199",
        "role": "Admin • Depot Specialist",
        "password_hash": seller_auth.hash_password("Password123!"),
        "status": "active",
        "is_admin": True,
        "email_verified_at": "seed",
        "verification_method": "seed",
    },
}

# In-memory fallbacks used when Firestore is not configured (local dev/tests).
# Firestore keeps the durable copy under seller_registration_challenges.
_registration_challenges: dict[str, dict[str, Any]] = {}
_registration_attempts: dict[str, list[float]] = {}
_REGISTRATION_WINDOW_SECONDS = 3600
_REGISTRATION_MAX_PER_IP = 10
_REGISTRATION_MAX_PER_EMAIL = 5
_REGISTRATION_CHALLENGE_TTL_SECONDS = 900
_REGISTRATION_MAX_CODE_ATTEMPTS = 5


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _company_is_verified(company: dict[str, Any]) -> bool:
    status = str(company.get("status") or "").strip().lower()
    if status in {"suspended", "rejected", "pending", "pending_domain", "pending_review"}:
        return False
    return bool(company.get("verified")) or status == "verified"


def _company_public(company: dict[str, Any]) -> dict[str, Any]:
    """Company data safe to return to a client (never secrets or invite lists)."""
    hidden = {
        "domain_verification",
        "gleif_verification",
        "vat_validation",
        "verification",
        "review",
        "invitations",
        "pending_domains",
    }
    public = {key: value for key, value in company.items() if key not in hidden}
    # The tier and its portal entitlements are derived server-side so clients
    # cannot grant themselves benefits by editing a stored session.
    public.update(partner_tiers.tier_entitlements(company))
    return public


def _seller_public(seller: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": seller.get("id"),
        "company_id": seller.get("company_id"),
        "full_name": seller.get("full_name"),
        "email": seller.get("email"),
        "role": seller.get("role"),
        "phone": seller.get("phone", ""),
        "status": seller.get("status", "active"),
        "is_admin": bool(seller.get("is_admin")),
        "is_platform_admin": bool(seller.get("is_platform_admin")),
    }


def _get_company(company_id: str) -> dict[str, Any] | None:
    company = _registered_companies.get(company_id)
    if company:
        return company
    db = _db()
    if db is not None:
        try:
            snap = db.collection("partners").document(company_id).get()
            if snap.exists:
                data = snap.to_dict() or {}
                data.setdefault("id", company_id)
                data.setdefault("legal_name", data.get("name") or company_id)
                _registered_companies[company_id] = data
                return data
        except Exception:
            pass
    return None


def _save_company(company: dict[str, Any]) -> None:
    company_id = str(company.get("id") or "")
    if not company_id:
        return
    plan = partner_tiers.tier_plan(company.get("partner_tier"))
    company["partner_tier"] = plan["tier"]
    company["commission_pct"] = plan["commission_pct"]
    _registered_companies[company_id] = company
    db = _db()
    if db is not None:
        try:
            db.collection("partners").document(company_id).set(
                {
                    **company,
                    "name": company.get("legal_name") or company.get("name") or company_id,
                    "active": _company_is_verified(company),
                    "commission_pct": plan["commission_pct"],
                },
                merge=True,
            )
        except Exception:
            pass


def _find_seller_by_email(email: str) -> dict[str, Any] | None:
    email_clean = seller_auth.normalize_email(email)
    seller = _registered_sellers.get(email_clean)
    if seller:
        return seller
    db = _db()
    if db is not None:
        try:
            snap = db.collection("official_sellers").document(email_clean).get()
            if snap.exists:
                data = snap.to_dict() or {}
                if data:
                    _registered_sellers[email_clean] = data
                    return data
        except Exception:
            pass
    return None


def _find_seller_by_id(seller_id: str) -> dict[str, Any] | None:
    if not seller_id:
        return None
    for seller in _registered_sellers.values():
        if str(seller.get("id")) == seller_id:
            return seller
    db = _db()
    if db is not None:
        try:
            for snap in (
                db.collection("official_sellers")
                .where("id", "==", seller_id)
                .limit(1)
                .stream()
            ):
                data = snap.to_dict() or {}
                if data:
                    _registered_sellers[seller_auth.normalize_email(str(data.get("email") or ""))] = data
                    return data
        except Exception:
            pass
    return None


def _all_sellers() -> list[dict[str, Any]]:
    sellers = list(_registered_sellers.values())
    db = _db()
    if db is not None:
        try:
            for snap in db.collection("official_sellers").stream():
                data = snap.to_dict() or {}
                email = seller_auth.normalize_email(str(data.get("email") or ""))
                if email and email not in _registered_sellers:
                    _registered_sellers[email] = data
                    sellers.append(data)
        except Exception:
            pass
    return sellers


def _save_seller(seller: dict[str, Any]) -> None:
    email = seller_auth.normalize_email(str(seller.get("email") or ""))
    if not email:
        return
    _registered_sellers[email] = seller
    db = _db()
    if db is not None:
        try:
            db.collection("official_sellers").document(email).set(seller)
        except Exception:
            pass


def _all_companies() -> list[dict[str, Any]]:
    """Return every known company, merging memory and Firestore."""
    companies: dict[str, dict[str, Any]] = {
        str(company.get("id") or company_id): company
        for company_id, company in _registered_companies.items()
    }
    db = _db()
    if db is not None:
        try:
            for snap in db.collection("partners").stream():
                data = snap.to_dict() or {}
                company_id = str(data.get("id") or snap.id)
                data.setdefault("id", company_id)
                companies[company_id] = data
        except Exception:
            pass
    return list(companies.values())


def _company_review_public(company: dict[str, Any]) -> dict[str, Any]:
    """Company payload for platform administrators, including evidence metadata."""
    gleif = company.get("gleif_verification") or {}
    review = company.get("review") or {}
    return {
        "id": company.get("id"),
        "legal_name": company.get("legal_name") or company.get("name"),
        "classification": company.get("classification"),
        "classification_label": company.get("classification_label"),
        "vat_id": company.get("vat_id"),
        "warehouse_location": company.get("warehouse_location"),
        "status": company.get("status"),
        "domains": company.get("domains", []),
        "gleif_verification": gleif,
        "gleif_found": gleif.get("found"),
        "lei": (gleif.get("match") or {}).get("lei"),
        "gleif_name": (gleif.get("match") or {}).get("legal_name"),
        "gleif_country": (gleif.get("match") or {}).get("country"),
        "vat_validation": company.get("vat_validation") or {},
        "review": review,
        "created_at": company.get("created_at"),
        "verified_at": company.get("verified_at"),
    }


def _company_domains(company: dict[str, Any]) -> set[str]:
    """Verified company domains plus domains of its active sellers."""
    domains = {
        seller_auth.normalize_domain(str(domain))
        for domain in company.get("domains", [])
        if str(domain).strip()
    }
    company_id = str(company.get("id") or "")
    for seller in _all_sellers():
        if str(seller.get("company_id")) != company_id:
            continue
        if str(seller.get("status") or "active") != "active":
            continue
        email = str(seller.get("email") or "")
        if seller_auth.is_corporate_email(email):
            domains.add(seller_auth.email_domain(email))
    return {domain for domain in domains if domain}


def _is_admin(seller: dict[str, Any]) -> bool:
    return bool(seller.get("is_admin")) or "admin" in str(seller.get("role") or "").lower()


def _platform_admin_emails() -> set[str]:
    raw = os.getenv("HODOWO_PLATFORM_ADMIN_EMAILS", "")
    return {
        seller_auth.normalize_email(email)
        for email in raw.split(",")
        if email.strip()
    }


def _is_platform_admin(seller: dict[str, Any]) -> bool:
    if seller.get("is_platform_admin"):
        return True
    email = seller_auth.normalize_email(str(seller.get("email") or ""))
    return bool(email) and email in _platform_admin_emails()


def _seller_session(request: fastapi.Request) -> dict[str, Any]:
    """Resolve the signed seller session and require an active account/company."""
    claims = seller_auth.decode_seller_token(request.headers.get("authorization"))
    seller = _find_seller_by_id(str(claims.get("sub") or "")) or _find_seller_by_email(
        str(claims.get("email") or "")
    )
    if not seller:
        raise fastapi.HTTPException(status_code=401, detail="Seller account not found.")
    status = str(seller.get("status") or "active")
    if status != "active":
        raise fastapi.HTTPException(
            status_code=403,
            detail={
                "message": "This seller account is not active yet.",
                "status": status,
            },
        )
    company = _get_company(str(seller.get("company_id") or ""))
    if not company:
        raise fastapi.HTTPException(status_code=403, detail="Seller company not found.")
    if not _company_is_verified(company):
        raise fastapi.HTTPException(
            status_code=403,
            detail={
                "message": "The company is still pending verification.",
                "status": company.get("status"),
            },
        )
    return seller


def _require_company(request: fastapi.Request, company_id: str | None) -> str:
    """Return the session company and reject attempts to address another one."""
    seller = _seller_session(request)
    session_company = str(seller.get("company_id") or "")
    requested = (company_id or "").strip()
    if requested and requested != session_company:
        raise fastapi.HTTPException(
            status_code=403,
            detail="You do not have access to that company.",
        )
    return session_company


def _require_admin(request: fastapi.Request) -> dict[str, Any]:
    seller = _seller_session(request)
    if not _is_admin(seller):
        raise fastapi.HTTPException(
            status_code=403,
            detail="Only company administrators can perform this action.",
        )
    return seller


def _require_platform_admin(request: fastapi.Request) -> dict[str, Any]:
    seller = _seller_session(request)
    if not _is_platform_admin(seller):
        raise fastapi.HTTPException(
            status_code=403,
            detail="Only platform administrators can review companies.",
        )
    return seller


def _challenge_ref(challenge_id: str):
    db = _db()
    if db is None:
        return None
    try:
        return db.collection("seller_registration_challenges").document(challenge_id)
    except Exception:
        return None


def _save_challenge(challenge_id: str, challenge: dict[str, Any]) -> None:
    _registration_challenges[challenge_id] = challenge
    ref = _challenge_ref(challenge_id)
    if ref is not None:
        try:
            ref.set(challenge)
        except Exception:
            pass


def _get_challenge(challenge_id: str) -> dict[str, Any] | None:
    challenge = _registration_challenges.get(challenge_id)
    if challenge:
        return challenge
    ref = _challenge_ref(challenge_id)
    if ref is not None:
        try:
            snap = ref.get()
            if snap.exists:
                data = snap.to_dict() or {}
                _registration_challenges[challenge_id] = data
                return data
        except Exception:
            pass
    return None


def _delete_challenge(challenge_id: str) -> None:
    _registration_challenges.pop(challenge_id, None)
    ref = _challenge_ref(challenge_id)
    if ref is not None:
        try:
            ref.delete()
        except Exception:
            pass


def _rate_limit_registration(ip: str, email: str) -> None:
    now = time.time()
    for key, limit in ((f"ip:{ip}", _REGISTRATION_MAX_PER_IP), (f"email:{email}", _REGISTRATION_MAX_PER_EMAIL)):
        bucket = [
            stamp
            for stamp in _registration_attempts.get(key, [])
            if now - stamp < _REGISTRATION_WINDOW_SECONDS
        ]
        if len(bucket) >= limit:
            raise fastapi.HTTPException(
                status_code=429,
                detail="Too many registration attempts. Please try again later.",
            )
        bucket.append(now)
        _registration_attempts[key] = bucket


_login_failures: dict[str, list[float]] = {}
_LOGIN_WINDOW_SECONDS = 15 * 60
_LOGIN_MAX_FAILURES = 10


def _check_login_allowed(email: str) -> None:
    """Refuse a sign-in after too many wrong passwords for this email (#277).

    Counted per account, not per address: every sign-in from the web portal comes
    from its server, so a limit per address would lock out all sellers at once.
    """
    now = time.time()
    recent = [stamp for stamp in _login_failures.get(email, []) if now - stamp < _LOGIN_WINDOW_SECONDS]
    _login_failures[email] = recent
    if len(recent) >= _LOGIN_MAX_FAILURES:
        raise fastapi.HTTPException(
            status_code=429,
            detail="Too many sign-in attempts. Please try again in a few minutes.",
            headers={"Retry-After": str(_LOGIN_WINDOW_SECONDS)},
        )


def _record_login_failure(email: str) -> None:
    _login_failures.setdefault(email, []).append(time.time())


def _activate_sellers_for_company(
    company_id: str, from_statuses: set[str]
) -> list[dict[str, Any]]:
    activated: list[dict[str, Any]] = []
    for seller in _all_sellers():
        if str(seller.get("company_id")) != company_id:
            continue
        if str(seller.get("status") or "") not in from_statuses:
            continue
        seller["status"] = "active"
        seller["activated_at"] = _now_iso()
        _save_seller(seller)
        activated.append(_seller_public(seller))
    return activated


def _company_admins(company_id: str) -> list[dict[str, Any]]:
    return [
        seller
        for seller in _all_sellers()
        if str(seller.get("company_id")) == company_id
        and str(seller.get("status") or "active") == "active"
        and _is_admin(seller)
    ]


def _notify_company_admins(company: dict[str, Any], pending_seller: dict[str, Any]) -> None:
    """Log (and later email) the admins that a colleague is waiting for approval."""
    admins = _company_admins(str(company.get("id") or ""))
    logger.info(
        "Seller %s is awaiting approval to join %s (%d admin(s) notified).",
        pending_seller.get("email"),
        company.get("legal_name") or company.get("id"),
        len(admins),
    )


# Seed inventory products per company
_company_products: dict[str, list[dict[str, Any]]] = {
    "bosch-home-appliances": [
        {
            "id": "p1",
            "company_id": "bosch-home-appliances",
            "badge": "OEM Replacement",
            "badge_style": "secondary",
            "sku": "BSH-00145787",
            "title": "Bosch Genuine OEM Drain Pump Motor",
            "category": "Water Circulation & Drain Modules",
            "compatibility": "Serie 4, Serie 6, Serie 8",
            "compatibility_note": "Exact fit for 48 Bosch models",
            "condition": "Brand New OEM",
            "price": 38.50,
            "price_note": "MSRP: $44.00",
            "stock": 84,
            "warehouse_note": "Warehouse Central",
            "sales": 0,
            "status": "Active",
            "image_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuDJh2FiaIySl-p3lQNmUTp82QGJAjIDDPKbBflQJNnwtLWPZSoMI8hRt3bosky4vY39ptf8YfmJj0IqdfQCrg0-IzCqoYy2sovD44loisWU4MnqwJluhaFe-WKRzKLtL6A_ObqPhVMynn8pxlzEfAAyXB309hnkEPABWzdnkWdITyXS4rW9cLEEbLL3lzrxWpovDgR8_HYB6RKmGCH2oReRYUqGrtQt5Mi-2-ottLE",
        },
        {
            "id": "p2",
            "company_id": "bosch-home-appliances",
            "badge": "OEM Valve",
            "badge_style": "secondary",
            "sku": "BSH-00622324",
            "title": "Bosch Universal Solenoid Water Inlet Valve",
            "category": "Valves & Hydraulic Sensors",
            "compatibility": "Serie 4, Serie 6, Avantixx",
            "compatibility_note": "Standard European thread 3/4\"",
            "condition": "Brand New OEM",
            "price": 19.00,
            "price_note": "Tier-1 Direct Price",
            "stock": 142,
            "warehouse_note": "Ready to Dispatch",
            "sales": 0,
            "status": "Active",
            "image_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuCIbWGWE_OWFK1nokOqB4SmnSuiaN3crM8kafNvUQOYxdI_BYafVNSzQjFg99xjHM8t4FtVvqP0-LvryS40DIhoruyXMNe3rVTb8ttFkAGYsngXPAKf1wmUQL6gmc5hh5l12IEV37vHbIzubT0FtpI3MVgDlm93JfhFdKCFR7u2ENcwzW3O8vm2QCXkiazaV6yhvIdiT9J335AW9WzcE2Rzao7e4RL4V6N3h1Ua0DU",
        },
        {
            "id": "p3",
            "company_id": "bosch-home-appliances",
            "badge": "Full Device",
            "badge_style": "primary",
            "sku": "WAN28281GB",
            "title": "Bosch Serie 6 Front-Load EcoSilence Washing Machine (9kg)",
            "category": "Major Household Appliances",
            "compatibility": "Serie 6 Standalone",
            "compatibility_note": "Free freight shipping",
            "condition": "Factory Boxed",
            "price": 749.00,
            "price_note": "Includes 2-Yr Warranty",
            "stock": 12,
            "warehouse_note": "Pallet Freight",
            "sales": 0,
            "status": "Active",
            "image_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuCKJWUWDzyKYhj4FjJ849sjZ--cIgnX0Xq54FOMrwtoJiLyHkTtDGyoDMuQu3EMqyyh1LHIcY7ht7Fibft45IC-itd_pV7RLkqcJ-WYMG2KZvr_15dr-VbS8Jpd_tNcK6JfmJmloEB9DbfCOTGEnU4ILPrQ_vbqQgKz7a9FETHLiYey17zTMdwObmmV8efVnCQ49nE0oCFaSrVPoQKYxCiLsF8Grrqlep5xDY5cbdI",
        },
        {
            "id": "p4",
            "company_id": "bosch-home-appliances",
            "badge": "Care Kit",
            "badge_style": "tertiary",
            "sku": "BSH-00311918",
            "title": "Bosch Maintenance Service Descaler Tabs (4-Pack)",
            "category": "Cleaning & Decalcification Solutions",
            "compatibility": "Universal Bosch & Siemens",
            "compatibility_note": "Dishwashers & Washers",
            "condition": "Brand New OEM",
            "price": 14.50,
            "price_note": "Top Add-on",
            "stock": 210,
            "warehouse_note": "High Velocity SKU",
            "sales": 0,
            "status": "Active",
            "image_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuAyqbLt4qHwvvdJRToT56B8o2ugfqJ-MgEs2BCpbTL0d4LgWIWAlb_jwzzU-JBQcZVlLqTHkod-vkSHi3_v1_6Yi0jNkLuO6u8uN_srp7KKYqHjt6qYL_WMP63-rP4x2KY-xC-XJYA6nPYt-k9DET6JZjJq55pJPxwirqBH7Dmf7oNgj9LmN-reGjM1GX2hoR9DHYVeAUdmEoHfaK0bP0Oivg11t7iadHn0ACW4nV4",
        },
        {
            "id": "p5",
            "company_id": "bosch-home-appliances",
            "badge": "Gasket Boot",
            "badge_style": "secondary",
            "sku": "BSH-00680769",
            "title": "Bosch Serie 4 Drum Door Rubber Seal Gasket",
            "category": "Drum & Door Enclosures",
            "compatibility": "Serie 4, Maxx 7, Classixx",
            "compatibility_note": "With drainage hole port",
            "condition": "Brand New OEM",
            "price": 42.00,
            "price_note": "Standard OEM",
            "stock": 5,
            "warehouse_note": "Reorder suggested",
            "sales": 0,
            "status": "Low Stock",
            "image_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuAuBJjKpaWFyE7amRK5uquOf6BHC9bUGTDzH4Ny8okg7JNz5HaDA9Cfe4e_u-VFwRxduDZj-cjZ6oUUd7XyexqFXlG_uMT9yWXN6nVeIg6uy9sK57X27dlo7I0ju7drxk3K0Xx8wJOywDf7IgpZfCnhMmxEHcENwHdEvZuLXrmRTjAghyVqsXTr4XYDcxoB83pkPptSwS51n_k6XQXqyP5C2NiVEQT3OzES5TgonLU",
        },
    ]
}


def _seed_order_date(days_ago: int, hour: int = 10, minute: int = 0) -> str:
    """Return an ISO timestamp relative to server start so demo orders stay recent."""
    moment = dt.datetime.now() - dt.timedelta(days=days_ago)
    return moment.replace(hour=hour, minute=minute, second=0, microsecond=0).isoformat(
        timespec="seconds"
    )


_company_orders: dict[str, list[dict[str, Any]]] = {
    "bosch-home-appliances": [
        {
            "id": "ORD-8491",
            "appliance": "Bosch Serie 6 Washing Machine (WAT28371GB)",
            "part_needed": "Bosch Genuine OEM Drain Pump Motor",
            "sku": "BSH-00145787",
            "customer": "Munich Field Tech #14",
            "customer_email": "tech14@mueller-service.de",
            "destination": "Landsberger Str. 12, 80339 Munich, DE",
            "items_count": 1,
            "total": 38.50,
            "status": "Pending Dispatch",
            "fulfillment_channel": "hodowo_direct",
            "carrier": "",
            "tracking_number": "",
            "weight_kg": 0.8,
            "created_at": "Today, 14:22",
            "expected_delivery": "Tomorrow, 12:00",
            "notes": "E18 drain fault. OEM pump requested by the field technician.",
        },
        {
            "id": "ORD-8492",
            "appliance": "Bosch Serie 4 Washing Machine",
            "part_needed": "Bosch Universal Solenoid Water Inlet Valve",
            "sku": "BSH-00622324",
            "customer": "Augsburg Repair Hub",
            "customer_email": "orders@augsburg-repair.de",
            "destination": "Werner-von-Siemens-Str. 6, 86159 Augsburg, DE",
            "items_count": 2,
            "total": 19.00,
            "status": "Pending Dispatch",
            "fulfillment_channel": "hodowo_direct",
            "carrier": "",
            "tracking_number": "",
            "weight_kg": 0.4,
            "created_at": "Today, 11:05",
            "expected_delivery": "Tomorrow, 17:00",
            "notes": "Standard inlet valve restock for the workshop shelf.",
        },
        {
            "id": "ORD-8493",
            "appliance": "Bosch Serie 4 Front Load",
            "part_needed": "Bosch Serie 4 Drum Door Rubber Seal Gasket",
            "sku": "BSH-00680769",
            "customer": "Nuremberg Service Partner",
            "customer_email": "dispatch@nbg-service.de",
            "destination": "Fürther Str. 48, 90429 Nuremberg, DE",
            "items_count": 1,
            "total": 42.00,
            "status": "Shipped",
            "fulfillment_channel": "self_ship",
            "carrier": "SEUR",
            "tracking_number": "SEUR-5829104471",
            "weight_kg": 0.9,
            "created_at": "Today, 09:12",
            "shipped_at": "Today, 10:40",
            "expected_delivery": "Tomorrow, 14:00",
            "notes": "Self-ship parcel collected from the Munich depot.",
        },
        {
            "id": "ORD-8494",
            "appliance": "Bosch Dishwasher Serie 6",
            "part_needed": "Bosch Maintenance Service Descaler Tabs (4-Pack)",
            "sku": "BSH-00311918",
            "customer": "Stuttgart Appliance Care",
            "customer_email": "parts@stuttgart-care.de",
            "destination": "Königstr. 21, 70173 Stuttgart, DE",
            "items_count": 4,
            "total": 14.50,
            "status": "Delivered",
            "fulfillment_channel": "hodowo_direct",
            "carrier": "GLS",
            "tracking_number": "GLS-9938471205",
            "weight_kg": 1.2,
            "created_at": "Yesterday, 16:40",
            "shipped_at": "Yesterday, 18:05",
            "delivered_at": "Today, 09:18",
            "expected_delivery": "Today, 12:00",
            "notes": "Delivered to the workshop reception.",
        },
        {
            "id": "ORD-8495",
            "appliance": "Bosch Serie 8 Washing Machine",
            "part_needed": "Bosch Genuine OEM Drain Pump Motor",
            "sku": "BSH-00145787",
            "customer": "Freiburg Home Services",
            "customer_email": "warehouse@freiburg-home.de",
            "destination": "Hauptstr. 90, 79104 Freiburg, DE",
            "items_count": 1,
            "total": 38.50,
            "status": "Delivered",
            "fulfillment_channel": "self_ship",
            "carrier": "Correos",
            "tracking_number": "COR-ES-8841209371",
            "weight_kg": 0.8,
            "created_at": "Yesterday, 13:05",
            "shipped_at": "Yesterday, 15:20",
            "delivered_at": "Today, 11:02",
            "expected_delivery": "Today, 15:00",
            "notes": "Correos Domicilio delivery, signed by the customer.",
        },
        {
            "id": "ORD-8496",
            "appliance": "Bosch Serie 6 Front-Load EcoSilence (9kg)",
            "part_needed": "Bosch Serie 6 Front-Load EcoSilence Washing Machine (9kg)",
            "sku": "WAN28281GB",
            "customer": "Ingolstadt Property Group",
            "customer_email": "facilities@ingolstadt-property.de",
            "destination": "Schloßlände 30, 85049 Ingolstadt, DE",
            "items_count": 1,
            "total": 749.00,
            "status": "Shipped",
            "fulfillment_channel": "hodowo_direct",
            "carrier": "DHL",
            "tracking_number": "DHL-ES-77219003",
            "weight_kg": 74.0,
            "created_at": "Yesterday, 09:30",
            "shipped_at": "Yesterday, 14:10",
            "expected_delivery": "Tomorrow, 09:00",
            "notes": "Two-person pallet delivery. Call the site manager 30 minutes ahead.",
        },
        {
            "id": "ORD-8497",
            "appliance": "Bosch Serie 4 Washing Machine",
            "part_needed": "Bosch Universal Solenoid Water Inlet Valve",
            "sku": "BSH-00622324",
            "customer": "Ulm Repair Collective",
            "customer_email": "hello@ulm-repair.de",
            "destination": "Neue Str. 17, 89073 Ulm, DE",
            "items_count": 1,
            "total": 19.00,
            "status": "Returned",
            "fulfillment_channel": "self_ship",
            "carrier": "SEUR",
            "tracking_number": "SEUR-5829001188",
            "weight_kg": 0.4,
            "created_at": _seed_order_date(2, 15, 25),
            "shipped_at": _seed_order_date(2, 17, 0),
            "returned_at": _seed_order_date(1, 10, 15),
            "expected_delivery": "Delivered",
            "return_reason": "Customer ordered the wrong valve series.",
            "notes": "Return received with the original packaging.",
        },
        {
            "id": "ORD-8498",
            "appliance": "Bosch Serie 4 Front Load",
            "part_needed": "Bosch Serie 4 Drum Door Rubber Seal Gasket",
            "sku": "BSH-00680769",
            "customer": "Regensburg Field Service",
            "customer_email": "ops@regensburg-field.de",
            "destination": "Maximilianstr. 3, 93047 Regensburg, DE",
            "items_count": 1,
            "total": 42.00,
            "status": "Delivered",
            "fulfillment_channel": "hodowo_direct",
            "carrier": "Howdowo Fleet",
            "tracking_number": "HF-2026-1128",
            "weight_kg": 0.9,
            "created_at": _seed_order_date(3, 11, 40),
            "shipped_at": _seed_order_date(3, 13, 15),
            "delivered_at": _seed_order_date(2, 8, 50),
            "expected_delivery": "Next-day",
            "notes": "Howdowo Direct 24h route, delivered on the first attempt.",
        },
        {
            "id": "ORD-8499",
            "appliance": "Bosch Dishwasher Serie 4",
            "part_needed": "Bosch Maintenance Service Descaler Tabs (4-Pack)",
            "sku": "BSH-00311918",
            "customer": "Heilbronn Parts Counter",
            "customer_email": "counter@heilbronn-parts.de",
            "destination": "Allee 8, 74072 Heilbronn, DE",
            "items_count": 3,
            "total": 14.50,
            "status": "Shipped",
            "fulfillment_channel": "self_ship",
            "carrier": "Correos",
            "tracking_number": "COR-ES-8841204420",
            "weight_kg": 0.9,
            "created_at": _seed_order_date(3, 8, 20),
            "shipped_at": _seed_order_date(3, 9, 45),
            "expected_delivery": "2-3 business days",
            "notes": "Economy parcel for a low-urgency consumable.",
        },
        {
            "id": "ORD-8500",
            "appliance": "Bosch Serie 6 Washing Machine",
            "part_needed": "Bosch Genuine OEM Drain Pump Motor",
            "sku": "BSH-00145787",
            "customer": "Karlsruhe Appliance Lab",
            "customer_email": "lab@karlsruhe-appliance.de",
            "destination": "Kaiserstr. 55, 76133 Karlsruhe, DE",
            "items_count": 2,
            "total": 38.50,
            "status": "Pending Dispatch",
            "fulfillment_channel": "hodowo_direct",
            "carrier": "",
            "tracking_number": "",
            "weight_kg": 1.6,
            "created_at": _seed_order_date(4, 16, 10),
            "expected_delivery": "Tomorrow, 12:00",
            "notes": "Awaiting stock pick confirmation from the Munich depot.",
        },
        {
            "id": "ORD-8501",
            "appliance": "Bosch Serie 6 Front-Load EcoSilence (9kg)",
            "part_needed": "Bosch Serie 6 Front-Load EcoSilence Washing Machine (9kg)",
            "sku": "WAN28281GB",
            "customer": "Bodensee Holiday Rentals",
            "customer_email": "maintenance@bodensee-rentals.de",
            "destination": "Seestr. 14, 78462 Konstanz, DE",
            "items_count": 1,
            "total": 749.00,
            "status": "Pending Dispatch",
            "fulfillment_channel": "self_ship",
            "carrier": "",
            "tracking_number": "",
            "weight_kg": 74.0,
            "created_at": _seed_order_date(5, 10, 5),
            "expected_delivery": "Pallet freight, 2-3 days",
            "notes": "Seller must book a pallet carrier before the dispatch deadline.",
        },
        {
            "id": "ORD-8502",
            "appliance": "Bosch Serie 4 Washing Machine",
            "part_needed": "Bosch Universal Solenoid Water Inlet Valve",
            "sku": "BSH-00622324",
            "customer": "Mannheim Service Center",
            "customer_email": "service@mannheim-center.de",
            "destination": "Q7, 21, 68161 Mannheim, DE",
            "items_count": 1,
            "total": 19.00,
            "status": "Delivered",
            "fulfillment_channel": "hodowo_direct",
            "carrier": "GLS",
            "tracking_number": "GLS-9938460021",
            "weight_kg": 0.4,
            "created_at": _seed_order_date(6, 12, 30),
            "shipped_at": _seed_order_date(6, 14, 0),
            "delivered_at": _seed_order_date(5, 10, 20),
            "expected_delivery": "Next-day",
            "notes": "Delivered to the service counter.",
        },
        {
            "id": "ORD-8503",
            "appliance": "Bosch Serie 4 Front Load",
            "part_needed": "Bosch Serie 4 Drum Door Rubber Seal Gasket",
            "sku": "BSH-00680769",
            "customer": "Würzburg Repair Network",
            "customer_email": "orders@wuerzburg-repair.de",
            "destination": "Domstr. 18, 97070 Würzburg, DE",
            "items_count": 1,
            "total": 42.00,
            "status": "Shipped",
            "fulfillment_channel": "hodowo_direct",
            "carrier": "DHL",
            "tracking_number": "DHL-ES-77188214",
            "weight_kg": 0.9,
            "created_at": _seed_order_date(7, 9, 15),
            "shipped_at": _seed_order_date(7, 11, 0),
            "expected_delivery": "Today, 17:00",
            "notes": "Out for delivery on the afternoon route.",
        },
        {
            "id": "ORD-8504",
            "appliance": "Bosch Serie 6 Washing Machine",
            "part_needed": "Bosch Genuine OEM Drain Pump Motor",
            "sku": "BSH-00145787",
            "customer": "Pforzheim Field Tech #3",
            "customer_email": "tech3@pforzheim-service.de",
            "destination": "Marktplatz 7, 75175 Pforzheim, DE",
            "items_count": 1,
            "total": 38.50,
            "status": "Returned",
            "fulfillment_channel": "hodowo_direct",
            "carrier": "Howdowo Fleet",
            "tracking_number": "HF-2026-1121",
            "weight_kg": 0.8,
            "created_at": _seed_order_date(8, 13, 50),
            "shipped_at": _seed_order_date(8, 15, 10),
            "returned_at": _seed_order_date(4, 9, 30),
            "expected_delivery": "Delivered",
            "return_reason": "Drain pump arrived with a cracked housing.",
            "notes": "Replacement unit dispatched under warranty.",
        },
        {
            "id": "ORD-8505",
            "appliance": "Bosch Dishwasher Serie 6",
            "part_needed": "Bosch Maintenance Service Descaler Tabs (4-Pack)",
            "sku": "BSH-00311918",
            "customer": "Baden-Baden Hospitality",
            "customer_email": "purchasing@baden-hospitality.de",
            "destination": "Lichtentaler Str. 22, 76530 Baden-Baden, DE",
            "items_count": 6,
            "total": 14.50,
            "status": "Delivered",
            "fulfillment_channel": "self_ship",
            "carrier": "SEUR",
            "tracking_number": "SEUR-5828800134",
            "weight_kg": 1.8,
            "created_at": _seed_order_date(9, 10, 45),
            "shipped_at": _seed_order_date(9, 12, 15),
            "delivered_at": _seed_order_date(7, 9, 5),
            "expected_delivery": "Signed at reception",
            "notes": "Six-pack order for the hotel maintenance team.",
        },
        {
            "id": "ORD-8506",
            "appliance": "Bosch Serie 4 Washing Machine",
            "part_needed": "Bosch Universal Solenoid Water Inlet Valve",
            "sku": "BSH-00622324",
            "customer": "Esslingen Trade Counter",
            "customer_email": "trade@esslingen-parts.de",
            "destination": "Ritterstr. 9, 73728 Esslingen, DE",
            "items_count": 1,
            "total": 19.00,
            "status": "Pending Dispatch",
            "fulfillment_channel": "hodowo_direct",
            "carrier": "",
            "tracking_number": "",
            "weight_kg": 0.4,
            "created_at": _seed_order_date(11, 15, 35),
            "expected_delivery": "Tomorrow, 12:00",
            "notes": "Customer asked to combine with the next valve shipment.",
        },
        {
            "id": "ORD-8507",
            "appliance": "Bosch Serie 4 Front Load",
            "part_needed": "Bosch Serie 4 Drum Door Rubber Seal Gasket",
            "sku": "BSH-00680769",
            "customer": "Tübingen Appliance Studio",
            "customer_email": "studio@tuebingen-appliance.de",
            "destination": "Wilhelmstr. 33, 72074 Tübingen, DE",
            "items_count": 1,
            "total": 42.00,
            "status": "Returned",
            "fulfillment_channel": "self_ship",
            "carrier": "GLS",
            "tracking_number": "GLS-9938201144",
            "weight_kg": 0.9,
            "created_at": _seed_order_date(13, 11, 25),
            "shipped_at": _seed_order_date(13, 13, 0),
            "returned_at": _seed_order_date(10, 14, 20),
            "expected_delivery": "Delivered",
            "return_reason": "Gasket did not match the Serie 4 door ring.",
            "notes": "Refund issued after the return inspection.",
        },
    ]
}

# Verified buyer reviews per company (backed by Firestore `reviews` collection when configured)
_company_reviews: dict[str, list[dict[str, Any]]] = {
    "bosch-home-appliances": [
        {
            "id": "rev-bsh-1",
            "company_id": "bosch-home-appliances",
            "product_id": "p1",
            "product_type": "part",
            "author_name": "Munich Field Tech #14",
            "rating": 5,
            "text": "Exact OEM drain pump fit for Serie 6, cleared E18 immediately.",
        },
        {
            "id": "rev-bsh-2",
            "company_id": "bosch-home-appliances",
            "product_id": "p2",
            "product_type": "part",
            "author_name": "Augsburg Repair Hub",
            "rating": 5,
            "text": "Fast dispatch and original Bosch solenoid valve packaging.",
        },
        {
            "id": "rev-bsh-3",
            "company_id": "bosch-home-appliances",
            "product_id": "p5",
            "product_type": "part",
            "author_name": "Nuremberg Service Partner",
            "rating": 4,
            "text": "Good OEM rubber seal gasket, fits Serie 4 drum cleanly.",
        },
    ]
}


class SellerReviewCreateRequest(BaseModel):
    company_id: str = Field(..., min_length=1, max_length=120)
    product_id: str = Field(..., min_length=1, max_length=120)
    product_type: Literal["new", "part", "used"] = "part"
    author_name: str = Field(..., min_length=2, max_length=120)
    rating: int = Field(..., ge=1, le=5)
    text: str = Field(default="", max_length=1000)


class TeamMemberUpdateRequest(BaseModel):
    role: Optional[str] = Field(None, max_length=100)
    is_admin: Optional[bool] = None
    permissions: Optional[dict[str, bool]] = None
    permission_group: Optional[str] = Field(None, max_length=150)


class SellerRegisterRequest(BaseModel):
    company_id: Optional[str] = Field(None, description="ID of existing company if selected from autocomplete")
    company_name: str = Field(..., min_length=2, max_length=200)
    classification: str = Field(default="oem")
    vat_id: str = Field(..., min_length=3, max_length=50)
    lei: Optional[str] = Field(
        None, max_length=20, description="Optional GLEIF LEI for exact company lookup"
    )
    warehouse_location: str = Field(..., min_length=3, max_length=200)
    phone: str = Field(default="")
    contact_name: str = Field(..., min_length=2, max_length=120)
    email: str = Field(..., min_length=3, max_length=254)
    password: str = Field(..., min_length=6)


class SellerLoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)
    password: str


class SellerRegisterVerifyRequest(BaseModel):
    registration_id: str = Field(..., min_length=8, max_length=200)
    code: str = Field(..., min_length=4, max_length=10)


class SellerResendCodeRequest(BaseModel):
    registration_id: str = Field(..., min_length=8, max_length=200)


class CompanyReviewDecisionRequest(BaseModel):
    note: str = Field(default="", max_length=1000)


class VatValidationRequest(BaseModel):
    vat_id: str = Field(..., min_length=3, max_length=50)


class SellerInviteRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)
    full_name: str = Field(default="", max_length=120)
    role: str = Field(default="Parts Specialist", max_length=120)


class SellerResumeRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)
    password: str
    resend_review: bool = False


class ProductMediaItem(BaseModel):
    id: str = Field(..., min_length=1, max_length=80)
    url: str = Field(..., min_length=1)
    label: str = Field(default="Product Media", max_length=80)
    media_type: Literal["image", "schematic", "video"] = "image"
    is_primary: bool = False


class ErrorCodeItem(BaseModel):
    code: str = Field(..., min_length=1, max_length=40)
    description: str = Field(..., min_length=1, max_length=300)


class ManualPdfItem(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    size_label: str = Field(default="PDF", max_length=40)
    url: str = Field(..., min_length=1)


class BrandCreateRequest(BaseModel):
    company_id: str = Field(..., min_length=1, max_length=120)
    name: str = Field(..., min_length=1, max_length=80)


class ProductDraftStep1Request(BaseModel):
    company_id: str = Field(..., min_length=1, max_length=120)
    draft_id: Optional[str] = Field(default=None, max_length=80)
    title: str = Field(..., min_length=3, max_length=120)
    listing_kind: Literal["replacement", "appliance", "accessory"] = "replacement"
    description: str = Field(default="", max_length=5000)
    media: list[ProductMediaItem] = Field(default_factory=list, max_length=8)
    step_completed: int = Field(default=1, ge=1, le=3)
    selected_brands: Optional[list[str]] = None
    device_category: Optional[str] = Field(default=None, max_length=120)
    model_series: Optional[str] = Field(default=None, max_length=120)
    compatible_models: Optional[list[str]] = None
    error_codes: Optional[list[ErrorCodeItem]] = None
    manual_pdf: Optional[ManualPdfItem] = None
    clear_manual_pdf: bool = False
    # Step 3 fields (Pricing, Inventory & Logistics)
    price: Optional[float] = Field(default=None, ge=0)
    currency: Literal["USD", "EUR"] = "USD"
    sku: Optional[str] = Field(default=None, max_length=80)
    gtin: Optional[str] = Field(default=None, max_length=60)
    stock: Optional[int] = Field(default=None, ge=0)
    low_stock_threshold: int = Field(default=15, ge=0)
    warehouse_bin: Optional[str] = Field(default=None, max_length=120)
    fulfillment_channel: Literal["hodowo_direct", "self_ship"] = "hodowo_direct"
    weight_kg: Optional[float] = Field(default=None, ge=0)
    dimensions_cm: Optional[str] = Field(default=None, max_length=80)
    publish: bool = False


class ProductCreateRequest(BaseModel):
    company_id: str = Field(..., min_length=1, max_length=120)
    title: str = Field(..., min_length=2, max_length=200)
    sku: str = Field(..., min_length=2, max_length=80)
    category: str = Field(..., min_length=2, max_length=120)
    listing_kind: Literal["replacement", "appliance", "accessory"] = "replacement"
    description: str = Field(default="", max_length=5000)
    compatibility: str = Field(default="Universal")
    compatibility_note: str = Field(default="OEM Verified Fit")
    condition: str = Field(default="Brand New OEM")
    badge: str = Field(default="OEM Replacement")
    price: float = Field(..., gt=0)
    price_note: str = Field(default="Direct OEM Price")
    stock: int = Field(..., ge=0)
    warehouse_note: str = Field(default="Warehouse Central")
    image_url: Optional[str] = None
    media: list[ProductMediaItem] = Field(default_factory=list, max_length=8)


class ProductUpdateRequest(BaseModel):
    company_id: str = Field(..., min_length=1, max_length=120)
    title: Optional[str] = None
    sku: Optional[str] = None
    category: Optional[str] = None
    listing_kind: Optional[Literal["replacement", "appliance", "accessory"]] = None
    description: Optional[str] = None
    compatibility: Optional[str] = None
    compatibility_note: Optional[str] = None
    condition: Optional[str] = None
    price: Optional[float] = Field(default=None, gt=0)
    stock: Optional[int] = Field(default=None, ge=0)
    status: Optional[Literal["Active", "Paused", "Low Stock", "Out of Stock", "Draft"]] = None
    media: Optional[list[ProductMediaItem]] = Field(default=None, max_length=8)


class BatchProductIdsRequest(BaseModel):
    company_id: str = Field(..., min_length=1, max_length=120)
    product_ids: list[str] = Field(..., min_length=1)
    status: Optional[Literal["Active", "Paused"]] = None


class SellerTelemetryEventRequest(BaseModel):
    company_id: str = Field(..., min_length=1, max_length=120)
    event_type: Literal[
        "product_view",
        "session_start",
        "ai_diagnostic",
        "ai_match",
        "cart_add",
        "checkout",
        "return_request",
        "warranty_escalation",
    ]
    session_id: Optional[str] = Field(default=None, max_length=160)
    product_id: Optional[str] = Field(default=None, max_length=160)
    sku: Optional[str] = Field(default=None, max_length=120)
    title: Optional[str] = Field(default=None, max_length=240)
    category: Optional[str] = Field(default=None, max_length=160)
    revenue: Optional[float] = Field(default=None, ge=0)
    user_id: Optional[str] = Field(default=None, max_length=160)
    source: Optional[str] = Field(default=None, max_length=40)
    occurred_at: Optional[str | int] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class SellerOrderStatusRequest(BaseModel):
    status: Optional[str] = Field(default=None, max_length=40)
    fulfillment_channel: Optional[Literal["hodowo_direct", "self_ship"]] = None
    carrier: Optional[str] = Field(default=None, max_length=60)
    tracking_number: Optional[str] = Field(default=None, max_length=120)
    label_url: Optional[str] = Field(default=None, max_length=1000)
    expected_delivery: Optional[str] = Field(default=None, max_length=60)
    notes: Optional[str] = Field(default=None, max_length=500)


def _compute_status(stock: int, current_status: Optional[str] = None) -> str:
    if current_status == "Draft":
        return "Draft"
    if current_status == "Paused":
        return "Paused"
    if stock <= 0:
        return "Out of Stock"
    if stock <= 10:
        return "Low Stock"
    return "Active"


# ---------------------------------------------------------------------------
# Analytics & telemetry
# ---------------------------------------------------------------------------

_RANGE_LABELS = {
    "7d": "Last 7 Days",
    "30d": "Last 30 Days",
    "90d": "Last 90 Days",
    "ytd": "Year to Date",
}
_FULFILLED_STATUSES = {"dispatched", "delivered", "completed", "shipped", "paid"}
_RETURN_STATUS = re.compile(r"return|refund|cancel", re.IGNORECASE)
_WARRANTY_STATUS = re.compile(r"warrant|escalat", re.IGNORECASE)
_NUMERIC_RE = re.compile(r"^\d+(?:\.\d+)?$")


def _percent(part: int | float, whole: int | float) -> float:
    return round((part / whole) * 100, 1) if whole else 0.0


def _round_money(value: float) -> float:
    return round(float(value or 0), 2)


def _delta_percent(current: float, previous: float) -> float | None:
    if previous <= 0:
        return None
    return round(((current - previous) / previous) * 100, 1)


def _order_total(order: dict[str, Any]) -> float:
    try:
        return float(order.get("total") or 0)
    except (TypeError, ValueError):
        return 0.0


def _order_status(order: dict[str, Any]) -> str:
    return str(order.get("status") or "").strip().lower()


# ---------------------------------------------------------------------------
# Orders & fulfilment presentation helpers
# ---------------------------------------------------------------------------

_ORDER_STATUS_LABELS = {
    "pending": "Pending",
    "shipped": "Shipped",
    "delivered": "Delivered",
    "returned": "Returned",
}

_FULFILLMENT_LABELS = {
    "hodowo_direct": "Howdowo Direct 24h",
    "self_ship": "Self-Ship",
}

_CARRIER_LABELS = {
    "correos": "Correos",
    "gls": "GLS",
    "dhl": "DHL",
    "seur": "SEUR",
    "ups": "UPS",
    "usps": "USPS",
    "fedex": "FedEx",
    "inpost": "InPost",
    "mondial_relay": "Mondial Relay",
    "howdowo_fleet": "Howdowo Fleet",
    "shipstation": "ShipStation",
}

# Public tracking pages. They are only a convenience link; the label and the
# carrier webhook remain the source of truth for the shipment status.
_CARRIER_TRACKING_URLS = {
    "correos": "https://www.correos.es/es/es/herramientas/localizador/envios/detalle?tracking-number={tracking}",
    "gls": "https://gls-group.com/ES/es/seguimiento-de-paquetes?match={tracking}",
    "dhl": "https://www.dhl.com/es-es/home/rastreo.html?tracking-id={tracking}",
    "seur": "https://www.seur.com/livetracking/?segOnlineIdentificador={tracking}",
    "ups": "https://www.ups.com/track?tracknum={tracking}",
    "usps": "https://tools.usps.com/go/TrackConfirmAction?tLabels={tracking}",
    "fedex": "https://www.fedex.com/fedextrack/?trknbr={tracking}",
    "inpost": "https://inpost.es/pl/sledzenie/list/1/{tracking}",
    "mondial_relay": "https://www.mondialrelay.es/seguimiento-de-su-envio.htm?ens={tracking}",
}

_TRACKING_EVENT_LABELS = {
    shipping.LABEL_CREATED: "Shipping label created",
    shipping.DROPPED_OFF: "Dropped off at the carrier",
    shipping.IN_TRANSIT: "In transit",
    shipping.OUT_FOR_DELIVERY: "Out for delivery",
    shipping.READY_FOR_PICKUP: "Ready for pickup",
    shipping.DELIVERED: "Delivered",
    shipping.CANCELLED: "Shipment cancelled",
}

_ORDER_SHIPPED_RE = re.compile(
    r"dispatch|ship|transit|out for delivery|label printed|collected|handed over",
    re.IGNORECASE,
)
_ORDER_DELIVERED_RE = re.compile(r"deliver|complete|received", re.IGNORECASE)


def _carrier_key(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    if "correos" in text or "citypaq" in text:
        return "correos"
    if "gls" in text:
        return "gls"
    if "ups" in text:
        return "ups"
    if "usps" in text or "stamps" in text:
        return "usps"
    if "fedex" in text:
        return "fedex"
    if "dhl" in text:
        return "dhl"
    if "seur" in text:
        return "seur"
    if "inpost" in text:
        return "inpost"
    if "mondial" in text:
        return "mondial_relay"
    if "howdowo" in text or "fleet" in text:
        return "howdowo_fleet"
    if "shipstation" in text:
        return "shipstation"
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_")[:40]


def _carrier_label(raw: Any, key: str | None = None) -> str:
    key = key if key is not None else _carrier_key(raw)
    if key in _CARRIER_LABELS:
        return _CARRIER_LABELS[key]
    return str(raw or "").strip()


def _tracking_url(carrier_key: str, tracking_number: str) -> str:
    if not carrier_key or not tracking_number:
        return ""
    template = _CARRIER_TRACKING_URLS.get(carrier_key)
    if not template:
        return ""
    return template.format(tracking=quote(tracking_number, safe=""))


def _fulfillment_key(raw: Any) -> str:
    text = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if "self" in text or "seller" in text or "merchant" in text:
        return "self_ship"
    return "hodowo_direct"


def _order_status_key(raw: Any) -> str:
    status = str(raw or "").strip()
    if _RETURN_STATUS.search(status):
        return "returned"
    if re.search(r"pending|processing|placed|awaiting|on hold", status, re.IGNORECASE):
        return "pending"
    if _ORDER_DELIVERED_RE.search(status):
        return "delivered"
    if _ORDER_SHIPPED_RE.search(status):
        return "shipped"
    return "pending"


def _order_field(order: dict[str, Any], *keys: str, default: Any = "") -> Any:
    for key in keys:
        value = order.get(key)
        if value not in (None, ""):
            return value
    return default


def _destination_text(raw: Any) -> str:
    if isinstance(raw, dict):
        parts = [
            raw.get("line1") or raw.get("street"),
            raw.get("line2"),
            raw.get("postal_code") or raw.get("zip"),
            raw.get("city") or raw.get("town"),
            raw.get("country"),
        ]
        return ", ".join(str(part).strip() for part in parts if str(part or "").strip())
    return str(raw or "").strip()


def _order_date_label(when: dt.datetime | None, raw: Any, now: dt.datetime) -> str:
    if when is None:
        return str(raw or "")
    if when.date() == now.date():
        return f"Today, {when.strftime('%H:%M')}"
    if when.date() == (now - dt.timedelta(days=1)).date():
        return f"Yesterday, {when.strftime('%H:%M')}"
    return when.strftime("%b %d, %Y")


def _order_weight(order: dict[str, Any], shipment: dict[str, Any]) -> float:
    raw = _order_field(order, "weight_kg", default=shipment.get("weight_kg"))
    try:
        return round(float(raw or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _order_items_count(order: dict[str, Any], items: list[Any]) -> int:
    raw = _order_field(order, "items_count", default=None)
    if raw is not None:
        try:
            return max(1, int(raw))
        except (TypeError, ValueError):
            pass
    return max(1, len(items))


def _order_tracking_events(
    order: dict[str, Any], shipment: dict[str, Any], now: dt.datetime
) -> list[dict[str, Any]]:
    """The tracking timeline of an order: real carrier events, or the mock steps."""
    raw: list[dict[str, Any]] = []
    stored = shipment.get("tracking_events")
    if isinstance(stored, list) and stored:
        raw = [dict(event) for event in stored if isinstance(event, dict) and event.get("at")]
    elif shipment:
        paid_raw = order.get("paid_at")
        paid_ms = (
            int(paid_raw)
            if isinstance(paid_raw, (int, float)) and not isinstance(paid_raw, bool) and paid_raw > 0
            else None
        )
        if paid_ms:
            try:
                raw = [
                    dict(event)
                    for event in shipping.tracking_events(
                        shipment, paid_ms, int(now.timestamp() * 1000)
                    )
                    if event.get("at")
                ]
            except Exception:  # noqa: BLE001 - a broken shipment must not hide the order
                raw = []
    events: list[dict[str, Any]] = []
    for event in sorted(raw, key=lambda item: item.get("at") or 0):
        try:
            at = int(event.get("at"))
        except (TypeError, ValueError):
            continue
        code = str(event.get("code") or shipping.IN_TRANSIT)
        description = str(event.get("description") or "").strip() or _TRACKING_EVENT_LABELS.get(
            code, code.replace("_", " ").title()
        )
        moment = dt.datetime.fromtimestamp(at / 1000, tz=dt.timezone.utc).astimezone()
        events.append(
            {
                "code": code,
                "at": at,
                "at_iso": moment.isoformat(timespec="seconds"),
                "at_label": _order_date_label(moment, at, now),
                "description": description,
                "location": str(event.get("location") or "").strip() or None,
            }
        )
    return events


def _normalize_order(order: dict[str, Any], now: dt.datetime | None = None) -> dict[str, Any]:
    """Return the stable order shape shared by the table, CSV and labels."""
    now = now or dt.datetime.now()
    shipment = order.get("shipment") if isinstance(order.get("shipment"), dict) else {}
    items = order.get("items") if isinstance(order.get("items"), list) else []
    first_item = items[0] if items and isinstance(items[0], dict) else {}

    raw_status = str(order.get("status") or "Pending Dispatch").strip()
    status_key = _order_status_key(raw_status)
    fulfillment_key = _fulfillment_key(
        _order_field(
            order,
            "fulfillment_channel",
            "fulfillment",
            "shipping_method",
            default=_order_field(shipment, "method", "fulfillment_channel", default=""),
        )
    )
    carrier_raw = _order_field(
        order,
        "carrier",
        "shipping_carrier",
        default=shipment.get("carrier_name") or shipment.get("carrier", ""),
    )
    carrier_key = _carrier_key(carrier_raw)
    tracking_number = str(
        _order_field(
            order,
            "tracking_number",
            "tracking_code",
            default=shipment.get("tracking_number", ""),
        )
        or ""
    ).strip()
    tracking_events = _order_tracking_events(order, shipment, now)
    # The carrier is the source of truth for the progress of a booked parcel.
    if tracking_events and status_key != "returned":
        last_code = tracking_events[-1]["code"]
        if last_code == shipping.DELIVERED:
            status_key = "delivered"
            raw_status = _ORDER_STATUS_LABELS[status_key]
        elif last_code in (
            shipping.DROPPED_OFF,
            shipping.IN_TRANSIT,
            shipping.OUT_FOR_DELIVERY,
            shipping.READY_FOR_PICKUP,
        ):
            status_key = "shipped"
            raw_status = _ORDER_STATUS_LABELS[status_key]
    destination_raw = _order_field(
        order,
        "destination",
        "shipping_address",
        "address",
        default=shipment.get("destination", ""),
    )
    if not destination_raw:
        recipient = shipment.get("recipient") if isinstance(shipment.get("recipient"), dict) else {}
        destination_raw = _destination_text(
            {
                "street": recipient.get("street"),
                "zip": recipient.get("zip"),
                "city": recipient.get("city"),
                "country": recipient.get("country"),
            }
        )

    created_raw = order.get("created_at")
    created = _parse_order_date(created_raw, now)

    return {
        "id": str(order.get("id") or order.get("order_id") or ""),
        "appliance": str(
            order.get("appliance")
            or first_item.get("title")
            or "Marketplace order"
        ),
        "part_needed": str(
            order.get("part_needed")
            or first_item.get("title")
            or "OEM part"
        ),
        "sku": str(
            order.get("sku")
            or first_item.get("sku")
            or first_item.get("product_id")
            or ""
        ),
        "product_id": str(
            order.get("product_id") or first_item.get("product_id") or ""
        ),
        "customer": str(order.get("customer") or order.get("uid") or "Buyer"),
        "customer_email": str(
            order.get("customer_email")
            or order.get("email")
            or order.get("buyer_email")
            or ""
        ),
        "destination": _destination_text(destination_raw),
        "items_count": _order_items_count(order, items),
        "total": _round_money(_order_total(order)),
        "status": raw_status,
        "status_key": status_key,
        "status_label": _ORDER_STATUS_LABELS[status_key],
        "fulfillment_channel": fulfillment_key,
        "fulfillment_label": _FULFILLMENT_LABELS[fulfillment_key],
        "carrier": _carrier_label(carrier_raw, carrier_key),
        "carrier_key": carrier_key,
        "tracking_number": tracking_number,
        "tracking_url": _tracking_url(carrier_key, tracking_number),
        "tracking_events": tracking_events,
        "tracking_status": tracking_events[-1]["code"] if tracking_events else "",
        "has_label": bool(
            shipment.get("carrier") in shipping.CARRIERS
            or (isinstance(shipment.get("label"), dict) and shipment["label"].get("base64"))
        ),
        "label_url": str(order.get("label_url") or shipment.get("label_url") or ""),
        "shipment_provider": str(shipment.get("provider") or ""),
        "shipment_mode": str(shipment.get("mode") or ("mock" if shipment else "")),
        "fallback_reason": str(shipment.get("fallback_reason") or ""),
        "can_book_label": status_key in ("pending", "shipped"),
        "weight_kg": _order_weight(order, shipment),
        "created_at": str(created_raw or ""),
        "created_at_iso": created.isoformat() if created else "",
        "created_at_label": _order_date_label(created, created_raw, now),
        "shipped_at": str(order.get("shipped_at") or shipment.get("shipped_at") or ""),
        "delivered_at": str(
            order.get("delivered_at") or shipment.get("delivered_at") or ""
        ),
        "returned_at": str(order.get("returned_at") or ""),
        "expected_delivery": str(
            order.get("expected_delivery")
            or shipment.get("expected_delivery")
            or ""
        ),
        "return_reason": str(order.get("return_reason") or ""),
        "notes": str(order.get("notes") or ""),
    }


def _orders_summary(orders: list[dict[str, Any]], now: dt.datetime | None = None) -> dict[str, Any]:
    """Aggregate KPI counts and values from the normalized order list."""
    now = now or dt.datetime.now()
    counts = {key: 0 for key in ("all", "pending", "shipped", "delivered", "returned")}
    values = {key: 0.0 for key in counts}
    fulfillment = {"hodowo_direct": 0, "self_ship": 0}
    carrier_counts: dict[str, int] = {}
    orders_today = 0

    for order in orders:
        key = str(order.get("status_key") or "pending")
        if key not in counts:
            key = "pending"
        total = _order_total(order)
        counts[key] += 1
        counts["all"] += 1
        values[key] += total
        values["all"] += total

        channel = str(order.get("fulfillment_channel") or "hodowo_direct")
        fulfillment[channel] = fulfillment.get(channel, 0) + 1
        carrier = str(order.get("carrier") or "").strip()
        if carrier:
            carrier_counts[carrier] = carrier_counts.get(carrier, 0) + 1

        created = _parse_order_date(order.get("created_at"), now)
        if created is not None and created.date() == now.date():
            orders_today += 1

    return {
        "total": counts["all"],
        "orders_today": orders_today,
        "counts": counts,
        "values": {key: _round_money(value) for key, value in values.items()},
        "gmv": _round_money(values["all"]),
        "pending_value": _round_money(values["pending"]),
        "average_order_value": (
            _round_money(values["all"] / counts["all"]) if counts["all"] else 0.0
        ),
        "return_rate": _percent(counts["returned"], counts["all"]),
        "fulfillment": fulfillment,
        "carrier_counts": carrier_counts,
    }


def _from_epoch(value: float) -> dt.datetime | None:
    milliseconds = value if value > 1e12 else value * 1000 if value > 1e9 else None
    if milliseconds is None:
        return None
    try:
        return dt.datetime.fromtimestamp(milliseconds / 1000.0)
    except (OverflowError, OSError, ValueError):
        return None


def _parse_order_date(raw: Any, now: dt.datetime) -> dt.datetime | None:
    """Parse the several shapes orders store: epoch, ISO, ``Today, 14:22``, ``Yesterday``."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return _from_epoch(float(raw))

    text = str(raw).strip()
    if not text:
        return None
    if _NUMERIC_RE.match(text):
        return _from_epoch(float(text))

    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone().replace(tzinfo=None)
        return parsed
    except ValueError:
        pass

    today = re.match(r"^today(?:\s*,\s*(\d{1,2}):(\d{2}))?", text, re.IGNORECASE)
    if today:
        date = dt.datetime(now.year, now.month, now.day)
        if today.group(1) and today.group(2):
            date = date.replace(hour=int(today.group(1)), minute=int(today.group(2)))
        return date

    yesterday = re.match(
        r"^yesterday(?:\s*,\s*(\d{1,2}):(\d{2}))?", text, re.IGNORECASE
    )
    if yesterday:
        date = dt.datetime(now.year, now.month, now.day) - dt.timedelta(days=1)
        if yesterday.group(1) and yesterday.group(2):
            date = date.replace(hour=int(yesterday.group(1)), minute=int(yesterday.group(2)))
        else:
            date = date.replace(hour=12)
        return date

    return None


def _to_ms(value: dt.datetime) -> int:
    return int(value.timestamp() * 1000)


def _coerce_ms(raw: Any) -> int | None:
    """Normalise a client timestamp (epoch seconds/millis or ISO text) to millis."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        value = float(raw)
        return int(value * 1000) if value < 1e12 else int(value)
    text = str(raw).strip()
    if not text:
        return None
    if _NUMERIC_RE.match(text):
        value = float(text)
        return int(value * 1000) if value < 1e12 else int(value)
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return int(parsed.timestamp() * 1000)


def _range_window(range_key: str) -> tuple[str, str, dt.datetime, dt.datetime, dt.datetime]:
    key = range_key if range_key in _RANGE_LABELS else "30d"
    now = dt.datetime.now()
    day_start = dt.datetime(now.year, now.month, now.day)
    if key == "7d":
        start = day_start - dt.timedelta(days=6)
    elif key == "90d":
        start = day_start - dt.timedelta(days=90)
    elif key == "ytd":
        start = dt.datetime(now.year, 1, 1)
    else:
        start = day_start - dt.timedelta(days=29)
    duration = now - start
    return key, _RANGE_LABELS[key], start, start - duration, now


def _build_buckets(range_key: str, now: dt.datetime) -> list[dict[str, Any]]:
    buckets: list[dict[str, Any]] = []

    def add(label: str, start: dt.datetime, end: dt.datetime) -> None:
        buckets.append(
            {
                "label": label,
                "start": start,
                "end": end,
                "revenue": 0.0,
                "orders": 0,
                "matched_orders": 0,
                "product_views": 0,
                "ai_diagnostics": 0,
                "ai_matches": 0,
                "viewed_skus": set(),
                "sold_skus": set(),
            }
        )

    day_start = dt.datetime(now.year, now.month, now.day)
    if range_key == "7d":
        first = day_start - dt.timedelta(days=6)
        for index in range(7):
            start = first + dt.timedelta(days=index)
            add(start.strftime("%a"), start, start + dt.timedelta(days=1))
    elif range_key == "30d":
        first = day_start - dt.timedelta(days=29)
        for index in range(6):
            start = first + dt.timedelta(days=index * 5)
            add(f"{start.strftime('%b')} {start.day}", start, start + dt.timedelta(days=5))
    elif range_key == "90d":
        first = day_start - dt.timedelta(days=90)
        for index in range(13):
            start = first + dt.timedelta(days=index * 7)
            add(f"{start.strftime('%b')} {start.day}", start, start + dt.timedelta(days=7))
    else:
        for index in range(now.month):
            start = dt.datetime(now.year, index + 1, 1)
            end = dt.datetime(now.year, index + 2, 1) if index + 1 < 12 else dt.datetime(now.year + 1, 1, 1)
            add(start.strftime("%b"), start, end)
    return buckets


def _bucket_for(buckets: list[dict[str, Any]], when: dt.datetime) -> dict[str, Any] | None:
    for bucket in buckets:
        if bucket["start"] <= when < bucket["end"]:
            return bucket
    return None


def _product_key(product: dict[str, Any] | None) -> str:
    return str((product or {}).get("sku") or "").strip().lower()


def _find_product(
    order: dict[str, Any],
    by_sku: dict[str, dict[str, Any]],
    by_title: dict[str, dict[str, Any]],
    by_id: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    sku = str(order.get("sku") or "").strip().lower()
    if sku and sku in by_sku:
        return by_sku[sku]
    product_id = str(order.get("product_id") or "").strip()
    if product_id and product_id in by_id:
        return by_id[product_id]
    title = str(order.get("part_needed") or "").strip().lower()
    return by_title.get(title) if title else None


def _event_key(
    event: dict[str, Any],
    by_sku: dict[str, dict[str, Any]],
    by_id: dict[str, dict[str, Any]],
) -> str:
    sku = str(event.get("sku") or "").strip().lower()
    if sku:
        return sku
    product_id = str(event.get("product_id") or "").strip()
    if product_id:
        product = by_id.get(product_id)
        if product:
            return _product_key(product)
        return f"id:{product_id.lower()}"
    return ""


def _telemetry_summary(
    events: list[dict[str, Any]],
    by_sku: dict[str, dict[str, Any]],
    by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    views = 0
    diagnostics = 0
    matches = 0
    views_by_sku: dict[str, int] = {}
    matches_by_sku: dict[str, int] = {}
    viewed_skus: set[str] = set()
    sessions: set[str] = set()

    for event in events:
        event_type = str(event.get("event_type") or "")
        key = _event_key(event, by_sku, by_id)
        if event.get("session_id"):
            sessions.add(str(event["session_id"]))
        if event_type == "product_view":
            views += 1
            if key:
                views_by_sku[key] = views_by_sku.get(key, 0) + 1
                viewed_skus.add(key)
        elif event_type == "ai_diagnostic":
            diagnostics += 1
        elif event_type == "ai_match":
            matches += 1
            if key:
                matches_by_sku[key] = matches_by_sku.get(key, 0) + 1

    return {
        "views": views,
        "diagnostics": diagnostics,
        "matches": matches,
        "views_by_sku": views_by_sku,
        "matches_by_sku": matches_by_sku,
        "viewed_skus": viewed_skus,
        "sessions": sessions,
    }


def _warranty_count(
    current_orders: list[tuple[dict[str, Any], dt.datetime | None, dict[str, Any] | None]],
    events: list[dict[str, Any]],
) -> int:
    order_ids: set[str] = set()
    anonymous = 0
    for order, _when, _product in current_orders:
        if _WARRANTY_STATUS.search(_order_status(order)):
            order_id = str(order.get("id") or "")
            if order_id:
                order_ids.add(order_id)
            else:
                anonymous += 1
    for event in events:
        if event.get("event_type") != "warranty_escalation":
            continue
        order_id = str((event.get("metadata") or {}).get("order_id") or "")
        if order_id:
            order_ids.add(order_id)
        else:
            anonymous += 1
    return len(order_ids) + anonymous


def _analytics_payload(company_id: str, range_key: str) -> dict[str, Any]:
    products = _load_company_products(company_id)
    orders = _load_company_orders(company_id)
    key, label, start, previous_start, now = _range_window(range_key)

    by_sku: dict[str, dict[str, Any]] = {}
    by_title: dict[str, dict[str, Any]] = {}
    by_id: dict[str, dict[str, Any]] = {}
    for product in products:
        sku = _product_key(product)
        if sku:
            by_sku[sku] = product
        title = str(product.get("title") or "").strip().lower()
        if title:
            by_title[title] = product
        product_id = str(product.get("id") or "")
        if product_id:
            by_id[product_id] = product

    dated_orders = [
        (
            order,
            _parse_order_date(order.get("created_at"), now),
            _find_product(order, by_sku, by_title, by_id),
        )
        for order in orders
    ]
    current_orders = [
        (order, when, product)
        for order, when, product in dated_orders
        if (when or now) >= start and (when or now) <= now
    ]
    previous_orders = [
        (order, when, product)
        for order, when, product in dated_orders
        if when is not None and previous_start <= when < start
    ]

    current_events = seller_telemetry.list_events(company_id, _to_ms(start), _to_ms(now) + 1)
    previous_events = seller_telemetry.list_events(company_id, _to_ms(previous_start), _to_ms(start))
    current_telemetry = _telemetry_summary(current_events, by_sku, by_id)
    previous_telemetry = _telemetry_summary(previous_events, by_sku, by_id)

    revenue = sum(_order_total(order) for order, _when, _product in current_orders)
    previous_revenue = sum(_order_total(order) for order, _when, _product in previous_orders)
    matched_orders = [(order, when, product) for order, when, product in current_orders if product]
    previous_matched = [(order, when, product) for order, when, product in previous_orders if product]

    sold_skus = {
        _product_key(product) or str(order.get("sku") or "").strip().lower()
        for order, _when, product in matched_orders
    }
    sold_skus.discard("")
    previous_sold_skus = {
        _product_key(product) or str(order.get("sku") or "").strip().lower()
        for order, _when, product in previous_matched
    }
    previous_sold_skus.discard("")

    active_skus = [product for product in products if str(product.get("status") or "") != "Draft"]

    fulfilled = [
        (order, when, product)
        for order, when, product in current_orders
        if _order_status(order) in _FULFILLED_STATUSES
    ]
    returned = [
        (order, when, product)
        for order, when, product in current_orders
        if _RETURN_STATUS.search(_order_status(order))
    ]
    returned_skus = {_product_key(product) for _order, _when, product in returned if product}
    matched_skus = {_product_key(product) for _order, _when, product in matched_orders if product}

    average_order_value = revenue / len(current_orders) if current_orders else 0.0
    previous_average_order_value = (
        previous_revenue / len(previous_orders) if previous_orders else 0.0
    )

    viewed_skus = current_telemetry["viewed_skus"]
    converted_viewed = viewed_skus & sold_skus
    conversion = _percent(len(converted_viewed), len(viewed_skus))
    previous_conversion = _percent(
        len(previous_telemetry["viewed_skus"] & previous_sold_skus),
        len(previous_telemetry["viewed_skus"]),
    )

    ai_share = _percent(current_telemetry["matches"], current_telemetry["diagnostics"])
    previous_ai_share = _percent(
        previous_telemetry["matches"], previous_telemetry["diagnostics"]
    )

    buckets = _build_buckets(key, now)
    for order, when, product in current_orders:
        bucket = _bucket_for(buckets, when or now)
        if bucket is None:
            continue
        bucket["revenue"] += _order_total(order)
        bucket["orders"] += 1
        if product:
            bucket["matched_orders"] += 1
            bucket_key = _product_key(product)
            if bucket_key:
                bucket["sold_skus"].add(bucket_key)
    for event in current_events:
        occurred = dt.datetime.fromtimestamp(int(event.get("occurred_at") or 0) / 1000.0)
        bucket = _bucket_for(buckets, occurred)
        if bucket is None:
            continue
        event_type = str(event.get("event_type") or "")
        event_key = _event_key(event, by_sku, by_id)
        if event_type == "product_view":
            bucket["product_views"] += 1
            if event_key:
                bucket["viewed_skus"].add(event_key)
        elif event_type == "ai_diagnostic":
            bucket["ai_diagnostics"] += 1
        elif event_type == "ai_match":
            bucket["ai_matches"] += 1

    series = [
        {
            "label": bucket["label"],
            "revenue": _round_money(bucket["revenue"]),
            "orders": bucket["orders"],
            "matched_orders": bucket["matched_orders"],
            "ai_matches": bucket["ai_matches"],
            "product_views": bucket["product_views"],
        }
        for bucket in buckets
    ]

    category_revenue: dict[str, float] = {}
    for order, _when, product in matched_orders:
        category = str((product or {}).get("category") or "").strip() or "Uncategorized"
        category_revenue[category] = category_revenue.get(category, 0.0) + _order_total(order)
    previous_category_revenue: dict[str, float] = {}
    for order, _when, product in previous_matched:
        category = str((product or {}).get("category") or "").strip() or "Uncategorized"
        previous_category_revenue[category] = (
            previous_category_revenue.get(category, 0.0) + _order_total(order)
        )

    total_category_revenue = sum(category_revenue.values())
    category_rows = [
        {
            "name": category,
            "revenue": _round_money(value),
            "share": _percent(value, total_category_revenue),
            "growth_pct": _delta_percent(value, previous_category_revenue.get(category, 0.0)),
        }
        for category, value in category_revenue.items()
    ]
    category_rows.sort(key=lambda row: (-row["revenue"], row["name"]))
    fastest_growing = next(
        (
            row
            for row in sorted(
                (
                    row
                    for row in category_rows
                    if row["growth_pct"] is not None and row["growth_pct"] > 0
                ),
                key=lambda row: row["growth_pct"],
                reverse=True,
            )
        ),
        None,
    )

    lifetime_sales: dict[str, int] = {}
    for order in orders:
        sku = str(order.get("sku") or "").strip().lower()
        if sku:
            lifetime_sales[sku] = lifetime_sales.get(sku, 0) + 1

    order_aggregates: dict[str, dict[str, float]] = {}
    for order, _when, product in matched_orders:
        sku = _product_key(product)
        if not sku:
            continue
        aggregate = order_aggregates.setdefault(sku, {"orders": 0, "revenue": 0.0})
        aggregate["orders"] += 1
        aggregate["revenue"] += _order_total(order)

    top_skus: list[dict[str, Any]] = []
    for product in products:
        sku = _product_key(product)
        aggregate = order_aggregates.get(sku, {"orders": 0, "revenue": 0.0})
        views = current_telemetry["views_by_sku"].get(sku, 0)
        matches = current_telemetry["matches_by_sku"].get(sku, 0)
        if not aggregate["orders"] and not views and not matches:
            continue
        top_skus.append(
            {
                "sku": str(product.get("sku") or ""),
                "title": str(product.get("title") or "").strip() or "Untitled product",
                "stock": int(product.get("stock") or 0),
                "views": views,
                "ai_matches": matches,
                "orders": int(aggregate["orders"]),
                "matched_orders": int(aggregate["orders"]),
                "units_sold": max(int(product.get("sales") or 0), lifetime_sales.get(sku, 0)),
                "revenue": _round_money(aggregate["revenue"]),
            }
        )
    top_skus.sort(
        key=lambda row: (-row["revenue"], -row["orders"], -row["views"], row["title"])
    )
    top_skus = top_skus[:5]

    return_rate = _percent(len(returned), len(current_orders))
    fitment_accuracy = (
        _percent(
            len([sku for sku in matched_skus if sku not in returned_skus]),
            len(matched_skus),
        )
        if matched_skus
        else 0.0
    )
    defect_free_dispatch = _percent(
        len([order for order, _when, _product in fulfilled if not _RETURN_STATUS.search(_order_status(order))]),
        len(fulfilled) + len(returned),
    )

    return {
        "range": {
            "key": key,
            "label": label,
            "start": start.isoformat(),
            "end": now.isoformat(),
        },
        "kpis": {
            "gmv": _round_money(revenue),
            "previous_gmv": _round_money(previous_revenue),
            "gmv_delta_pct": _delta_percent(revenue, previous_revenue),
            "gmv_sparkline": [point["revenue"] for point in series],
            "catalog_conversion": conversion,
            "conversion_delta_pp": (
                round(conversion - previous_conversion, 1)
                if previous_telemetry["viewed_skus"]
                else None
            ),
            "sold_skus": len(sold_skus),
            "active_skus": len(active_skus),
            "viewed_skus": len(viewed_skus),
            "product_views": current_telemetry["views"],
            "unique_sessions": len(current_telemetry["sessions"]),
            "conversion_sparkline": [
                _percent(
                    len(bucket["viewed_skus"] & bucket["sold_skus"]),
                    len(bucket["viewed_skus"]),
                )
                for bucket in buckets
            ],
            "average_order_value": _round_money(average_order_value),
            "aov_delta_amount": (
                round(average_order_value - previous_average_order_value, 2)
                if previous_orders
                else None
            ),
            "fulfilled_orders": len(fulfilled),
            "aov_sparkline": [
                _round_money(bucket["revenue"] / bucket["orders"]) if bucket["orders"] else 0
                for bucket in buckets
            ],
            "ai_matched_share": ai_share,
            "ai_matched_delta_pp": (
                round(ai_share - previous_ai_share, 1)
                if previous_telemetry["diagnostics"]
                else None
            ),
            "ai_matches": current_telemetry["matches"],
            "ai_diagnostics": current_telemetry["diagnostics"],
            "ai_matched_orders": len(matched_orders),
            "total_orders": len(current_orders),
            "ai_matched_sparkline": [
                _percent(bucket["ai_matches"], bucket["ai_diagnostics"])
                for bucket in buckets
            ],
        },
        "series": series,
        "categories": category_rows[:4],
        "fastest_growing": (
            {"name": fastest_growing["name"], "growth_pct": fastest_growing["growth_pct"]}
            if fastest_growing
            else None
        ),
        "top_skus": top_skus,
        "total_skus": len(products),
        "total_views": current_telemetry["views"],
        "total_ai_diagnostics": current_telemetry["diagnostics"],
        "total_ai_matches": current_telemetry["matches"],
        "unique_sessions": len(current_telemetry["sessions"]),
        "quality": {
            "return_rate": return_rate,
            "returned_orders": len(returned),
            "total_orders": len(current_orders),
            "fitment_accuracy": fitment_accuracy,
            "defect_free_dispatch": defect_free_dispatch,
            "warranty_escalations": _warranty_count(current_orders, current_events),
        },
    }


_CLASSIFICATION_DEFAULTS: dict[str, dict[str, str]] = {
    "replacement": {
        "badge": "OEM Replacement",
        "badge_style": "secondary",
        "condition": "Brand New OEM",
        "category": "Water Circulation & Drain Modules",
    },
    "appliance": {
        "badge": "Full Device",
        "badge_style": "primary",
        "condition": "Factory Boxed",
        "category": "Major Household Appliances",
    },
    "accessory": {
        "badge": "Care Kit",
        "badge_style": "tertiary",
        "condition": "Brand New OEM",
        "category": "Cleaning & Decalcification Solutions",
    },
}


def _ensure_company_seed(company_id: str) -> list[dict[str, Any]]:
    if company_id not in _company_products:
        _company_products[company_id] = []
    if company_id not in _company_orders:
        _company_orders[company_id] = []
    if company_id not in _company_brands:
        _company_brands[company_id] = []
    return _company_products[company_id]


# User-created compatibility brands per company (starts empty; created on 1st use)
_company_brands: dict[str, list[str]] = {}


def _normalize_firestore_product(doc_id: str, data: dict[str, Any], source_collection: str) -> dict[str, Any]:
    """Normalize an existing `partner_products` or `parts` Firestore document for the Seller Dashboard."""
    price = data.get("price")
    if price is None and data.get("price_cents") is not None:
        price = round(float(data["price_cents"]) / 100.0, 2)
    stock = int(data.get("stock") or 0)
    status = data.get("status") or _compute_status(stock)
    is_part = source_collection == "parts" or data.get("listing_kind") in ("part", "replacement")
    return {
        **data,
        "id": data.get("id") or doc_id,
        "company_id": data.get("company_id") or data.get("partner_id") or "",
        "partner_id": data.get("partner_id") or data.get("company_id") or "",
        "badge": data.get("badge") or ("OEM Replacement" if is_part else "Full Device"),
        "badge_style": data.get("badge_style") or ("secondary" if is_part else "primary"),
        "sku": data.get("sku") or doc_id,
        "title": data.get("title") or "Untitled Product",
        "category": data.get("category") or "Appliance Parts",
        "compatibility": data.get("compatibility") or (f"{data.get('brand', '')} {data.get('model', '')}".strip() or "Universal"),
        "compatibility_note": data.get("compatibility_note") or "OEM Verified Fit",
        "condition": data.get("condition") or "Brand New OEM",
        "price": float(price or 0.0),
        "price_note": data.get("price_note") or "Direct Partner Price",
        "stock": stock,
        "warehouse_note": data.get("warehouse_note") or ("Reorder suggested" if 0 < stock <= 10 else "Warehouse Central"),
        "sales": int(data.get("sales") or 0),
        "status": status,
        "image_url": data.get("image_url")
        or "https://lh3.googleusercontent.com/aida-public/AB6AXuDJh2FiaIySl-p3lQNmUTp82QGJAjIDDPKbBflQJNnwtLWPZSoMI8hRt3bosky4vY39ptf8YfmJj0IqdfQCrg0-IzCqoYy2sovD44loisWU4MnqwJluhaFe-WKRzKLtL6A_ObqPhVMynn8pxlzEfAAyXB309hnkEPABWzdnkWdITyXS4rW9cLEEbLL3lzrxWpovDgR8_HYB6RKmGCH2oReRYUqGrtQt5Mi-2-ottLE",
    }


def _load_company_products(company_id: str) -> list[dict[str, Any]]:
    """Read products from existing `partner_products` and `parts` Firestore collections."""
    db = _db()
    if db is not None:
        try:
            items: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            for col in ("partner_products", "parts"):
                for doc in db.collection(col).where("partner_id", "==", company_id).stream():
                    if doc.exists and doc.id not in seen_ids:
                        seen_ids.add(doc.id)
                        items.append(_normalize_firestore_product(doc.id, doc.to_dict() or {}, col))
            if items:
                _company_products[company_id] = items
                return items
        except Exception:
            pass
    return list(_ensure_company_seed(company_id))


def _save_product_doc(product: dict[str, Any]) -> None:
    """Persist product/draft to existing `partner_products` collection with canonical fields."""
    db = _db()
    if db is not None:
        try:
            company_id = product.get("company_id") or product.get("partner_id") or ""
            payload = {
                **product,
                "partner_id": company_id,
                "price_cents": int(round(float(product.get("price") or 0) * 100)),
                "available": product.get("status") in ("Active", "Low Stock"),
            }
            db.collection("partner_products").document(product["id"]).set(payload, merge=True)
        except Exception:
            pass


def _delete_product_doc(product_id: str) -> None:
    db = _db()
    if db is not None:
        try:
            db.collection("partner_products").document(product_id).delete()
        except Exception:
            pass


def _load_company_orders(company_id: str) -> list[dict[str, Any]]:
    """Read orders from existing `orders` Firestore collection where `seller_id == company_id`."""
    db = _db()
    if db is not None:
        try:
            docs = db.collection("orders").where("seller_id", "==", company_id).stream()
            items = []
            for doc in docs:
                if not doc.exists:
                    continue
                data = doc.to_dict() or {}
                total = data.get("total")
                if total is None and data.get("total_cents") is not None:
                    total = round(float(data["total_cents"]) / 100.0, 2)
                first_item = (data.get("items") or [{}])[0]
                shipment = (
                    data.get("shipment") if isinstance(data.get("shipment"), dict) else {}
                )
                items.append(
                    {
                        **data,
                        "id": data.get("order_id") or doc.id,
                        "appliance": data.get("appliance") or first_item.get("title") or "Marketplace Order",
                        "part_needed": data.get("part_needed") or first_item.get("title") or "OEM Part",
                        "sku": data.get("sku") or first_item.get("sku") or first_item.get("product_id") or "",
                        # Kept separately so an order can be matched to a partner
                        # product even when the marketplace id is not the SKU.
                        "product_id": data.get("product_id") or first_item.get("product_id") or "",
                        "customer": data.get("customer") or data.get("uid") or "Buyer",
                        "customer_email": data.get("customer_email") or data.get("email") or "",
                        "destination": data.get("destination")
                        or data.get("shipping_address")
                        or data.get("address")
                        or shipment.get("destination")
                        or "",
                        "items_count": data.get("items_count") or len(data.get("items") or []),
                        "total": float(total or 0.0),
                        "status": data.get("status") or "Pending Dispatch",
                        "fulfillment_channel": data.get("fulfillment_channel")
                        or shipment.get("method")
                        or "",
                        "carrier": data.get("carrier")
                        or shipment.get("carrier_name")
                        or shipment.get("carrier")
                        or "",
                        "tracking_number": data.get("tracking_number")
                        or shipment.get("tracking_number")
                        or "",
                        "label_url": data.get("label_url") or shipment.get("label_url") or "",
                        "weight_kg": data.get("weight_kg") or shipment.get("weight_kg"),
                        "created_at": str(data.get("created_at") or ""),
                    }
                )
            if items:
                _company_orders[company_id] = items
                return items
        except Exception:
            pass
    _ensure_company_seed(company_id)
    return list(_company_orders.get(company_id, []))


def _save_order_doc(company_id: str, order: dict[str, Any]) -> None:
    db = _db()
    if db is not None:
        try:
            db.collection("orders").document(order["id"]).set(
                {**order, "seller_id": company_id}, merge=True
            )
        except Exception:
            pass


def _persist_order_shipment(company_id: str, order: dict[str, Any]) -> None:
    """Persist a tracking refresh of a single order without rewriting the rest."""
    db = _db()
    if db is not None:
        try:
            db.collection("orders").document(order["id"]).update(
                {"shipment": order.get("shipment")}
            )
        except Exception:
            pass


def _load_company_brands(company_id: str) -> list[str]:
    """Read `compatibility_brands` stored directly on `partners/{company_id}`."""
    db = _db()
    if db is not None:
        try:
            snap = db.collection("partners").document(company_id).get()
            if snap.exists:
                brands = (snap.to_dict() or {}).get("compatibility_brands") or []
                _company_brands[company_id] = list(brands)
                return list(brands)
        except Exception:
            pass
    _ensure_company_seed(company_id)
    return list(_company_brands.get(company_id, []))


def _save_company_brands(company_id: str, brands: list[str]) -> None:
    db = _db()
    if db is not None:
        try:
            db.collection("partners").document(company_id).set(
                {"compatibility_brands": brands}, merge=True
            )
        except Exception:
            pass


def _load_company_reviews(company_id: str, products: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Load real reviews for a company's products from Firestore `reviews`, or fallback store."""
    db = _db()
    if db is not None:
        try:
            product_ids = {p["id"] for p in products}
            seen: dict[str, dict[str, Any]] = {}
            for doc in db.collection("reviews").where("company_id", "==", company_id).stream():
                data = doc.to_dict() or {}
                seen[doc.id] = {**data, "id": doc.id}
            if product_ids:
                for doc in db.collection("reviews").stream():
                    data = doc.to_dict() or {}
                    if data.get("product_id") in product_ids and doc.id not in seen:
                        seen[doc.id] = {**data, "id": doc.id}
            if seen:
                items = list(seen.values())
                _company_reviews[company_id] = items
                return items
        except Exception:
            pass
    return list(_company_reviews.get(company_id, []))


def _save_review_doc(review: dict[str, Any]) -> None:
    db = _db()
    if db is not None:
        try:
            db.collection("reviews").document(review["id"]).set(review)
        except Exception:
            pass


def _compute_company_rating(company_id: str, products: list[dict[str, Any]]) -> tuple[float, int]:
    """Compute real average rating & review count from Firestore/store reviews for this company."""
    reviews = _load_company_reviews(company_id, products)
    ratings = [float(r["rating"]) for r in reviews if isinstance(r.get("rating"), (int, float))]
    if ratings:
        return round(sum(ratings) / len(ratings), 1), len(ratings)
    return 0.0, 0


@sellers_router.get("/companies")
async def list_companies(q: Optional[str] = None) -> dict[str, Any]:
    """Return only verified companies for the seller registration autocomplete.

    Pending companies are deliberately hidden: otherwise an attacker could
    register a well-known name first and appear as a legitimate option to the
    next seller.
    """
    results = [c for c in _registered_companies.values() if _company_is_verified(c)]
    if q and q.strip():
        needle = q.strip().lower()
        results = [
            c
            for c in results
            if needle in str(c.get("legal_name", "")).lower()
            or needle in str(c.get("vat_id", "")).lower()
        ]
    return {"companies": [_company_public(c) for c in results]}


@sellers_router.post("/register/start", status_code=202)
async def start_seller_registration(
    req: SellerRegisterRequest, request: fastapi.Request
) -> dict[str, Any]:
    """Validate the registration, decide the verification path and send an OTP.

    Existing company + matching corporate domain -> an admin must approve.
    Existing company + unknown domain           -> manual review.
    New company                                 -> GLEIF + VAT verification.
    """
    email = seller_auth.normalize_email(req.email)
    if not seller_auth.is_corporate_email(email):
        raise fastapi.HTTPException(
            status_code=422,
            detail=(
                "Use a valid corporate work email. Consumer mailboxes (Gmail, "
                "Outlook, etc.) and disposable addresses cannot verify a company."
            ),
        )
    if _find_seller_by_email(email):
        raise fastapi.HTTPException(
            status_code=409,
            detail="A seller with this corporate work email is already registered.",
        )

    client_ip = request.client.host if request.client else "unknown"
    _rate_limit_registration(client_ip, email)

    domain = seller_auth.email_domain(email)
    company: dict[str, Any] | None = None
    if req.company_id:
        company = _get_company(req.company_id)
        if not company:
            raise fastapi.HTTPException(status_code=404, detail="Company not found.")
        if not _company_is_verified(company):
            raise fastapi.HTTPException(
                status_code=409,
                detail=(
                    "That company is still pending verification. Ask an existing "
                    "administrator to invite you instead."
                ),
            )
    else:
        company = next(
            (
                c
                for c in _registered_companies.values()
                if _company_is_verified(c)
                and (
                    str(c.get("legal_name", "")).strip().lower()
                    == req.company_name.strip().lower()
                    or (
                        req.vat_id
                        and str(c.get("vat_id", "")).strip().lower()
                        == req.vat_id.strip().lower()
                    )
                )
            ),
            None,
        )

    if company is None:
        pending = next(
            (
                c
                for c in _registered_companies.values()
                if domain
                in {
                    seller_auth.normalize_domain(str(d))
                    for d in [
                        *c.get("domains", []),
                        *c.get("pending_domains", []),
                    ]
                }
                and str(c.get("status") or "") in {"pending_domain", "pending_review"}
            ),
            None,
        )
        if pending:
            raise fastapi.HTTPException(
                status_code=409,
                detail=(
                    "A company registration for this email domain is already "
                    "awaiting verification. Ask your colleague to finish it or "
                    "contact support."
                ),
            )
        intended_status = "pending_review"
        verification_path = "gleif_verification"
    else:
        invited = any(
            seller_auth.normalize_email(str(invite.get("email") or "")) == email
            for invite in company.get("invitations", [])
        )
        allowed_domains = _company_domains(company)
        if invited:
            intended_status = "active"
            verification_path = "invitation"
        elif seller_auth.domain_in_list(domain, allowed_domains):
            intended_status = "pending_admin_approval"
            verification_path = "admin_approval"
        else:
            intended_status = "pending_review"
            verification_path = "manual_review"

    challenge_id = secrets.token_urlsafe(24)
    code = seller_auth.generate_otp()
    challenge = {
        "id": challenge_id,
        "email": email,
        "code_hash": seller_auth.hash_otp(challenge_id, code),
        "created_at": time.time(),
        "expires_at": time.time() + _REGISTRATION_CHALLENGE_TTL_SECONDS,
        "attempts": 0,
        "company_id": company["id"] if company else None,
        "intended_status": intended_status,
        "verification_path": verification_path,
        "domain": domain,
        "payload": {
            "company_name": req.company_name.strip(),
            "classification": req.classification,
            "vat_id": req.vat_id.strip(),
            "lei": (req.lei or "").strip().upper(),
            "warehouse_location": req.warehouse_location.strip(),
            "phone": req.phone.strip(),
            "contact_name": req.contact_name.strip(),
            "password_hash": seller_auth.hash_password(req.password),
        },
    }
    _save_challenge(challenge_id, challenge)

    sent = seller_auth.send_verification_email(
        email, code, req.company_name.strip()
    )
    response: dict[str, Any] = {
        "success": True,
        "registration_id": challenge_id,
        "email": email,
        "domain": domain,
        "company_id": company["id"] if company else None,
        "company_name": company.get("legal_name") if company else req.company_name.strip(),
        "verification_path": verification_path,
        "requires_email_verification": True,
        "email_sent": sent,
        "email_configured": seller_auth.email_delivery_configured(),
        "message": "Enter the verification code sent to your work email.",
    }
    if not sent and seller_auth.is_development_environment():
        # Local development and previews have no mail provider. Never expose
        # the OTP in production.
        response["dev_code"] = code
        response["message"] = (
            "Email delivery is not configured; use the development code shown below."
        )
    return response


@sellers_router.post("/register/verify", status_code=201)
async def verify_seller_registration(
    req: SellerRegisterVerifyRequest,
    request: fastapi.Request,
) -> dict[str, Any]:
    """Consume the OTP and create the seller/company in the right pending state."""
    challenge = _get_challenge(req.registration_id)
    if not challenge:
        raise fastapi.HTTPException(
            status_code=404, detail="Registration challenge not found or already used."
        )
    if float(challenge.get("expires_at", 0)) < time.time():
        _delete_challenge(req.registration_id)
        raise fastapi.HTTPException(
            status_code=410, detail="The verification code expired. Please start again."
        )
    if int(challenge.get("attempts", 0)) >= _REGISTRATION_MAX_CODE_ATTEMPTS:
        raise fastapi.HTTPException(
            status_code=429,
            detail="Too many incorrect codes. Please start the registration again.",
        )
    if not seller_auth.verify_otp(
        req.registration_id, req.code, str(challenge.get("code_hash") or "")
    ):
        challenge["attempts"] = int(challenge.get("attempts", 0)) + 1
        _save_challenge(req.registration_id, challenge)
        raise fastapi.HTTPException(status_code=400, detail="Incorrect verification code.")

    _delete_challenge(req.registration_id)
    payload = challenge.get("payload") or {}
    email = str(challenge.get("email") or "")
    if _find_seller_by_email(email):
        raise fastapi.HTTPException(
            status_code=409,
            detail="A seller with this corporate work email is already registered.",
        )

    company_id = str(challenge.get("company_id") or "")
    company = _get_company(company_id) if company_id else None
    is_new_company = company is None
    domain = str(challenge.get("domain") or seller_auth.email_domain(email))
    vat_validation: dict[str, Any] = {}
    gleif_validation: dict[str, Any] = {}

    if is_new_company:
        company_id = f"comp-{uuid.uuid4().hex[:8]}"
        legal_name = str(payload.get("company_name") or "").strip()
        vat_id = str(payload.get("vat_id") or "").strip()
        vat_validation = await seller_auth.validate_vat(vat_id)
        gleif_validation = await seller_auth.lookup_gleif_entity(
            legal_name,
            country=seller_auth.vat_country(vat_id),
            lei=str(payload.get("lei") or ""),
        )
        first_word = legal_name.split()[0] if legal_name.split() else legal_name
        classification = str(payload.get("classification") or "oem")
        classification_labels = {
            "oem": "OEM Manufacturer & Tier 1 Supplier",
            "depot": "Independent Repair Depot (Large Scale)",
            "refurb": "Authorized Refurbisher (Certified Grade-A)",
            "aftermarket": "Aftermarket Precision Fabricator",
        }
        company_verified = (
            vat_validation.get("valid") is not False
            and gleif_validation.get("found") is True
        )
        company = {
            "id": company_id,
            "legal_name": legal_name,
            "short_name": f"{first_word} Official Partner",
            "display_hub": f"{first_word} Logistics Hub",
            "classification": classification,
            "classification_label": classification_labels.get(
                classification, classification
            ),
            "vat_id": vat_id,
            "phone": str(payload.get("phone") or "").strip(),
            "warehouse_location": str(payload.get("warehouse_location") or "").strip(),
            "partner_tier": 1 if classification == "oem" else 2,
            "domains": [domain] if domain else [],
            "gleif_verification": gleif_validation,
            "vat_validation": vat_validation,
            "status": "verified" if company_verified else "pending_review",
            "verified": company_verified,
            "created_at": _now_iso(),
        }
        if company_verified:
            company["verified_at"] = _now_iso()
            company["verification_method"] = "gleif"
        _save_company(company)
    elif not _company_is_verified(company):
        raise fastapi.HTTPException(
            status_code=409, detail="That company is no longer accepting registrations."
        )

    seller_id = str(uuid.uuid4().int)[:8]
    if is_new_company:
        seller_status = "active" if company.get("status") == "verified" else "pending_review"
    else:
        seller_status = str(challenge.get("intended_status") or "pending_review")
    seller = {
        "id": seller_id,
        "company_id": company_id,
        "full_name": str(payload.get("contact_name") or "").strip(),
        "email": email,
        "phone": str(payload.get("phone") or "").strip(),
        "role": "Admin - Parts Specialist" if is_new_company else "Parts Specialist",
        "password_hash": payload.get("password_hash"),
        "status": seller_status,
        "is_admin": is_new_company,
        "email_verified_at": _now_iso(),
        "verification_method": str(challenge.get("verification_path") or "email"),
        "created_at": _now_iso(),
    }
    _save_seller(seller)
    if company is not None and seller_status == "pending_admin_approval":
        _notify_company_admins(company, seller)
    if is_new_company and company is not None and company.get("status") == "pending_review":
        _send_owner_review_email(request, company, seller)
    if company is not None and str(challenge.get("verification_path")) == "invitation":
        company["invitations"] = [
            invite
            for invite in company.get("invitations", [])
            if seller_auth.normalize_email(str(invite.get("email") or "")) != email
        ]
        _save_company(company)

    verification: dict[str, Any] = {
        "path": challenge.get("verification_path"),
        "status": seller_status,
        "company_status": company.get("status") if company else None,
    }
    if is_new_company and company is not None:
        verification.update(
            {
                "company_id": company_id,
                "domain": domain,
                "gleif": gleif_validation,
                "vat": vat_validation,
            }
        )
        if company.get("status") == "verified":
            verification["message"] = (
                "Your email domain is confirmed and the company was found in the "
                "GLEIF registry. You can sign in now."
            )
        else:
            verification["message"] = (
                "Your email is verified, but we could not confirm the company in "
                "the GLEIF registry. Our partner team will review the legal details."
            )
    elif seller_status == "pending_admin_approval":
        verification["message"] = (
            "Your email is verified. An existing administrator of the company "
            "must approve your access before you can sign in."
        )
    elif seller_status == "active":
        verification["message"] = (
            "Your email is verified and your invitation is confirmed. "
            "You can sign in now."
        )
    else:
        verification["message"] = (
            "Your email is verified, but the company needs a manual review "
            "before your account is activated."
        )

    return {
        "success": True,
        "status": seller_status,
        "seller": _seller_public(seller),
        "company": _company_public(company) if company else None,
        "verification": verification,
    }


@sellers_router.post("/register/resend")
async def resend_seller_verification(
    req: SellerResendCodeRequest, request: fastapi.Request
) -> dict[str, Any]:
    """Rotate the OTP of an in-flight registration and email it again."""
    challenge = _get_challenge(req.registration_id)
    if not challenge:
        raise fastapi.HTTPException(
            status_code=404, detail="Registration challenge not found or already used."
        )
    if float(challenge.get("expires_at", 0)) < time.time():
        _delete_challenge(req.registration_id)
        raise fastapi.HTTPException(
            status_code=410, detail="The verification code expired. Please start again."
        )

    email = str(challenge.get("email") or "")
    client_ip = request.client.host if request.client else "unknown"
    _rate_limit_registration(client_ip, email)

    code = seller_auth.generate_otp()
    challenge["code_hash"] = seller_auth.hash_otp(req.registration_id, code)
    challenge["expires_at"] = time.time() + _REGISTRATION_CHALLENGE_TTL_SECONDS
    challenge["attempts"] = 0
    challenge["resent_at"] = time.time()
    _save_challenge(req.registration_id, challenge)

    payload = challenge.get("payload") or {}
    sent = seller_auth.send_verification_email(
        email, code, str(payload.get("company_name") or "")
    )
    response: dict[str, Any] = {
        "success": True,
        "registration_id": req.registration_id,
        "email": email,
        "email_sent": sent,
        "email_configured": seller_auth.email_delivery_configured(),
        "message": "A new verification code was sent to your work email.",
    }
    if not sent and seller_auth.is_development_environment():
        response["dev_code"] = code
        response["message"] = (
            "Email delivery is not configured; use the development code shown below."
        )
    return response


@sellers_router.post("/register/resume")
async def resume_seller_registration(
    req: SellerResumeRequest, request: fastapi.Request
) -> dict[str, Any]:
    """Return the pending verification state for a seller who lost the page.

    The password proves ownership of the pending account.
    """
    email = seller_auth.normalize_email(req.email)
    seller = _find_seller_by_email(email)
    stored = (seller.get("password_hash") or seller.get("password")) if seller else None
    if not seller or not seller_auth.verify_password(req.password, stored):
        raise fastapi.HTTPException(
            status_code=401, detail="Invalid business email or password."
        )

    status = str(seller.get("status") or "active")
    company = _get_company(str(seller.get("company_id") or ""))
    review_email_sent: bool | None = None
    if (
        company is not None
        and (
            str(company.get("status") or "") in {"pending_review", "pending_domain"}
            or status in {"pending_review", "pending_domain"}
        )
        and (req.resend_review or not company.get("review_email_sent_at"))
    ):
        review_email_sent = _send_owner_review_email(request, company, seller)
    verification: dict[str, Any] = {
        "status": status,
        "company_status": company.get("status") if company else None,
        "review_email_sent": review_email_sent,
    }
    if status == "pending_admin_approval":
        verification["message"] = (
            "Your email is verified. An existing administrator of the company "
            "must approve your access before you can sign in."
        )
    elif status in {"pending_review", "pending_domain"}:
        verification["message"] = (
            "Your email is verified, but the company needs a manual review "
            "before your account is activated."
        )
    else:
        verification["message"] = "This seller account is not active."

    return {
        "success": True,
        "status": status,
        "seller": _seller_public(seller),
        "company": _company_public(company) if company else None,
        "verification": verification,
    }


@sellers_router.get("/companies/pending-review")
async def list_companies_pending_review(request: fastapi.Request) -> dict[str, Any]:
    """List companies awaiting platform review (platform administrators only)."""
    _require_platform_admin(request)
    companies = [
        company
        for company in _all_companies()
        if str(company.get("status") or "") in {"pending_review", "pending_domain"}
    ]
    payload = []
    for company in sorted(companies, key=lambda item: str(item.get("created_at") or "")):
        item = _company_review_public(company)
        item["contacts"] = [
            {
                "full_name": seller.get("full_name"),
                "email": seller.get("email"),
                "role": seller.get("role"),
                "status": seller.get("status"),
            }
            for seller in _all_sellers()
            if str(seller.get("company_id")) == str(company.get("id"))
        ]
        payload.append(item)
    return {"companies": payload, "count": len(payload)}


def _backend_public_url(request: fastapi.Request) -> str:
    configured = os.getenv("HODOWO_BACKEND_PUBLIC_URL", "").strip().rstrip("/")
    if configured:
        return configured
    return str(request.base_url).rstrip("/")


def _seller_portal_url() -> str:
    configured = os.getenv("HODOWO_WEB_URL", "").strip().rstrip("/")
    if configured:
        return f"{configured}/seller"
    base = (
        "http://localhost:3000"
        if seller_auth.is_development_environment()
        else "https://app.hodowo.com"
    )
    return f"{base}/seller"


def _send_owner_review_email(
    request: fastapi.Request, company: dict[str, Any], seller: dict[str, Any]
) -> bool:
    owner_email = seller_auth.owner_review_email()
    if not owner_email:
        logger.warning(
            "Manual company review needed for %s (%s), but no owner/SMTP email is configured.",
            company.get("legal_name"),
            company.get("id"),
        )
        return False
    company_id = str(company.get("id") or "")
    base_url = _backend_public_url(request)
    approve_token = seller_auth.create_company_review_token(company_id, "approve")
    reject_token = seller_auth.create_company_review_token(company_id, "reject")
    approve_url = f"{base_url}/api/sellers/companies/review/decision?token={quote(approve_token)}"
    reject_url = f"{base_url}/api/sellers/companies/review/decision?token={quote(reject_token)}"
    sent = seller_auth.send_company_review_request_email(
        to_email=owner_email,
        company=company,
        contact_name=str(seller.get("full_name") or ""),
        contact_email=str(seller.get("email") or ""),
        approve_url=approve_url,
        reject_url=reject_url,
    )
    if sent:
        company["review_email_sent_at"] = _now_iso()
        _save_company(company)
        logger.info(
            "Sent manual company review email for %s (%s) to %s",
            company.get("legal_name"),
            company_id,
            owner_email,
        )
    else:
        logger.warning(
            "Failed to send manual company review email for %s (%s) to %s",
            company.get("legal_name"),
            company_id,
            owner_email,
        )
    return sent


def _approve_company_and_notify(
    company: dict[str, Any],
    *,
    reviewed_by: str,
    note: str = "",
    method: str = "manual_review",
) -> list[dict[str, Any]]:
    company_id = str(company.get("id") or "")
    legacy_domains = [
        seller_auth.normalize_domain(str(d))
        for d in company.get("pending_domains", [])
        if str(d).strip()
    ]
    if legacy_domains:
        domains = {
            seller_auth.normalize_domain(str(d))
            for d in company.get("domains", [])
            if str(d).strip()
        }
        domains.update(legacy_domains)
        company["domains"] = sorted(domains)
        company["pending_domains"] = []

    review = dict(company.get("review") or {})
    review.update(
        {
            "status": "approved",
            "note": note,
            "reviewed_at": _now_iso(),
            "reviewed_by": reviewed_by,
        }
    )
    company["review"] = review
    company["status"] = "verified"
    company["verified"] = True
    company["verified_at"] = _now_iso()
    company["verification_method"] = method
    _save_company(company)

    activated = _activate_sellers_for_company(
        company_id, {"pending_domain", "pending_review", "pending_admin_approval"}
    )
    company_name = str(company.get("legal_name") or company_id)
    login_url = _seller_portal_url()
    for seller_info in activated:
        email = str(seller_info.get("email") or "")
        if email:
            seller_auth.send_company_approved_email(email, company_name, login_url)
    return activated


def _reject_company_and_notify(
    company: dict[str, Any],
    *,
    reviewed_by: str,
    note: str = "",
) -> list[dict[str, Any]]:
    company_id = str(company.get("id") or "")
    review = dict(company.get("review") or {})
    review.update(
        {
            "status": "rejected",
            "note": note,
            "reviewed_at": _now_iso(),
            "reviewed_by": reviewed_by,
        }
    )
    company["review"] = review
    company["status"] = "rejected"
    company["verified"] = False
    _save_company(company)

    rejected: list[dict[str, Any]] = []
    company_name = str(company.get("legal_name") or company_id)
    for seller in _all_sellers():
        if str(seller.get("company_id")) != company_id:
            continue
        if str(seller.get("status") or "") == "active":
            continue
        seller["status"] = "rejected"
        seller["rejected_at"] = _now_iso()
        _save_seller(seller)
        rejected.append(_seller_public(seller))
        email = str(seller.get("email") or "")
        if email:
            seller_auth.send_company_rejected_email(email, company_name, note)
    return rejected


def _review_decision_html(title: str, heading: str, body: str, ok: bool = True) -> HTMLResponse:
    accent = "#16a34a" if ok else "#dc2626"
    page = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{html.escape(title)}</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; background: #f8fafc; color: #0f172a; margin: 0; padding: 40px 16px; }}
    .card {{ max-width: 520px; margin: 0 auto; background: #fff; border: 1px solid #e2e8f0; border-radius: 16px; padding: 32px; box-shadow: 0 4px 24px rgba(15,23,42,.06); }}
    .badge {{ display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 700; color: #fff; background: {accent}; margin-bottom: 12px; }}
    h1 {{ font-size: 22px; margin: 0 0 12px; }}
    p {{ color: #475569; line-height: 1.5; margin: 0; }}
  </style>
</head>
<body>
  <div class="card">
    <span class="badge">Howdowo Seller Review</span>
    <h1>{html.escape(heading)}</h1>
    <p>{html.escape(body)}</p>
  </div>
</body>
</html>"""
    return HTMLResponse(content=page)


@sellers_router.get("/companies/review/decision", response_class=HTMLResponse)
async def decide_company_review_by_link(token: str) -> HTMLResponse:
    """One-click approve/reject endpoint linked from the app owner's review email."""
    claims = seller_auth.decode_company_review_token(token)
    company_id = str(claims.get("sub") or "")
    action = str(claims.get("action") or "")
    company = _get_company(company_id)
    if not company:
        raise fastapi.HTTPException(status_code=404, detail="Company not found.")

    company_name = str(company.get("legal_name") or company_id)
    owner_email = seller_auth.owner_review_email() or "owner-email-link"
    current_status = str(company.get("status") or "")

    if action == "approve":
        if current_status == "verified":
            return _review_decision_html(
                "Company Already Approved",
                f"{company_name} is already approved",
                "This company was already verified and its seller account is active.",
                ok=True,
            )
        if current_status not in {"pending_review", "pending_domain"}:
            raise fastapi.HTTPException(
                status_code=409, detail="This company is not waiting for review."
            )
        activated = _approve_company_and_notify(
            company,
            reviewed_by=owner_email,
            note="Approved via owner email link",
            method="owner_email_link",
        )
        emails = ", ".join(str(s.get("email") or "") for s in activated if s.get("email"))
        return _review_decision_html(
            "Company Approved",
            f"Approved: {company_name}",
            f"The company is now verified and an acceptance email has been sent to {emails or 'the applicant'}.",
            ok=True,
        )

    if current_status == "rejected":
        return _review_decision_html(
            "Company Already Rejected",
            f"{company_name} was already rejected",
            "This company registration has already been declined.",
            ok=False,
        )
    if current_status == "verified":
        raise fastapi.HTTPException(
            status_code=409, detail="This company has already been verified."
        )
    _reject_company_and_notify(
        company,
        reviewed_by=owner_email,
        note="Rejected via owner email link",
    )
    return _review_decision_html(
        "Company Rejected",
        f"Rejected: {company_name}",
        "The company registration has been declined and the applicant has been notified.",
        ok=False,
    )


@sellers_router.post("/companies/{company_id}/review/approve")
async def approve_company_review(
    company_id: str,
    request: fastapi.Request,
    req: CompanyReviewDecisionRequest | None = None,
) -> dict[str, Any]:
    """Manually verify a company and activate its pending sellers."""
    admin = _require_platform_admin(request)
    company = _get_company(company_id)
    if not company:
        raise fastapi.HTTPException(status_code=404, detail="Company not found.")
    if str(company.get("status") or "") not in {
        "pending_review",
        "pending_domain",
        "verified",
    }:
        raise fastapi.HTTPException(
            status_code=409,
            detail="This company is not waiting for review.",
        )

    note = (req.note if req else "").strip()
    activated = _approve_company_and_notify(
        company,
        reviewed_by=str(admin.get("email") or ""),
        note=note,
        method="manual_review",
    )
    return {
        "success": True,
        "company": _company_review_public(company),
        "activated_sellers": activated,
    }


@sellers_router.post("/companies/{company_id}/review/reject")
async def reject_company_review(
    company_id: str,
    request: fastapi.Request,
    req: CompanyReviewDecisionRequest | None = None,
) -> dict[str, Any]:
    """Reject a company registration after manual review."""
    admin = _require_platform_admin(request)
    company = _get_company(company_id)
    if not company:
        raise fastapi.HTTPException(status_code=404, detail="Company not found.")
    if str(company.get("status") or "") == "rejected":
        raise fastapi.HTTPException(status_code=409, detail="Company is already rejected.")

    note = (req.note if req else "").strip()
    rejected = _reject_company_and_notify(
        company,
        reviewed_by=str(admin.get("email") or ""),
        note=note,
    )
    return {
        "success": True,
        "company": _company_review_public(company),
        "rejected_sellers": rejected,
    }


@sellers_router.post("/companies/{company_id}/vat/validate")
async def validate_company_vat(
    company_id: str, req: VatValidationRequest
) -> dict[str, Any]:
    """Re-run VIES and GLEIF checks for a company that is still pending."""
    company = _get_company(company_id)
    if not company:
        raise fastapi.HTTPException(status_code=404, detail="Company not found.")
    if str(company.get("status") or "") not in {"pending_review", "pending_domain"}:
        raise fastapi.HTTPException(
            status_code=409, detail="This company is not waiting for verification."
        )

    result = await seller_auth.validate_vat(req.vat_id)
    gleif = await seller_auth.lookup_gleif_entity(
        str(company.get("legal_name") or ""),
        country=seller_auth.vat_country(req.vat_id),
        lei=str((company.get("gleif_verification") or {}).get("lei_query") or ""),
    )
    company["vat_id"] = req.vat_id.strip()
    company["vat_validation"] = result
    company["gleif_verification"] = gleif
    can_verify = (
        str((company.get("review") or {}).get("status") or "") != "rejected"
        and result.get("valid") is not False
        and gleif.get("found") is True
    )
    if can_verify:
        company["status"] = "verified"
        company["verified"] = True
        company["verified_at"] = _now_iso()
        company["verification_method"] = "gleif"
    else:
        company["status"] = "pending_review"
        company["verified"] = False
    _save_company(company)

    activated = (
        _activate_sellers_for_company(company_id, {"pending_domain", "pending_review"})
        if company.get("status") == "verified"
        else []
    )
    return {
        "success": True,
        "vat": result,
        "gleif": gleif,
        "company": _company_public(company),
        "activated_sellers": activated,
        "requires_login": bool(activated),
    }


@sellers_router.get("/invitations")
async def list_seller_invitations(request: fastapi.Request) -> dict[str, Any]:
    """List colleagues an administrator has pre-approved to register."""
    admin = _require_admin(request)
    company = _get_company(str(admin.get("company_id") or ""))
    invitations = company.get("invitations", []) if company else []
    return {"invitations": invitations}


@sellers_router.post("/invitations", status_code=201)
async def invite_seller(
    req: SellerInviteRequest, request: fastapi.Request
) -> dict[str, Any]:
    """Pre-approve a colleague so their verified email activates immediately."""
    admin = _require_admin(request)
    company = _get_company(str(admin.get("company_id") or ""))
    if not company:
        raise fastapi.HTTPException(status_code=404, detail="Company not found.")

    email = seller_auth.normalize_email(req.email)
    if not seller_auth.is_corporate_email(email):
        raise fastapi.HTTPException(
            status_code=422,
            detail="Invite a valid corporate work email, not a consumer mailbox.",
        )
    if _find_seller_by_email(email):
        raise fastapi.HTTPException(
            status_code=409, detail="That seller is already registered."
        )

    invitations = [
        invite
        for invite in company.get("invitations", [])
        if seller_auth.normalize_email(str(invite.get("email") or "")) != email
    ]
    invitation = {
        "email": email,
        "full_name": req.full_name.strip(),
        "role": req.role.strip() or "Parts Specialist",
        "invited_by": admin.get("email"),
        "invited_at": _now_iso(),
    }
    invitations.append(invitation)
    company["invitations"] = invitations
    _save_company(company)

    sent = seller_auth.send_invitation_email(
        email, str(company.get("legal_name") or company.get("id")), str(admin.get("full_name") or "")
    )
    response: dict[str, Any] = {
        "success": True,
        "invitation": invitation,
        "email_sent": sent,
        "email_configured": seller_auth.email_delivery_configured(),
    }
    if not sent and seller_auth.is_development_environment():
        response["message"] = (
            "Email delivery is not configured; the invitation is recorded and "
            "the colleague can register with this email."
        )
    return response


@sellers_router.get("/approvals")
async def list_pending_approvals(request: fastapi.Request) -> dict[str, Any]:
    """List colleagues waiting for an administrator of the same company."""
    admin = _require_admin(request)
    company_id = str(admin.get("company_id") or "")
    pending = [
        seller
        for seller in _all_sellers()
        if str(seller.get("company_id")) == company_id
        and str(seller.get("status") or "")
        in {"pending_admin_approval", "pending_review"}
    ]
    return {"approvals": [_seller_public(seller) for seller in pending]}


@sellers_router.post("/approvals/{seller_id}/approve")
async def approve_pending_seller(
    seller_id: str, request: fastapi.Request
) -> dict[str, Any]:
    admin = _require_admin(request)
    target = _find_seller_by_id(seller_id)
    if not target or str(target.get("company_id")) != str(admin.get("company_id")):
        raise fastapi.HTTPException(status_code=404, detail="Pending seller not found.")
    if str(target.get("status") or "") not in {
        "pending_admin_approval",
        "pending_review",
    }:
        raise fastapi.HTTPException(
            status_code=409, detail="This seller is not waiting for approval."
        )
    target["status"] = "active"
    target["approved_by"] = admin.get("id")
    target["approved_at"] = _now_iso()
    _save_seller(target)
    return {"success": True, "seller": _seller_public(target)}


@sellers_router.post("/approvals/{seller_id}/reject")
async def reject_pending_seller(
    seller_id: str, request: fastapi.Request
) -> dict[str, Any]:
    admin = _require_admin(request)
    target = _find_seller_by_id(seller_id)
    if not target or str(target.get("company_id")) != str(admin.get("company_id")):
        raise fastapi.HTTPException(status_code=404, detail="Pending seller not found.")
    if str(target.get("status") or "") not in {
        "pending_admin_approval",
        "pending_review",
    }:
        raise fastapi.HTTPException(
            status_code=409, detail="This seller is not waiting for approval."
        )
    target["status"] = "rejected"
    target["rejected_by"] = admin.get("id")
    target["rejected_at"] = _now_iso()
    _save_seller(target)
    return {"success": True, "seller": _seller_public(target)}


@sellers_router.get("/team")
async def list_company_team(request: fastapi.Request) -> dict[str, Any]:
    """List all active team members and pending access requests for the seller's company."""
    admin = _require_admin(request)
    company_id = str(admin.get("company_id") or "")
    sellers = [s for s in _all_sellers() if str(s.get("company_id")) == company_id]
    active = [_seller_public(s) for s in sellers if str(s.get("status") or "active") == "active"]
    pending = [_seller_public(s) for s in sellers if str(s.get("status") or "") in {"pending_admin_approval", "pending_review"}]
    return {"team": active, "pending": pending, "company_id": company_id}


@sellers_router.patch("/team/{seller_id}")
async def update_company_team_member(
    seller_id: str,
    req: TeamMemberUpdateRequest,
    request: fastapi.Request,
) -> dict[str, Any]:
    """Update a team member's role, admin access, or permissions scope."""
    admin = _require_admin(request)
    target = _find_seller_by_id(seller_id)
    if not target or str(target.get("company_id")) != str(admin.get("company_id")):
        raise fastapi.HTTPException(status_code=404, detail="Team member not found.")

    if req.role is not None and req.role.strip():
        target["role"] = req.role.strip()
    if req.is_admin is not None:
        target["is_admin"] = req.is_admin
    if req.permissions is not None:
        target["permissions"] = req.permissions
    if req.permission_group is not None and req.permission_group.strip():
        target["permission_group"] = req.permission_group.strip()

    _save_seller(target)
    return {"success": True, "member": _seller_public(target)}


@sellers_router.post("/login")
async def login_seller(req: SellerLoginRequest) -> dict[str, Any]:
    """Authenticate an active seller and return a signed session token."""
    email_clean = seller_auth.normalize_email(req.email)
    _check_login_allowed(email_clean)
    seller = _find_seller_by_email(email_clean)
    stored = None
    if seller:
        stored = seller.get("password_hash") or seller.get("password")
    if not seller or not seller_auth.verify_password(req.password, stored):
        _record_login_failure(email_clean)
        raise fastapi.HTTPException(
            status_code=401, detail="Invalid business email or password."
        )

    if seller_auth.password_needs_rehash(stored):
        seller["password_hash"] = seller_auth.hash_password(req.password)
        seller.pop("password", None)
        _save_seller(seller)

    company = _get_company(str(seller.get("company_id") or ""))
    status = str(seller.get("status") or "active")
    if status != "active":
        raise fastapi.HTTPException(
            status_code=403,
            detail={
                "message": (
                    "Your seller account is not active yet. Complete the "
                    "verification steps or wait for an administrator to approve you."
                ),
                "status": status,
                "company_status": company.get("status") if company else None,
            },
        )
    if not company:
        raise fastapi.HTTPException(status_code=403, detail="Seller company not found.")
    if not _company_is_verified(company):
        raise fastapi.HTTPException(
            status_code=403,
            detail={
                "message": "Your company is still pending verification.",
                "status": status,
                "company_status": company.get("status"),
            },
        )

    return {
        "success": True,
        "seller": _seller_public(seller),
        "company": _company_public(company),
        "token": seller_auth.create_seller_token(seller),
        "status": status,
        "verification": {
            "company_status": company.get("status"),
            "email_verified_at": seller.get("email_verified_at"),
        },
    }



@sellers_router.get("/products")
async def list_seller_products(
    request: fastapi.Request,
    company_id: Optional[str] = None,
    q: Optional[str] = None,
    category: Optional[str] = None,
    status: Optional[str] = None,
) -> dict[str, Any]:
    """Return products belonging to the seller's company with live KPIs."""
    company_id = _require_company(request, company_id)
    products = _load_company_products(company_id)
    orders = _load_company_orders(company_id)

    # Compute real per-SKU sales counts from actual orders
    sku_sales_counts: dict[str, int] = {}
    for ord_item in orders:
        sku = ord_item.get("sku")
        if sku:
            sku_sales_counts[sku] = sku_sales_counts.get(sku, 0) + 1
    for p in products:
        p["sales"] = sku_sales_counts.get(p.get("sku", ""), 0)

    total_count = len(products)
    active_count = sum(1 for p in products if p["status"] == "Active")
    draft_count = sum(1 for p in products if p["status"] == "Draft")
    low_stock_count = sum(
        1 for p in products if p["status"] != "Draft" and (p["status"] == "Low Stock" or (0 < p["stock"] <= 10))
    )
    out_of_stock_count = sum(
        1 for p in products if p["status"] != "Draft" and (p["stock"] <= 0 or p["status"] == "Out of Stock")
    )
    total_stock_units = sum(p["stock"] for p in products if p["status"] != "Draft")
    total_units_sold = len(orders)
    monthly_sales = sum(float(o.get("total", 0)) for o in orders)
    pending_orders_count = sum(1 for o in orders if o.get("status") != "Dispatched")
    store_rating, review_count = _compute_company_rating(company_id, products)

    filtered = products
    if q and q.strip():
        needle = q.strip().lower()
        filtered = [
            p
            for p in filtered
            if needle in p["title"].lower()
            or needle in p["sku"].lower()
            or needle in p["compatibility"].lower()
            or needle in p["category"].lower()
        ]
    if category and category != "All Categories":
        filtered = [p for p in filtered if p["category"] == category]
    if status and status != "All Items":
        if status == "Low Stock":
            filtered = [p for p in filtered if p["status"] == "Low Stock" or (0 < p["stock"] <= 10)]
        elif status == "Out of Stock":
            filtered = [p for p in filtered if p["stock"] <= 0 or p["status"] == "Out of Stock"]
        else:
            filtered = [p for p in filtered if p["status"] == status]

    return {
        "products": filtered,
        "kpis": {
            "total_listings": total_count,
            "active_count": active_count,
            "draft_count": draft_count,
            "low_stock_count": low_stock_count,
            "out_of_stock_count": out_of_stock_count,
            "total_stock_units": total_stock_units,
            "total_units_sold": total_units_sold,
            "monthly_sales": round(monthly_sales, 2),
            "pending_orders_count": pending_orders_count,
            "order_count": len(orders),
            "store_rating": store_rating,
            "review_count": review_count,
        },
        "categories": sorted(list({p["category"] for p in products if p.get("category")})),
        "conditions": sorted(list({p["condition"] for p in products if p.get("condition")})),
    }


@sellers_router.get("/brands")
async def list_compatibility_brands(
    request: fastapi.Request, company_id: Optional[str] = None
) -> dict[str, Any]:
    """Return user-created compatibility brands for this company."""
    company_id = _require_company(request, company_id)
    return {"brands": _load_company_brands(company_id)}


@sellers_router.post("/brands", status_code=201)
async def create_compatibility_brand(
    req: BrandCreateRequest, request: fastapi.Request
) -> dict[str, Any]:
    """Save a new compatibility brand for this company so it is selectable next time."""
    company_id = _require_company(request, req.company_id)
    brands = _load_company_brands(company_id)
    clean_name = req.name.strip()
    if not clean_name:
        raise fastapi.HTTPException(status_code=422, detail="Brand name cannot be empty.")
    existing = next((b for b in brands if b.lower() == clean_name.lower()), None)
    if existing:
        return {"success": True, "brand": existing, "brands": list(brands)}
    brands.append(clean_name)
    _company_brands[company_id] = brands
    _save_company_brands(company_id, brands)
    return {"success": True, "brand": clean_name, "brands": list(brands)}


@sellers_router.post("/products/draft", status_code=201)
async def save_product_draft_step1(
    req: ProductDraftStep1Request, request: fastapi.Request
) -> dict[str, Any]:
    """Create or update a Step 1 & Step 2 product draft."""
    company_id = _require_company(request, req.company_id)
    products = _ensure_company_seed(company_id)
    defaults = _CLASSIFICATION_DEFAULTS[req.listing_kind]
    media_dicts = [m.model_dump() for m in req.media]
    primary = next((m for m in media_dicts if m.get("is_primary")), media_dicts[0] if media_dicts else None)
    primary_url = (
        primary["url"]
        if primary
        else "https://lh3.googleusercontent.com/aida-public/AB6AXuDJh2FiaIySl-p3lQNmUTp82QGJAjIDDPKbBflQJNnwtLWPZSoMI8hRt3bosky4vY39ptf8YfmJj0IqdfQCrg0-IzCqoYy2sovD44loisWU4MnqwJluhaFe-WKRzKLtL6A_ObqPhVMynn8pxlzEfAAyXB309hnkEPABWzdnkWdITyXS4rW9cLEEbLL3lzrxWpovDgR8_HYB6RKmGCH2oReRYUqGrtQt5Mi-2-ottLE"
    )

    def _apply_step2_fields(target: dict[str, Any]) -> None:
        if req.selected_brands is not None:
            target["selected_brands"] = req.selected_brands
            for b in req.selected_brands:
                b_clean = b.strip()
                if b_clean and not any(x.lower() == b_clean.lower() for x in _company_brands[company_id]):
                    _company_brands[company_id].append(b_clean)
        if req.device_category is not None:
            target["device_category"] = req.device_category
        if req.model_series is not None:
            target["model_series"] = req.model_series
        if req.compatible_models is not None:
            target["compatible_models"] = req.compatible_models
        if req.error_codes is not None:
            target["error_codes"] = [e.model_dump() for e in req.error_codes]
        if req.clear_manual_pdf:
            target["manual_pdf"] = None
        elif req.manual_pdf is not None:
            target["manual_pdf"] = req.manual_pdf.model_dump()

        # Update human-readable summary fields for inventory table
        if req.listing_kind == "replacement":
            brands_str = ", ".join(target.get("selected_brands") or []) or "Pending Brand"
            cat_str = target.get("device_category") or ""
            target["compatibility"] = f"{brands_str}{f' • {cat_str}' if cat_str else ''}"
            models_cnt = len(target.get("compatible_models") or [])
            codes_cnt = len(target.get("error_codes") or [])
            target["compatibility_note"] = f"{models_cnt} model(s) • {codes_cnt} error code(s)"
        elif req.listing_kind == "appliance":
            codes_cnt = len(target.get("error_codes") or [])
            target["compatibility"] = "Standalone Appliance"
            target["compatibility_note"] = f"{codes_cnt} diagnostic code(s) linked"
        else:
            target["compatibility"] = "Universal Accessory / Tool"
            target["compatibility_note"] = "Step 2 manual attached" if target.get("manual_pdf") else "Accessory"

        step_done = max(target.get("step_completed", 1), req.step_completed)
        target["step_completed"] = step_done

        # Step 3 fields
        if req.price is not None:
            target["price"] = round(float(req.price), 2)
        target["currency"] = req.currency
        if req.sku is not None and req.sku.strip():
            target["sku"] = req.sku.strip().upper()
        if req.gtin is not None:
            target["gtin"] = req.gtin.strip()
        if req.stock is not None:
            target["stock"] = int(req.stock)
        target["low_stock_threshold"] = int(req.low_stock_threshold)
        if req.warehouse_bin is not None:
            target["warehouse_bin"] = req.warehouse_bin.strip()
        target["fulfillment_channel"] = req.fulfillment_channel
        if req.weight_kg is not None:
            target["weight_kg"] = round(float(req.weight_kg), 2)
        if req.dimensions_cm is not None:
            target["dimensions_cm"] = req.dimensions_cm.strip()

        if req.publish:
            sku_val = (target.get("sku") or "").strip()
            price_val = float(target.get("price") or 0)
            stock_val = int(target.get("stock") or 0)
            if not sku_val or sku_val.startswith("DRAFT-") or len(sku_val) < 2:
                raise fastapi.HTTPException(status_code=422, detail="Please provide a valid Merchant SKU before publishing.")
            if price_val <= 0:
                raise fastapi.HTTPException(status_code=422, detail="List Price / MSRP must be greater than 0.")
            threshold = int(target.get("low_stock_threshold") or 10)
            if stock_val <= 0:
                target["status"] = "Out of Stock"
                target["warehouse_note"] = "Out of stock"
            elif stock_val <= threshold:
                target["status"] = "Low Stock"
                target["warehouse_note"] = "Reorder suggested"
            else:
                target["status"] = "Active"
                target["warehouse_note"] = target.get("warehouse_bin") or "Warehouse Central"
            target["price_note"] = (
                "Howdowo Direct 24h" if req.fulfillment_channel == "hodowo_direct" else "Self-Ship 48-72h"
            )
            target["step_completed"] = 3
        else:
            target["warehouse_note"] = f"Draft — Step {step_done} saved"

    if req.draft_id:
        existing = next((p for p in products if p["id"] == req.draft_id), None)
        if existing:
            existing["title"] = req.title.strip()
            existing["listing_kind"] = req.listing_kind
            existing["description"] = req.description.strip()
            existing["media"] = media_dicts
            existing["image_url"] = primary_url
            existing["badge"] = defaults["badge"]
            existing["badge_style"] = defaults["badge_style"]
            existing["condition"] = defaults["condition"]
            existing["category"] = defaults["category"]
            _apply_step2_fields(existing)
            _save_product_doc(existing)
            return {"success": True, "draft": existing}

    draft_id = f"draft-{uuid.uuid4().hex[:6]}"
    draft: dict[str, Any] = {
        "id": draft_id,
        "company_id": company_id,
        "badge": defaults["badge"],
        "badge_style": defaults["badge_style"],
        "sku": f"DRAFT-{draft_id.split('-')[1].upper()}",
        "title": req.title.strip(),
        "category": defaults["category"],
        "listing_kind": req.listing_kind,
        "description": req.description.strip(),
        "compatibility": "Pending Step 2",
        "compatibility_note": "Complete Step 2 to link E-Nr models",
        "condition": defaults["condition"],
        "price": 0.0,
        "price_note": "Pending Step 3",
        "stock": 0,
        "warehouse_note": "Draft — Step 1 saved",
        "sales": 0,
        "status": "Draft",
        "step_completed": 1,
        "image_url": primary_url,
        "media": media_dicts,
        "selected_brands": [],
        "device_category": "Front-Load Washing Machine",
        "model_series": "Serie 4, Serie 6, Maxx, Logixx",
        "compatible_models": [],
        "error_codes": [],
        "manual_pdf": None,
        "currency": req.currency,
        "gtin": "",
        "low_stock_threshold": req.low_stock_threshold,
        "warehouse_bin": "",
        "fulfillment_channel": req.fulfillment_channel,
        "weight_kg": 0.45,
        "dimensions_cm": "18 × 14 × 12 cm",
    }
    _apply_step2_fields(draft)
    products.insert(0, draft)
    _save_product_doc(draft)
    return {"success": True, "draft": draft, "product": draft}


@sellers_router.post("/products/publish", status_code=201)
async def publish_product_from_wizard(
    req: ProductDraftStep1Request, request: fastapi.Request
) -> dict[str, Any]:
    """Validate and publish a product from the 3-step Add Product wizard."""
    req.publish = True
    req.step_completed = 3
    return await save_product_draft_step1(req, request)


@sellers_router.get("/products/{product_id}")
async def get_seller_product(
    product_id: str, request: fastapi.Request, company_id: Optional[str] = None
) -> dict[str, Any]:
    """Fetch a single product or draft by ID."""
    company_id = _require_company(request, company_id)
    products = _load_company_products(company_id)
    target = next((p for p in products if p["id"] == product_id), None)
    if not target:
        raise fastapi.HTTPException(status_code=404, detail="Product not found.")
    return {"product": target}


@sellers_router.post("/products", status_code=201)
async def create_seller_product(
    req: ProductCreateRequest, request: fastapi.Request
) -> dict[str, Any]:
    """Create a new product in the seller company's catalog."""
    company_id = _require_company(request, req.company_id)
    products = _ensure_company_seed(company_id)
    new_id = f"p-{uuid.uuid4().hex[:6]}"
    status = _compute_status(req.stock)
    product = {
        "id": new_id,
        "company_id": company_id,
        "badge": req.badge,
        "badge_style": "primary" if req.badge == "Full Device" else "secondary",
        "sku": req.sku.strip(),
        "title": req.title.strip(),
        "category": req.category.strip(),
        "listing_kind": req.listing_kind,
        "description": req.description.strip(),
        "compatibility": req.compatibility.strip(),
        "compatibility_note": req.compatibility_note.strip(),
        "condition": req.condition.strip(),
        "price": round(req.price, 2),
        "price_note": req.price_note.strip(),
        "stock": req.stock,
        "warehouse_note": "Reorder suggested" if req.stock <= 10 else req.warehouse_note.strip(),
        "sales": 0,
        "status": status,
        "image_url": req.image_url
        or "https://lh3.googleusercontent.com/aida-public/AB6AXuDJh2FiaIySl-p3lQNmUTp82QGJAjIDDPKbBflQJNnwtLWPZSoMI8hRt3bosky4vY39ptf8YfmJj0IqdfQCrg0-IzCqoYy2sovD44loisWU4MnqwJluhaFe-WKRzKLtL6A_ObqPhVMynn8pxlzEfAAyXB309hnkEPABWzdnkWdITyXS4rW9cLEEbLL3lzrxWpovDgR8_HYB6RKmGCH2oReRYUqGrtQt5Mi-2-ottLE",
        "media": [m.model_dump() for m in req.media],
    }
    products.insert(0, product)
    _save_product_doc(product)
    return {"success": True, "product": product}


@sellers_router.patch("/products/{product_id}")
async def update_seller_product(
    product_id: str, req: ProductUpdateRequest, request: fastapi.Request
) -> dict[str, Any]:
    """Update a product's details, stock, price, or active/paused status."""
    company_id = _require_company(request, req.company_id)
    products = _load_company_products(company_id)
    target = next((p for p in products if p["id"] == product_id), None)
    if not target:
        raise fastapi.HTTPException(status_code=404, detail="Product not found.")

    updates = req.model_dump(exclude_unset=True, exclude={"company_id"})
    for key, val in updates.items():
        if val is not None:
            target[key] = val

    if "stock" in updates or "status" not in updates:
        target["status"] = _compute_status(target["stock"], updates.get("status") or target.get("status"))
        if target["stock"] <= 10 and target["stock"] > 0:
            target["warehouse_note"] = "Reorder suggested"
        elif target["stock"] == 0:
            target["warehouse_note"] = "Out of stock"
        elif target["warehouse_note"] in ("Reorder suggested", "Out of stock"):
            target["warehouse_note"] = "Warehouse Central"

    _save_product_doc(target)
    return {"success": True, "product": target}


@sellers_router.delete("/products/{product_id}")
async def delete_seller_product(
    product_id: str, request: fastapi.Request, company_id: Optional[str] = None
) -> dict[str, Any]:
    """Remove a product from the company's catalog."""
    company_id = _require_company(request, company_id)
    products = _ensure_company_seed(company_id)
    idx = next((i for i, p in enumerate(products) if p["id"] == product_id), None)
    if idx is None:
        raise fastapi.HTTPException(status_code=404, detail="Product not found.")
    removed = products.pop(idx)
    _delete_product_doc(removed["id"])
    return {"success": True, "deleted_id": removed["id"]}


@sellers_router.post("/products/batch-delete")
async def batch_delete_products(
    req: BatchProductIdsRequest, request: fastapi.Request
) -> dict[str, Any]:
    """Delete multiple selected products."""
    company_id = _require_company(request, req.company_id)
    products = _ensure_company_seed(company_id)
    ids_set = set(req.product_ids)
    before = len(products)
    _company_products[company_id] = [p for p in products if p["id"] not in ids_set]
    for pid in ids_set:
        _delete_product_doc(pid)
    return {"success": True, "deleted_count": before - len(_company_products[company_id])}


@sellers_router.post("/products/batch-status")
async def batch_update_status(
    req: BatchProductIdsRequest, request: fastapi.Request
) -> dict[str, Any]:
    """Update status (e.g. Pause All / Activate All) for selected products."""
    company_id = _require_company(request, req.company_id)
    products = _load_company_products(company_id)
    ids_set = set(req.product_ids)
    new_status = req.status or "Paused"
    updated = 0
    for p in products:
        if p["id"] in ids_set:
            p["status"] = new_status if new_status == "Paused" else _compute_status(p["stock"], "Active")
            _save_product_doc(p)
            updated += 1
    return {"success": True, "updated_count": updated}


@sellers_router.get("/carriers")
async def list_seller_carriers(
    request: fastapi.Request, company_id: Optional[str] = None
) -> dict[str, Any]:
    """Return supported delivery companies, active mode, and ShipStation status."""
    _require_company(request, company_id)
    settings = carrier_gateway.config.get_carrier_settings()
    ss_provider = carrier_gateway.provider_for("shipstation", settings)
    shipstation_configured = bool(ss_provider and ss_provider.configured)
    configured_by_family: dict[str, bool] = {}
    for family in ("gls", "seur", "correos", "shipstation"):
        provider = carrier_gateway.provider_for(family, settings)
        configured_by_family[family] = bool(provider and provider.configured)

    carriers = [
        {
            "key": key,
            "name": label,
            "tracking_supported": key in _CARRIER_TRACKING_URLS,
            "api_configured": configured_by_family.get(key, False),
            "via_shipstation": key in {"ups", "usps", "fedex", "dhl"},
            "managed": key in {"shipstation", "howdowo_fleet"},
        }
        for key, label in _CARRIER_LABELS.items()
    ]
    return {
        "mode": settings.mode,
        "shipstation_configured": shipstation_configured,
        "carriers": carriers,
    }


@sellers_router.get("/orders")
async def list_seller_orders(
    request: fastapi.Request, company_id: Optional[str] = None
) -> dict[str, Any]:
    """Return repair orders plus fulfilment KPIs computed from real order data."""
    company_id = _require_company(request, company_id)
    now = dt.datetime.now()
    orders = [_normalize_order(order, now) for order in _load_company_orders(company_id)]
    orders.sort(key=lambda order: order.get("created_at_iso") or "", reverse=True)
    return {
        "orders": orders,
        "summary": _orders_summary(orders, now),
        "generated_at": now.isoformat(),
    }


@sellers_router.get("/orders/{order_id}")
async def get_seller_order(
    order_id: str,
    request: fastapi.Request,
    company_id: Optional[str] = None,
) -> dict[str, Any]:
    """Return a single normalized order, refreshing its carrier tracking when possible."""
    company_id = _require_company(request, company_id)
    order = next(
        (item for item in _load_company_orders(company_id) if item.get("id") == order_id),
        None,
    )
    if not order:
        raise fastapi.HTTPException(status_code=404, detail="Order not found.")
    shipment = order.get("shipment")
    if isinstance(shipment, dict) and shipment.get("provider"):
        try:
            if carrier_gateway.refresh_tracking(order):
                _persist_order_shipment(company_id, order)
        except Exception as exc:  # noqa: BLE001 - a carrier outage must not break the detail view
            logger.warning("Could not refresh tracking for order %s: %s", order_id, exc)
    return {"order": _normalize_order(order)}


@sellers_router.get("/orders/{order_id}/label")
async def get_seller_order_label(
    order_id: str,
    request: fastapi.Request,
    company_id: Optional[str] = None,
    file_format: Literal["png", "pdf"] = "pdf",
):
    """The shipping label of a company order (carrier PDF, or the mock test label)."""
    company_id = _require_company(request, company_id)
    order = next(
        (item for item in _load_company_orders(company_id) if item.get("id") == order_id),
        None,
    )
    if not order:
        raise fastapi.HTTPException(status_code=404, detail="Order not found.")
    shipment = order.get("shipment") if isinstance(order.get("shipment"), dict) else None
    if not shipment:
        raise fastapi.HTTPException(status_code=409, detail="This order has no shipping label yet.")
    external = shipment.get("label") if isinstance(shipment.get("label"), dict) else {}
    if external.get("base64"):
        try:
            content = base64.b64decode(external["base64"])
        except (ValueError, TypeError) as exc:
            raise fastapi.HTTPException(status_code=502, detail="The carrier label is unreadable.") from exc
        media_type = str(external.get("content_type") or "application/pdf")
    elif shipment.get("carrier") in shipping.CARRIERS:
        label_order = {
            **order,
            "shipment": shipment,
            "seller_name": order.get("seller_name") or company_id,
        }
        if file_format == "pdf":
            content, media_type = shipping_label.pdf(label_order), "application/pdf"
        else:
            content, media_type = shipping_label.png(label_order), "image/png"
    else:
        raise fastapi.HTTPException(status_code=409, detail="This order has no shipping label yet.")
    extension = "pdf" if media_type == "application/pdf" else "png"
    return responses.Response(
        content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'inline; filename="label-{order_id[:12]}.{extension}"',
            "Cache-Control": "private, no-store",
        },
    )


def _order_recipient_for_booking(order: dict[str, Any]) -> dict[str, Any]:
    """Build a recipient dict for carrier/ShipStation label booking."""
    shipment = order.get("shipment") if isinstance(order.get("shipment"), dict) else {}
    existing = shipment.get("recipient")
    if isinstance(existing, dict) and existing.get("name"):
        return dict(existing)
    destination = _destination_text(order.get("destination") or shipment.get("destination") or "")
    parts = [part.strip() for part in destination.split(",") if part.strip()]
    street = parts[0] if parts else ""
    city = ""
    zip_code = ""
    country = "ES"
    if len(parts) >= 2:
        zip_match = re.search(r"\b([A-Za-z0-9]{4,10})\b", parts[1])
        if zip_match:
            zip_code = zip_match.group(1)
            city = parts[1].replace(zip_code, "").strip(" ,-")
        else:
            city = parts[1]
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-1].isalpha():
        country = parts[-1].upper()
    return {
        "name": str(order.get("customer") or "HoDoWo buyer").strip(),
        "street": street,
        "zip": zip_code,
        "city": city,
        "country": country,
    }


class BookOrderLabelRequest(BaseModel):
    carrier: Optional[str] = Field(default=None, max_length=60)
    service: Optional[Literal["standard", "express"]] = "standard"


@sellers_router.post("/orders/{order_id}/book-label")
async def book_seller_order_label(
    order_id: str,
    request: fastapi.Request,
    company_id: Optional[str] = None,
    req: Optional[BookOrderLabelRequest] = None,
) -> dict[str, Any]:
    """Book (or retry) a shipping label using ShipStation or the chosen carrier."""
    company_id = _require_company(request, company_id)
    orders = _load_company_orders(company_id)
    order = next((o for o in orders if o["id"] == order_id), None)
    if not order:
        raise fastapi.HTTPException(status_code=404, detail="Order not found.")

    requested_carrier = (req.carrier.strip() if req and req.carrier else "")
    service = req.service if req and req.service else "standard"
    recipient = _order_recipient_for_booking(order)

    if requested_carrier and _carrier_key(requested_carrier) not in ("", "shipstation", "howdowo_fleet"):
        carrier_key = _carrier_key(requested_carrier)
        carrier_id = f"{carrier_key}_home" if f"{carrier_key}_home" in shipping.CARRIERS else "shipstation"
        if carrier_id == "shipstation":
            shipment = shipping.new_partner_shipment(order_id, service, recipient)
            shipment["carrier_name"] = _carrier_label(requested_carrier, carrier_key)
        else:
            shipment = shipping.new_shipment(
                order_id,
                f"{shipping.METHOD_PREFIX}{carrier_id}",
                shipping.DEFAULT_SIZE,
                recipient,
                None,
                None,
            )
    else:
        existing_shipment = order.get("shipment") if isinstance(order.get("shipment"), dict) else None
        shipment = (
            dict(existing_shipment)
            if existing_shipment and existing_shipment.get("carrier") == "shipstation"
            else shipping.new_partner_shipment(order_id, service, recipient)
        )

    order["shipment"] = shipment
    booked = carrier_gateway.book_for_order({"order_id": order_id, "shipment": shipment})
    if booked is not None:
        order["shipment"] = booked
        order["carrier"] = booked.get("carrier_name") or _carrier_label(booked.get("carrier"))
        order["tracking_number"] = booked.get("tracking_number") or ""
        if booked.get("label_url"):
            order["label_url"] = booked["label_url"]
        if not order.get("paid_at"):
            order["paid_at"] = int(time.time() * 1000)

    if not requested_carrier or _carrier_key(requested_carrier) in ("", "shipstation", "howdowo_fleet"):
        order["fulfillment_channel"] = "hodowo_direct"
    else:
        order["fulfillment_channel"] = "self_ship"

    _company_orders[company_id] = orders
    _save_order_doc(company_id, order)
    return {"success": True, "order": _normalize_order(order)}


@sellers_router.patch("/orders/{order_id}")
async def update_seller_order(
    order_id: str,
    request: fastapi.Request,
    company_id: Optional[str] = None,
    req: Optional[SellerOrderStatusRequest] = None,
) -> dict[str, Any]:
    """Update an order status, fulfillment channel, carrier and tracking data, and record telemetry."""
    company_id = _require_company(request, company_id)
    orders = _load_company_orders(company_id)
    order = next((o for o in orders if o["id"] == order_id), None)
    if not order:
        raise fastapi.HTTPException(status_code=404, detail="Order not found.")
    previous_status = str(order.get("status") or "")

    if req is None:
        # Backwards-compatible dispatch shortcut used by the first dashboard.
        order["status"] = "Dispatched"
    elif req.status and req.status.strip():
        order["status"] = req.status.strip()

    if req is not None and req.fulfillment_channel:
        order["fulfillment_channel"] = req.fulfillment_channel

    for field in (
        "carrier",
        "tracking_number",
        "label_url",
        "expected_delivery",
        "notes",
    ):
        value = getattr(req, field, None) if req is not None else None
        if value is not None and str(value).strip():
            order[field] = str(value).strip()

    shipment = order.get("shipment")
    if isinstance(shipment, dict) and req is not None and req.carrier and req.carrier.strip():
        # Keep shipment display carrier in sync when seller updates carrier manually,
        # without clobbering a live ShipStation provider binding.
        if shipment.get("mode") != "live":
            carrier_key = _carrier_key(req.carrier)
            shipment["carrier_name"] = _carrier_label(req.carrier, carrier_key)

    status_key = _order_status_key(order.get("status"))
    timestamp = dt.datetime.now().isoformat(timespec="seconds")
    if status_key == "shipped" and not order.get("shipped_at"):
        order["shipped_at"] = timestamp
    if status_key == "delivered" and not order.get("delivered_at"):
        order["delivered_at"] = timestamp
    if status_key == "returned" and not order.get("returned_at"):
        order["returned_at"] = timestamp
    if status_key == "shipped" and isinstance(shipment, dict) and not shipment.get("shipped_at"):
        # Starts the mock tracking timeline of a fallback (non-carrier) shipment.
        shipment["shipped_at"] = int(time.time() * 1000)

    _company_orders[company_id] = orders
    _save_order_doc(company_id, order)
    try:
        seller_telemetry.record_order_status(
            company_id=company_id,
            order_id=order_id,
            status=order["status"],
            previous_status=previous_status,
        )
    except Exception as exc:  # noqa: BLE001 - telemetry must not break the update
        logger.warning("Could not record order telemetry for %s: %s", order_id, exc)
    return {"success": True, "order": _normalize_order(order)}


@sellers_router.get("/analytics")
async def seller_analytics(
    request: fastapi.Request,
    company_id: Optional[str] = None,
    range: str = "30d",
) -> dict[str, Any]:
    """Store analytics computed from the seller's real orders and marketplace telemetry."""
    company_id = _require_company(request, company_id)
    company = _get_company(company_id)
    tier = (company or {}).get("partner_tier")
    if not partner_tiers.has_tier_feature(tier, "analytics"):
        raise fastapi.HTTPException(
            status_code=403,
            detail="Analytics access is restricted for Tier 3 / Standard sellers ($29/mo). Upgrade to Tier 2 ($79/mo) or Tier 1 ($199/mo) to unlock analytics.",
        )
    payload = _analytics_payload(company_id, range)
    ai_demand_allowed = partner_tiers.has_tier_feature(tier, "ai_diagnostic_demand")
    payload["ai_demand_restricted"] = not ai_demand_allowed
    if not ai_demand_allowed:
        # Redact every AI diagnostic demand metric, including per-bucket and
        # per-SKU breakdowns, so lower tiers never receive the raw telemetry.
        payload["total_ai_diagnostics"] = 0
        payload["total_ai_matches"] = 0
        kpis = payload["kpis"]
        kpis["ai_diagnostics"] = 0
        kpis["ai_matches"] = 0
        kpis["ai_matched_orders"] = 0
        kpis["ai_matched_share"] = 0.0
        kpis["ai_matched_delta_pp"] = None
        kpis["ai_matched_sparkline"] = [0.0] * len(payload.get("series", []))
        for point in payload.get("series", []):
            point["ai_matches"] = 0
        for row in payload.get("top_skus", []):
            row["ai_matches"] = 0
    return payload


@sellers_router.get("/entitlements")
async def seller_entitlements(
    request: fastapi.Request,
    company_id: Optional[str] = None,
) -> dict[str, Any]:
    """Return the authenticated company's tier plan and portal benefits."""
    company_id = _require_company(request, company_id)
    company = _get_company(company_id)
    if not company:
        raise fastapi.HTTPException(status_code=404, detail="Company not found.")
    return {
        "success": True,
        "company_id": company_id,
        **partner_tiers.tier_entitlements(company),
    }


@sellers_router.patch("/companies/{company_id}/tier")
async def update_company_tier(
    company_id: str,
    request: fastapi.Request,
    tier: int = fastapi.Query(..., ge=1, le=3),
) -> dict[str, Any]:
    """Update a company's partner tier (1, 2, or 3). Company administrators only (#277)."""
    seller = _require_admin(request)
    session_company = str(seller.get("company_id") or "")
    if company_id.strip() != session_company:
        raise fastapi.HTTPException(status_code=403, detail="You do not have access to that company.")
    company = _get_company(session_company)
    if not company:
        raise fastapi.HTTPException(status_code=404, detail="Company not found.")
    company["partner_tier"] = tier
    _save_company(company)
    return {"success": True, "company": _company_public(company)}


def _telemetry_user_id(request: fastapi.Request, company_id: str) -> str:
    """Who may send a telemetry event (#277): a seller of that company or a signed-in app user.

    The event's user id comes from the token, not from the body, so nobody can
    add events, or revenue, to another company's analytics without signing in.
    """
    try:
        claims = seller_auth.decode_seller_token(request.headers.get("authorization"))
    except fastapi.HTTPException:
        claims = None
    if claims is not None:
        _require_company(request, company_id)
        return f"seller:{claims.get('sub')}"
    try:
        user = auth.authenticate_request(request.headers.get("authorization"))
    except auth.AuthError as exc:
        raise fastapi.HTTPException(status_code=401, detail="sign in to send telemetry") from exc
    return str(user.get("uid") or user.get("sub") or "")


@sellers_router.post("/telemetry", status_code=201)
async def record_seller_telemetry(req: SellerTelemetryEventRequest, request: fastapi.Request) -> dict[str, Any]:
    """Accept an explicit telemetry event from a marketplace client or a storefront."""
    user_id = _telemetry_user_id(request, req.company_id)
    event = seller_telemetry.record_event(
        company_id=req.company_id,
        event_type=req.event_type,
        session_id=req.session_id,
        user_id=user_id,
        product_id=req.product_id or "",
        sku=req.sku or "",
        title=req.title or "",
        category=req.category or "",
        revenue=req.revenue,
        source=req.source or "client",
        occurred_at=_coerce_ms(req.occurred_at),
        metadata=req.metadata,
    )
    if event is None:
        raise fastapi.HTTPException(status_code=422, detail="unknown telemetry event")
    return {"success": True, "event": event}


@sellers_router.get("/reviews")
async def list_seller_reviews(
    request: fastapi.Request, company_id: Optional[str] = None
) -> dict[str, Any]:
    """Return verified buyer reviews and computed store rating for a company."""
    company_id = _require_company(request, company_id)
    products = _load_company_products(company_id)
    reviews = _load_company_reviews(company_id, products)
    avg_rating, count = _compute_company_rating(company_id, products)
    return {"reviews": reviews, "store_rating": avg_rating, "review_count": count}


@sellers_router.post("/reviews", status_code=201)
async def create_seller_review(req: SellerReviewCreateRequest, request: fastapi.Request) -> dict[str, Any]:
    """Record a verified buyer review for a seller product and persist to Firestore.

    Only a signed-in app user who bought the product may write it (#277): before,
    anyone could post reviews without signing in and change a store's rating.
    """
    try:
        user = auth.authenticate_request(request.headers.get("authorization"))
    except auth.AuthError as exc:
        raise fastapi.HTTPException(status_code=401, detail="sign in to review a product") from exc
    uid = str(user.get("uid") or user.get("sub") or "")
    if not reviews_service.bought(uid, req.product_type, req.product_id):
        raise fastapi.HTTPException(status_code=403, detail="only buyers of this product can review it")
    products = _load_company_products(req.company_id)
    review_id = f"rev-{uuid.uuid4().hex[:8]}"
    review = {
        "id": review_id,
        "company_id": req.company_id,
        "product_id": req.product_id,
        "product_type": req.product_type,
        "product_key": f"{req.product_type}__{req.product_id}",
        "author_name": req.author_name.strip(),
        "rating": req.rating,
        "text": req.text.strip(),
    }
    _company_reviews.setdefault(req.company_id, []).insert(0, review)
    _save_review_doc(review)
    avg_rating, count = _compute_company_rating(req.company_id, products)
    return {"success": True, "review": review, "store_rating": avg_rating, "review_count": count}
