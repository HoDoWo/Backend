"""One-off donations to support HoDoWo (app-kotlin #20).

Flow:
    app -> POST /api/donations -> Stripe PaymentIntent (test mode)
        -> app PaymentSheet -> Stripe webhook -> donations/{id} "paid"

Card data never reaches the backend. A donation is not an order: it is stored
in its own collection, has no seller and never appears in checkout history.
"""

from __future__ import annotations

import logging_config
import uuid
from typing import Any

import config
import donations_store
import stripe_gateway

logger = logging_config.get_logger(__name__)

# Stripe refuses charges below 0.50 €; 1 € is a friendlier minimum and 500 €
# keeps a demo/test account away from accidental large payments.
MIN_CENTS = 100
MAX_CENTS = 50_000
PUBLIC_FIELDS = ("donation_id", "amount_cents", "currency", "status", "created_at", "paid_at")


class DonationError(Exception):
    """Donation refused; carries the HTTP status and a client-safe detail."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def get_store():
    """Return the persistence backend (replaced by a fake in the tests)."""
    return donations_store


def get_gateway():
    """Return the Stripe gateway (replaced by a fake in the tests)."""
    return stripe_gateway


def now_ms() -> int:
    import time

    return int(time.time() * 1000)


def public_donation(donation: dict[str, Any]) -> dict[str, Any]:
    return {field: donation.get(field) for field in PUBLIC_FIELDS}


def create_donation(uid: str, amount_cents: int) -> dict[str, Any]:
    """Create the PaymentIntent of a donation and remember it as pending."""
    if not isinstance(amount_cents, int) or not MIN_CENTS <= amount_cents <= MAX_CENTS:
        raise DonationError(422, f"amount must be between {MIN_CENTS} and {MAX_CENTS} cents")

    settings = config.get_stripe_settings()
    if not settings.secret_key:
        raise DonationError(503, "donations are not configured")

    donation_id = uuid.uuid4().hex
    created_at = now_ms()
    try:
        intent = get_gateway().create_payment_intent(
            secret_key=settings.secret_key,
            amount_cents=amount_cents,
            currency=settings.currency,
            metadata={"kind": "donation", "donation_id": donation_id, "uid": uid},
            idempotency_key=f"donation-{donation_id}",
        )
    except stripe_gateway.PaymentGatewayError as exc:
        logger.error("Donation PaymentIntent failed: %s", exc)
        raise DonationError(502, "the donation could not be started") from exc

    donation = {
        "donation_id": donation_id,
        "uid": uid,
        "amount_cents": amount_cents,
        "currency": settings.currency,
        "status": "pending",
        "payment_intent_id": intent["id"],
        "created_at": created_at,
        "paid_at": None,
    }
    get_store().save_donation(donation)
    return {
        "donation_id": donation_id,
        "amount_cents": amount_cents,
        "currency": settings.currency,
        "client_secret": intent["client_secret"],
    }


def list_donations(uid: str) -> list[dict[str, Any]]:
    """The user's own donations, newest first."""
    return [public_donation(donation) for donation in get_store().list_donations(uid)]


def is_donation_event(event: dict[str, Any]) -> bool:
    intent = (event.get("data") or {}).get("object") or {}
    return (intent.get("metadata") or {}).get("kind") == "donation"


def apply_payment_event(event: dict[str, Any], status: str) -> None:
    """Update the donation of a Stripe payment_intent event.

    Called from the shared Stripe webhook: the caller has already claimed the
    event, so a duplicate delivery is not applied twice.
    """
    intent = (event.get("data") or {}).get("object") or {}
    metadata = intent.get("metadata") or {}
    donation_id = str(metadata.get("donation_id") or "").strip()
    if not donation_id:
        logger.warning("Stripe event %s has no donation_id, ignored", event.get("id"))
        return

    donation = get_store().get_donation(donation_id)
    if not donation:
        logger.warning("No donation %s for event %s", donation_id, event.get("id"))
        return
    if intent.get("id") != donation.get("payment_intent_id"):
        logger.error("Donation %s does not belong to PaymentIntent %s", donation_id, intent.get("id"))
        return

    if status != "paid":
        # A failed attempt can still be retried in the PaymentSheet; a paid
        # donation never goes back.
        if donation.get("status") in ("pending", "failed"):
            get_store().update_donation(donation_id, {"status": status})
        return

    received = intent.get("amount_received", intent.get("amount"))
    if received != donation.get("amount_cents") or str(intent.get("currency", "")).lower() != donation.get("currency"):
        logger.error(
            "Amount mismatch for donation %s: expected %s %s, got %s %s",
            donation_id,
            donation.get("amount_cents"),
            donation.get("currency"),
            received,
            intent.get("currency"),
        )
        return

    get_store().update_donation(donation_id, {"status": "paid", "paid_at": now_ms()})
