"""Seller identity primitives: passwords, sessions, email and company checks.

The seller portal is separate from the buyer identity provider.  This module
keeps the pieces that do not need Firestore in one place so the endpoints can
stay focused on business rules:

* password hashing/verification (PBKDF2-HMAC-SHA256, no extra dependency),
* signed seller session tokens,
* corporate email/domain policy,
* one-time-code email delivery,
* GLEIF legal-entity checks,
* EU VAT validation through VIES.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import os
import re
import secrets
import smtplib
from email.message import EmailMessage
from typing import Any
from urllib.parse import quote

import fastapi
import httpx
import jwt
import logging_config

logger = logging_config.get_logger(__name__)

PBKDF2_ITERATIONS = 260_000
_PBKDF2_SCHEME = "pbkdf2_sha256"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")

# Consumer mailbox providers.  An address at one of these domains cannot prove
# that the person works for the company they are registering.
FREE_EMAIL_DOMAINS = frozenset(
    {
        "aol.com",
        "gmail.com",
        "googlemail.com",
        "gmx.com",
        "gmx.de",
        "hotmail.com",
        "hotmail.de",
        "icloud.com",
        "live.com",
        "mail.com",
        "me.com",
        "msn.com",
        "outlook.com",
        "outlook.de",
        "proton.me",
        "protonmail.com",
        "t-online.de",
        "web.de",
        "yahoo.com",
        "yahoo.co.uk",
        "yandex.com",
        "ymail.com",
    }
)

# A small list of throw-away domains.  The corporate-domain rule already blocks
# most abuse; this catches the obvious disposable inboxes.
DISPOSABLE_EMAIL_DOMAINS = frozenset(
    {
        "10minutemail.com",
        "10minutemail.net",
        "dispostable.com",
        "guerrillamail.com",
        "guerrillamail.net",
        "maildrop.cc",
        "mailinator.com",
        "sharklasers.com",
        "tempmail.com",
        "temp-mail.org",
        "throwawaymail.com",
        "trashmail.com",
        "yopmail.com",
    }
)

EU_VAT_COUNTRIES = frozenset(
    {
        "AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "EL", "ES", "FI",
        "FR", "HR", "HU", "IE", "IT", "LT", "LU", "LV", "MT", "NL", "PL",
        "PT", "RO", "SE", "SI", "SK", "XI",
    }
)


# ---------------------------------------------------------------------------
# Email and company-domain policy
# ---------------------------------------------------------------------------


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def email_domain(email: str) -> str:
    normalized = normalize_email(email)
    if "@" not in normalized:
        return ""
    return normalized.rsplit("@", 1)[1].strip(".")


def normalize_domain(domain: str) -> str:
    value = (domain or "").strip().lower().rstrip(".")
    if value.startswith("www."):
        value = value[4:]
    return value


def is_valid_email(email: str) -> bool:
    return bool(_EMAIL_RE.match(normalize_email(email)))


def is_corporate_email(email: str) -> bool:
    """True when the address is a valid, non-consumer, non-disposable mailbox."""
    normalized = normalize_email(email)
    if not is_valid_email(normalized):
        return False
    domain = email_domain(normalized)
    if domain in FREE_EMAIL_DOMAINS or domain in DISPOSABLE_EMAIL_DOMAINS:
        return False
    return bool(_DOMAIN_RE.match(domain))


def is_valid_domain(domain: str) -> bool:
    return bool(_DOMAIN_RE.match(normalize_domain(domain)))


def domain_matches(email_domain_value: str, allowed_domain: str) -> bool:
    """True for the domain itself and for subdomains of an allowed domain."""
    candidate = normalize_domain(email_domain_value)
    allowed = normalize_domain(allowed_domain)
    if not candidate or not allowed:
        return False
    return candidate == allowed or candidate.endswith(f".{allowed}")


def domain_in_list(email_domain_value: str, allowed_domains: list[str] | set[str]) -> bool:
    return any(domain_matches(email_domain_value, allowed) for allowed in allowed_domains)


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", (password or "").encode("utf-8"), salt, PBKDF2_ITERATIONS
    )
    return f"{_PBKDF2_SCHEME}${PBKDF2_ITERATIONS}${_b64encode(salt)}${_b64encode(digest)}"


def password_needs_rehash(stored: str | None) -> bool:
    if not stored:
        return True
    if not stored.startswith(f"{_PBKDF2_SCHEME}$"):
        return True
    try:
        _, iterations, _, _ = stored.split("$", 3)
        return int(iterations) < PBKDF2_ITERATIONS
    except (TypeError, ValueError):
        return True


def verify_password(password: str, stored: str | None) -> bool:
    """Verify a password, accepting legacy plaintext records for migration."""
    if not stored:
        return False
    if not stored.startswith(f"{_PBKDF2_SCHEME}$"):
        # Old records stored the password as-is.  Compare in constant time and
        # let the caller replace it with a hash after a successful login.
        return hmac.compare_digest((password or "").encode("utf-8"), stored.encode("utf-8"))
    try:
        _, iterations, salt_b64, digest_b64 = stored.split("$", 3)
        salt = _b64decode(salt_b64)
        expected = _b64decode(digest_b64)
        actual = hashlib.pbkdf2_hmac(
            "sha256", (password or "").encode("utf-8"), salt, int(iterations)
        )
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(actual, expected)


# ---------------------------------------------------------------------------
# Seller session tokens
# ---------------------------------------------------------------------------


def _seller_secret() -> str:
    secret = os.getenv("SELLER_JWT_SECRET", "").strip() or os.getenv("JWT_SECRET", "").strip()
    if not secret:
        raise fastapi.HTTPException(
            status_code=500,
            detail="Seller authentication is not configured (SELLER_JWT_SECRET or JWT_SECRET).",
        )
    return secret


def _token_ttl_seconds() -> int:
    try:
        hours = int(os.getenv("SELLER_TOKEN_TTL_HOURS", "24"))
    except ValueError:
        hours = 24
    return max(1, hours) * 3600


def create_seller_token(seller: dict[str, Any]) -> str:
    now = dt.datetime.now(dt.timezone.utc)
    payload = {
        "sub": str(seller.get("id") or ""),
        "email": normalize_email(str(seller.get("email") or "")),
        "company_id": str(seller.get("company_id") or ""),
        "role": str(seller.get("role") or ""),
        "is_admin": bool(seller.get("is_admin")),
        "type": "seller",
        "iat": int(now.timestamp()),
        "exp": int((now + dt.timedelta(seconds=_token_ttl_seconds())).timestamp()),
    }
    return jwt.encode(payload, _seller_secret(), algorithm="HS256")


def extract_bearer_token(authorization: str | None) -> str:
    if not authorization:
        raise fastapi.HTTPException(
            status_code=401,
            detail="A seller session is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise fastapi.HTTPException(
            status_code=401,
            detail="Invalid seller authorization header.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return token.strip()


def decode_seller_token(authorization: str | None) -> dict[str, Any]:
    token = extract_bearer_token(authorization)
    try:
        claims = jwt.decode(
            token,
            _seller_secret(),
            algorithms=["HS256"],
            options={"require": ["exp", "sub"]},
        )
    except jwt.ExpiredSignatureError:
        raise fastapi.HTTPException(status_code=401, detail="Seller session expired.") from None
    except jwt.PyJWTError:
        raise fastapi.HTTPException(status_code=401, detail="Invalid seller session.") from None
    if claims.get("type") != "seller":
        raise fastapi.HTTPException(status_code=401, detail="Invalid seller session.")
    return claims


def create_company_review_token(
    company_id: str, action: str, ttl_hours: int = 72
) -> str:
    """Create a signed single-purpose token for approving or rejecting a company."""
    if action not in {"approve", "reject"}:
        raise ValueError(f"Unsupported review action: {action!r}")
    now = dt.datetime.now(dt.timezone.utc)
    payload = {
        "sub": str(company_id),
        "action": action,
        "type": "company_review",
        "iat": int(now.timestamp()),
        "exp": int((now + dt.timedelta(hours=max(1, ttl_hours))).timestamp()),
    }
    return jwt.encode(payload, _seller_secret(), algorithm="HS256")


def decode_company_review_token(token: str) -> dict[str, Any]:
    """Verify and decode a signed company review token."""
    try:
        claims = jwt.decode(
            (token or "").strip(),
            _seller_secret(),
            algorithms=["HS256"],
            options={"require": ["exp", "sub", "action"]},
        )
    except jwt.ExpiredSignatureError:
        raise fastapi.HTTPException(
            status_code=401, detail="This review link has expired."
        ) from None
    except jwt.PyJWTError:
        raise fastapi.HTTPException(
            status_code=400, detail="Invalid review link."
        ) from None
    if claims.get("type") != "company_review" or claims.get("action") not in {
        "approve",
        "reject",
    }:
        raise fastapi.HTTPException(status_code=400, detail="Invalid review link.")
    return claims


# ---------------------------------------------------------------------------
# One-time codes and email delivery
# ---------------------------------------------------------------------------


def generate_otp() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp(challenge_id: str, code: str) -> str:
    return hashlib.sha256(f"{challenge_id}:{code}".encode("utf-8")).hexdigest()


def verify_otp(challenge_id: str, code: str, expected_hash: str) -> bool:
    if not expected_hash:
        return False
    return hmac.compare_digest(hash_otp(challenge_id, (code or "").strip()), expected_hash)


def email_delivery_configured() -> bool:
    """Return True when at least one transactional email transport is configured."""
    return bool(
        os.getenv("SMTP_HOST", "").strip()
        or os.getenv("RESEND_API_KEY", "").strip()
    )


def is_development_environment() -> bool:
    """True for local dev and Vercel previews, false for production.

    ``HODOWO_ENV`` is authoritative when set.  Otherwise Vercel's own
    ``VERCEL_ENV`` decides, and a plain local process counts as development.
    """
    environment = os.getenv("HODOWO_ENV", "").strip().lower()
    if environment in {"prod", "production"}:
        return False
    if environment in {"dev", "development", "local", "test"}:
        return True
    vercel_environment = os.getenv("VERCEL_ENV", "").strip().lower()
    if vercel_environment == "production":
        return False
    return True


def _send_with_resend(to_email: str, subject: str, text: str) -> bool:
    """Send one email through the Resend HTTP API when configured."""
    api_key = os.getenv("RESEND_API_KEY", "").strip()
    if not api_key:
        return False
    sender = os.getenv(
        "RESEND_FROM", os.getenv("SMTP_FROM", "no-reply@hodowo.com")
    ).strip()
    try:
        response = httpx.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "from": sender,
                "to": [to_email],
                "subject": subject,
                "text": text,
            },
            timeout=10,
        )
        response.raise_for_status()
        return True
    except Exception as exc:  # noqa: BLE001 - mail failure must not crash the request
        logger.warning("Resend delivery failed: %s", exc)
        return False


def _send_with_smtp(to_email: str, subject: str, text: str) -> bool:
    """Send one email through SMTP when configured."""
    host = os.getenv("SMTP_HOST", "").strip()
    if not host:
        return False

    try:
        port = int(os.getenv("SMTP_PORT", "587"))
    except ValueError:
        port = 587
    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    sender = os.getenv("SMTP_FROM", username or "no-reply@hodowo.com").strip()
    use_tls = os.getenv("SMTP_STARTTLS", "true").strip().lower() not in {
        "0",
        "false",
        "no",
    }

    message = EmailMessage()
    message["From"] = sender
    message["To"] = to_email
    message["Subject"] = subject
    message.set_content(text)

    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=10) as smtp:
                if username:
                    smtp.login(username, password)
                smtp.send_message(message)
        else:
            with smtplib.SMTP(host, port, timeout=10) as smtp:
                if use_tls:
                    smtp.starttls()
                if username:
                    smtp.login(username, password)
                smtp.send_message(message)
        return True
    except Exception as exc:  # noqa: BLE001 - mail failure must not crash the request
        logger.warning("Could not send email through SMTP: %s", exc)
        return False


def send_email(to_email: str, subject: str, text: str) -> bool:
    """Deliver an email through Resend or SMTP, whichever is configured."""
    if _send_with_resend(to_email, subject, text):
        return True
    if _send_with_smtp(to_email, subject, text):
        return True
    if not email_delivery_configured():
        logger.warning(
            "No email transport is configured (set SMTP_HOST or RESEND_API_KEY); "
            "the message to %s was not sent.",
            to_email,
        )
    return False


def send_verification_email(to_email: str, code: str, company_name: str) -> bool:
    """Send the OTP through Resend or SMTP; return False when neither works.

    Local development and preview deployments have no mail provider.  The
    registration endpoint exposes the code in the response only when the
    environment is not production.
    """
    return send_email(
        to_email,
        "Verify your Howdowo seller email",
        (
            f"Hello,\n\n"
            f"Use this code to verify your work email for {company_name}:\n\n"
            f"    {code}\n\n"
            f"The code expires in 15 minutes. If you did not request this, ignore this email.\n"
        ),
    )


def send_invitation_email(to_email: str, company_name: str, inviter_name: str) -> bool:
    """Tell an invited colleague to register with their work email."""
    return send_email(
        to_email,
        f"Join {company_name} on Howdowo Seller Central",
        (
            f"Hello,\n\n"
            f"{inviter_name or 'A company administrator'} invited you to join "
            f"{company_name} on Howdowo Seller Central.\n\n"
            f"Register at https://app.hodowo.com/seller with this work email "
            f"({to_email}) and verify the code we send you.\n\n"
            f"If you were not expecting this invitation, ignore this email.\n"
        ),
    )


def owner_review_email() -> str:
    """Return the app owner mailbox that receives manual company review links."""
    for var in ("HODOWO_OWNER_EMAIL", "SMTP_USERNAME", "SMTP_FROM", "RESEND_FROM"):
        candidate = os.getenv(var, "").strip()
        if candidate and _EMAIL_RE.match(candidate):
            return normalize_email(candidate)
    return ""


def send_company_review_request_email(
    *,
    to_email: str,
    company: dict[str, Any],
    contact_name: str,
    contact_email: str,
    approve_url: str,
    reject_url: str,
) -> bool:
    """Email the app owner a one-click approval/rejection link for a pending company."""
    company_name = str(company.get("legal_name") or company.get("id") or "Unknown")
    vat_id = str(company.get("vat_id") or "—")
    classification = str(company.get("classification_label") or company.get("classification") or "—")
    warehouse = str(company.get("warehouse_location") or "—")
    phone = str(company.get("phone") or "—")
    gleif = company.get("gleif_verification") or {}
    vat_val = company.get("vat_validation") or {}
    gleif_msg = str(gleif.get("message") or "Not matched in GLEIF")
    vat_msg = str(vat_val.get("message") or "Not checked")

    return send_email(
        to_email,
        f"[Howdowo] Manual company approval needed: {company_name}",
        (
            f"A new seller company registration needs your manual review (no automatic GLEIF match).\n\n"
            f"Company:        {company_name}\n"
            f"Classification: {classification}\n"
            f"VAT / Tax ID:   {vat_id} ({vat_msg})\n"
            f"GLEIF check:    {gleif_msg}\n"
            f"Warehouse:      {warehouse}\n"
            f"Phone:          {phone}\n"
            f"Contact:        {contact_name} <{contact_email}>\n\n"
            f"Approve this company and notify the applicant:\n"
            f"  {approve_url}\n\n"
            f"Reject this company:\n"
            f"  {reject_url}\n\n"
            f"These links expire in 72 hours.\n"
        ),
    )


def send_company_approved_email(
    to_email: str, company_name: str, login_url: str
) -> bool:
    """Notify the registering seller that their company was approved."""
    return send_email(
        to_email,
        f"Your Howdowo Seller Central account for {company_name} is approved",
        (
            f"Hello,\n\n"
            f"Great news — your company registration for {company_name} has been approved.\n"
            f"Your Seller Central account is now active and you can sign in here:\n\n"
            f"  {login_url}\n\n"
            f"Welcome to Howdowo Seller Central.\n"
        ),
    )


def send_company_rejected_email(
    to_email: str, company_name: str, reason: str = ""
) -> bool:
    """Notify the registering seller that their company registration was declined."""
    note_line = f"\nReviewer note: {reason}\n" if reason else ""
    return send_email(
        to_email,
        f"Update on your Howdowo Seller Central registration for {company_name}",
        (
            f"Hello,\n\n"
            f"We could not approve the seller registration for {company_name} at this time.\n"
            f"{note_line}\n"
            f"If you believe this is a mistake, please reply to this email with your company documentation.\n"
        ),
    )


# ---------------------------------------------------------------------------
# Legal entity verification (GLEIF)
# ---------------------------------------------------------------------------

GLEIF_API_BASE = "https://api.gleif.org/api/v1"
GLEIF_TIMEOUT_SECONDS = 8.0

# Legal-form and generic tokens that do not help identify a specific company.
_COMPANY_NAME_STOPWORDS = frozenset(
    {
        "ab", "ag", "aktiengesellschaft", "aps", "as", "bhd", "bv", "co",
        "company", "corp", "corporation", "gmbh", "group", "holding", "inc",
        "incorporated", "kg", "kft", "limited", "llc", "ltd", "nv", "ohg",
        "oy", "plc", "pty", "sa", "sas", "sarl", "sl", "spa", "srl", "the",
        "ug",
    }
)


def company_name_tokens(name: str) -> set[str]:
    """Return the meaningful words of a legal name (no legal suffixes)."""
    normalized = re.sub(r"[^a-z0-9]+", " ", (name or "").lower())
    tokens = {
        token
        for token in normalized.split()
        if token and token not in _COMPANY_NAME_STOPWORDS
    }
    return tokens or {token for token in normalized.split() if token}


def _gleif_queries(legal_name: str) -> list[str]:
    """Progressively shorter prefixes, because GLEIF matches names by prefix."""
    words = (legal_name or "").split()
    queries: list[str] = []
    for size in (len(words), 3, 2, 1):
        if size <= 0 or size > len(words):
            continue
        candidate = " ".join(words[:size]).strip()
        if len(candidate) >= 3 and candidate not in queries:
            queries.append(candidate)
    return queries


def _gleif_record(record: dict[str, Any]) -> dict[str, Any]:
    attributes = record.get("attributes") or {}
    entity = attributes.get("entity") or {}
    registration = attributes.get("registration") or {}
    legal_name = entity.get("legalName") or {}
    address = entity.get("legalAddress") or {}
    return {
        "lei": str(attributes.get("lei") or record.get("id") or ""),
        "legal_name": str(legal_name.get("name") or "").strip(),
        "country": str(address.get("country") or "").upper(),
        "city": str(address.get("city") or "").strip(),
        "entity_status": str(entity.get("status") or "").upper(),
        "registration_status": str(registration.get("status") or "").upper(),
        "registered_at": registration.get("initialRegistrationDate"),
        "last_updated_at": registration.get("lastUpdateDate"),
    }


def _gleif_name_score(requested: set[str], candidate: set[str]) -> float:
    if not requested or not candidate:
        return 0.0
    if requested == candidate:
        return 1.0
    return len(requested & candidate) / len(requested | candidate)


async def lookup_gleif_entity(
    legal_name: str, country: str = "", lei: str = ""
) -> dict[str, Any]:
    """Look a company up in the GLEIF LEI registry.

    ``found`` is ``True`` when an active, issued LEI has a legal name that
    matches, ``False`` when the registry answered but nothing matched, and
    ``None`` when GLEIF is unavailable, so callers can send the registration to
    manual review instead of rejecting it.
    """
    query = (legal_name or "").strip()
    country = (country or "").strip().upper()
    result: dict[str, Any] = {
        "source": "gleif",
        "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "query": query,
        "lei_query": (lei or "").strip().upper(),
        "country": country,
        "found": None,
        "match": None,
        "candidates": [],
        "message": "",
    }
    if not query and not result["lei_query"]:
        result["message"] = "No legal name or LEI supplied."
        return result

    try:
        async with httpx.AsyncClient(timeout=GLEIF_TIMEOUT_SECONDS) as client:
            records: dict[str, dict[str, Any]] = {}
            if result["lei_query"]:
                response = await client.get(
                    f"{GLEIF_API_BASE}/lei-records/{quote(result['lei_query'])}",
                    headers={"Accept": "application/vnd.api+json"},
                )
                if response.status_code == 200:
                    payload = response.json()
                    if isinstance(payload.get("data"), dict):
                        record = _gleif_record(payload["data"])
                        if record["lei"]:
                            records[record["lei"]] = record
            else:
                requested = company_name_tokens(query)
                for candidate_query in _gleif_queries(query):
                    response = await client.get(
                        f"{GLEIF_API_BASE}/lei-records",
                        params={
                            "filter[entity.legalName]": candidate_query,
                            "page[size]": 5,
                        },
                        headers={"Accept": "application/vnd.api+json"},
                    )
                    if response.status_code != 200:
                        continue
                    for item in response.json().get("data", []):
                        record = _gleif_record(item)
                        if not record["lei"] or record["lei"] in records:
                            continue
                        record["match_score"] = round(
                            _gleif_name_score(
                                requested, company_name_tokens(record["legal_name"])
                            ),
                            3,
                        )
                        records[record["lei"]] = record
                    if any(
                        record.get("match_score", 0) >= 0.99
                        for record in records.values()
                    ):
                        break
    except Exception as exc:  # noqa: BLE001 - GLEIF outages must not crash signup
        logger.warning("GLEIF lookup failed: %s", exc)
        result["error"] = "The GLEIF registry is temporarily unavailable."
        result["message"] = (
            "We could not reach the GLEIF registry. The company will be reviewed manually."
        )
        return result

    candidates = list(records.values())
    for record in candidates:
        record["active"] = (
            record["registration_status"] == "ISSUED"
            and record["entity_status"] == "ACTIVE"
        )
        record.setdefault(
            "match_score",
            round(
                _gleif_name_score(
                    company_name_tokens(query),
                    company_name_tokens(record["legal_name"]),
                ),
                3,
            ),
        )
    candidates.sort(
        key=lambda record: (
            bool(record.get("active")),
            bool(country) and record["country"] == country,
            float(record.get("match_score") or 0),
        ),
        reverse=True,
    )

    eligible = [
        record
        for record in candidates
        if record.get("active")
        and float(record.get("match_score") or 0) >= 0.8
        and (
            not country
            or record["country"] == country
            or float(record.get("match_score") or 0) >= 0.99
        )
    ]
    result["candidates"] = candidates[:5]
    if eligible:
        result["found"] = True
        result["match"] = eligible[0]
        result["message"] = "Legal entity found and active in the GLEIF registry."
    elif candidates:
        result["found"] = False
        result["message"] = (
            "GLEIF returned entities, but none matched this legal name and "
            "country with an active LEI."
        )
    else:
        result["found"] = False
        result["message"] = "No GLEIF entity matched this legal name."
    return result


# ---------------------------------------------------------------------------
# VAT validation (VIES)
# ---------------------------------------------------------------------------


def normalize_vat_id(vat_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", vat_id or "").upper()


def vat_country(vat_id: str) -> str:
    normalized = normalize_vat_id(vat_id)
    return normalized[:2] if len(normalized) >= 2 else ""


async def validate_vat(vat_id: str) -> dict[str, Any]:
    """Validate an EU VAT number against VIES.

    Returns ``supported=False`` for non-EU numbers (the US seed company, for
    example) instead of pretending they are invalid.  Network failures return
    ``valid=None`` so callers can decide whether to retry or review manually.
    """
    normalized = normalize_vat_id(vat_id)
    country = vat_country(normalized)
    number = normalized[2:]
    result: dict[str, Any] = {
        "supported": country in EU_VAT_COUNTRIES,
        "valid": None,
        "country": country,
        "vat_number": number,
        "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    if not country or not number:
        result["error"] = "A VAT number must start with a country code."
        return result
    if country not in EU_VAT_COUNTRIES:
        result["message"] = "VIES only covers EU VAT numbers."
        return result

    url = (
        "https://ec.europa.eu/taxation_customs/vies/rest-api/ms/"
        f"{country}/vat/{number}"
    )
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            response = await client.get(url, headers={"Accept": "application/json"})
        if response.status_code != 200:
            result["error"] = f"VIES returned HTTP {response.status_code}."
            return result
        payload = response.json()
        result["valid"] = bool(payload.get("valid"))
        result["name"] = str(payload.get("name") or "").strip()
        result["address"] = str(payload.get("address") or "").strip()
        if not result["valid"]:
            result["message"] = "The VAT number is not active in VIES."
    except Exception as exc:  # noqa: BLE001 - VIES outages must not crash onboarding
        logger.warning("VIES validation failed: %s", exc)
        result["error"] = "The VAT service is temporarily unavailable."
    return result
