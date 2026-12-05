"""Seller identity primitives: passwords, sessions, email and company checks.

The seller portal is separate from the buyer identity provider.  This module
keeps the pieces that do not need Firestore in one place so the endpoints can
stay focused on business rules:

* password hashing/verification (PBKDF2-HMAC-SHA256, no extra dependency),
* signed seller session tokens,
* corporate email/domain policy,
* one-time-code email delivery,
* DNS TXT domain-control checks,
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

import fastapi
import httpx
import jwt
import logging_config

logger = logging_config.get_logger(__name__)

PBKDF2_ITERATIONS = 260_000
_PASSWORD_PREFIX = "pbkdf2_sha256"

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

_DOMAIN_TXT_PREFIX = "_hodowo-challenge"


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


def verification_record_name(domain: str) -> str:
    return f"{_DOMAIN_TXT_PREFIX}.{normalize_domain(domain)}"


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
    return f"{_PASSWORD_PREFIX}${PBKDF2_ITERATIONS}${_b64encode(salt)}${_b64encode(digest)}"


def password_needs_rehash(stored: str | None) -> bool:
    if not stored:
        return True
    if not stored.startswith(f"{_PASSWORD_PREFIX}$"):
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
    if not stored.startswith(f"{_PASSWORD_PREFIX}$"):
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


def send_verification_email(to_email: str, code: str, company_name: str) -> bool:
    """Send the OTP through SMTP when configured; otherwise return False.

    Local development has no mail provider.  The registration endpoint exposes
    the code in the response only when the environment is not production.
    """
    host = os.getenv("SMTP_HOST", "").strip()
    if not host:
        logger.warning("SMTP is not configured; seller verification email was not sent.")
        return False

    try:
        port = int(os.getenv("SMTP_PORT", "587"))
    except ValueError:
        port = 587
    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    sender = os.getenv("SMTP_FROM", username or "no-reply@hodowo.com").strip()
    use_tls = os.getenv("SMTP_STARTTLS", "true").strip().lower() not in {"0", "false", "no"}

    message = EmailMessage()
    message["From"] = sender
    message["To"] = to_email
    message["Subject"] = "Verify your Howdowo seller email"
    message.set_content(
        f"Hello,\n\n"
        f"Use this code to verify your work email for {company_name}:\n\n"
        f"    {code}\n\n"
        f"The code expires in 15 minutes. If you did not request this, ignore this email.\n"
    )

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
    except Exception as exc:  # noqa: BLE001 - mail failure must not crash registration
        logger.warning("Could not send seller verification email: %s", exc)
        return False


def send_invitation_email(to_email: str, company_name: str, inviter_name: str) -> bool:
    """Tell an invited colleague to register with their work email."""
    host = os.getenv("SMTP_HOST", "").strip()
    if not host:
        logger.warning("SMTP is not configured; seller invitation email was not sent.")
        return False

    try:
        port = int(os.getenv("SMTP_PORT", "587"))
    except ValueError:
        port = 587
    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    sender = os.getenv("SMTP_FROM", username or "no-reply@hodowo.com").strip()
    use_tls = os.getenv("SMTP_STARTTLS", "true").strip().lower() not in {"0", "false", "no"}

    message = EmailMessage()
    message["From"] = sender
    message["To"] = to_email
    message["Subject"] = f"Join {company_name} on Howdowo Seller Central"
    message.set_content(
        f"Hello,\n\n"
        f"{inviter_name or 'A company administrator'} invited you to join "
        f"{company_name} on Howdowo Seller Central.\n\n"
        f"Register at https://app.hodowo.com/seller with this work email "
        f"({to_email}) and verify the code we send you.\n\n"
        f"If you were not expecting this invitation, ignore this email.\n"
    )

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
    except Exception as exc:  # noqa: BLE001 - mail failure must not crash the invite
        logger.warning("Could not send seller invitation email: %s", exc)
        return False


# ---------------------------------------------------------------------------
# Domain control (DNS TXT)
# ---------------------------------------------------------------------------


def lookup_txt_records(name: str) -> list[str]:
    """Return TXT records for a name, or an empty list when DNS is unavailable."""
    try:
        import dns.resolver  # type: ignore[import-not-found]
    except Exception:
        logger.warning("dnspython is not installed; DNS verification cannot run.")
        return []

    try:
        answers = dns.resolver.resolve(name, "TXT", lifetime=6)
    except Exception:
        return []

    records: list[str] = []
    for answer in answers:
        strings = getattr(answer, "strings", None)
        if strings:
            records.append(b"".join(strings).decode("utf-8", "replace"))
        else:
            records.append(str(answer).strip('"'))
    return records


def verify_domain_txt(domain: str, token: str) -> bool:
    expected = f"hodowo-verify={token}"
    records = lookup_txt_records(verification_record_name(domain))
    return any(expected in record for record in records)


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
