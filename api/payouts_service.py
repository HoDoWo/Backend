"""Where a seller receives the money of their sales, and their balance (test mode).

The seller adds an IBAN and the holder's name. The IBAN is checked like a bank
would: country, length and the ISO 13616 mod-97 check digits. Made-up IBANs
with correct check digits pass, real ones are never needed. No money moves:
a withdrawal is recorded as paid at once.

The holder must be the person of the HoDoWo account (name_match.py), so whoever
gets into someone else's account cannot put their own IBAN there; the check is
repeated at every withdrawal, in case the account name changed since.

Balance of a seller (their second-hand sales, item price only; shipping goes to the carrier):

    pending     paid orders not delivered yet
    available   delivered (tracking) or handed over (local pickup), minus withdrawals
"""

from __future__ import annotations

import re
import uuid
from typing import Any

import checkout_service
import name_match
import payouts_store
import shipping

# IBAN length per country (ISO 13616), for the countries of the app's users and neighbours.
IBAN_LENGTHS = {
    "AD": 24, "AT": 20, "BE": 16, "CH": 21, "DE": 22, "DK": 18, "ES": 24, "FI": 18, "FR": 27, "GB": 22,
    "GR": 27, "IE": 22, "IT": 27, "LU": 20, "MC": 27, "NL": 18, "NO": 15, "PL": 28, "PT": 25, "SE": 24,
    "SM": 27,
}
_IBAN = re.compile(r"^[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}$")
_HOLDER = re.compile(r"^[^\W\d_]+(?:[ .'-][^\W\d_]+)*$", re.UNICODE)
MIN_WITHDRAWAL_CENTS = 100


class PayoutError(Exception):
    def __init__(self, status_code: int, detail: Any) -> None:
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


def get_store():
    return payouts_store


def normalise_iban(value: str) -> str:
    return re.sub(r"[\s-]", "", str(value or "")).upper()


def iban_problem(value: str) -> str | None:
    """Why [value] is not a valid IBAN, or None when it is."""
    iban = normalise_iban(value)
    if not _IBAN.match(iban):
        return "format"
    expected = IBAN_LENGTHS.get(iban[:2])
    if expected is None:
        return "country"
    if len(iban) != expected:
        return "length"
    # Move the first 4 characters to the end, letters become numbers (A=10 … Z=35).
    digits = "".join(str(int(char, 36)) for char in iban[4:] + iban[:4])
    return None if int(digits) % 97 == 1 else "checksum"


def mask_iban(iban: str) -> str:
    """ES91 **** **** **** **** 1332: the country, check digits and last 4 only."""
    return f"{iban[:4]} " + " ".join(["****"] * ((len(iban) - 8 + 3) // 4)) + f" {iban[-4:]}"


def _public_method(method: dict[str, Any] | None) -> dict[str, Any] | None:
    if not method:
        return None
    return {
        "holder": method["holder"],
        "iban_masked": mask_iban(method["iban"]),
        "iban_last4": method["iban"][-4:],
        "country": method["iban"][:2],
        "status": method["status"],
        "verified_at": method.get("verified_at"),
        "name_check": (method.get("name_check") or {}).get("result"),
        "test": True,
    }


def get_method(uid: str) -> dict[str, Any] | None:
    return _public_method(get_store().get_method(uid))


def holder_problem(holder: str, account_name: str | None) -> dict[str, Any] | None:
    """Why [holder] cannot be paid for the account called [account_name], or None.

    The account needs a full name (name and surname, Profile screen) and the holder
    must be that person: a close match is refused too, with the account name as
    the suggestion, like a bank's Verification of Payee.
    """
    if not account_name:
        return {"field": "holder", "reason": "account_name_missing"}
    if len(name_match.tokens(account_name)) < 2:
        return {"field": "holder", "reason": "account_name_incomplete", "account_name": account_name}
    result = name_match.compare(holder, account_name)
    if result == name_match.MATCH:
        return None
    if result == name_match.CLOSE_MATCH:
        return {"field": "holder", "reason": "close_match", "account_name": account_name}
    return {"field": "holder", "reason": "name_mismatch"}


def save_method(uid: str, holder: str, iban: str, account_name: str | None) -> dict[str, Any]:
    holder = " ".join(str(holder or "").split())
    if not (2 <= len(holder) <= 80) or not _HOLDER.match(holder):
        raise PayoutError(422, {"field": "holder", "reason": "invalid"})
    problem = iban_problem(iban)
    if problem:
        raise PayoutError(422, {"field": "iban", "reason": problem})
    name_problem = holder_problem(holder, account_name)
    if name_problem:
        raise PayoutError(422, name_problem)
    now = checkout_service.now_ms()
    method = {
        "holder": holder,
        "iban": normalise_iban(iban),
        # Test verification: a valid IBAN is verified at once (a real bank would send a micro-payment).
        "status": "verified",
        "verified_at": now,
        # The account name the holder was checked against (Verification of Payee, test).
        "name_check": {"result": name_match.MATCH, "account_name": account_name, "at": now},
        "created_at": now,
        "test": True,
    }
    get_store().save_method(uid, method)
    return _public_method(method)


def delete_method(uid: str) -> None:
    get_store().delete_method(uid)


def _sale_is_complete(order: dict[str, Any], now: int) -> bool:
    if order.get("shipment"):
        return shipping.is_delivered(order, now)
    return bool(order.get("handed_over_at"))


def balance(uid: str) -> dict[str, Any]:
    now = checkout_service.now_ms()
    sales = [order for order in checkout_service.get_store().list_seller_orders(uid, 500)
             if order.get("status") == "paid"]
    earned = sum(int(order.get("subtotal_cents") or 0) for order in sales if _sale_is_complete(order, now))
    pending = sum(int(order.get("subtotal_cents") or 0) for order in sales if not _sale_is_complete(order, now))
    payouts = get_store().list_payouts(uid)
    withdrawn = sum(int(payout.get("amount_cents") or 0) for payout in payouts)
    return {
        "available_cents": max(earned - withdrawn, 0),
        "pending_cents": pending,
        "withdrawn_cents": withdrawn,
        "currency": "eur",
        "method": get_method(uid),
        "payouts": [
            {key: payout.get(key) for key in ("payout_id", "amount_cents", "iban_last4", "status", "created_at")}
            for payout in payouts
        ],
        "min_withdrawal_cents": MIN_WITHDRAWAL_CENTS,
        "test": True,
    }


def withdraw(uid: str, account_name: str | None) -> dict[str, Any]:
    """Send the whole available balance to the verified IBAN (simulated: paid at once)."""
    method = get_store().get_method(uid)
    if not method or method.get("status") != "verified":
        raise PayoutError(409, "add a verified IBAN first")
    if holder_problem(method["holder"], account_name):
        # The account name changed since the IBAN was added: it must be confirmed again.
        raise PayoutError(409, {"field": "holder", "reason": "name_changed"})
    available = balance(uid)["available_cents"]
    if available < MIN_WITHDRAWAL_CENTS:
        raise PayoutError(409, "nothing to withdraw yet")
    payout_id = uuid.uuid4().hex
    get_store().add_payout(payout_id, {
        "uid": uid,
        "amount_cents": available,
        "iban_last4": method["iban"][-4:],
        "status": "paid",
        "created_at": checkout_service.now_ms(),
        "test": True,
    })
    return balance(uid)
