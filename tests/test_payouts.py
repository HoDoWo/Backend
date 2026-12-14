"""Seller payouts: IBAN check, balance pending/available, withdrawal (test mode)."""

from __future__ import annotations

import copy

import pytest
from fastapi.testclient import TestClient

import payouts_service
import shipping
from index import app
from jwt_helpers import bearer, make_token
from test_cart_delivery import BUYER, CHECKOUT, NOW, gateway, store  # noqa: F401 - pytest fixtures
from test_shipping import HOME_ADDRESS, SELLER, STEP, buyer, clock, seller  # noqa: F401

PAYOUTS = "/api/payouts"
# The seller's account is called Marc Ribas: the IBAN holder must match it.
seller = TestClient(app, headers=bearer(make_token(sub=SELLER, name="Marc Ribas")))  # noqa: F811
# Well-known example IBANs with valid check digits (not real accounts).
SPANISH = "ES91 2100 0418 4502 0005 1332"
ITALIAN = "IT60X0542811101000000123456"


class FakePayoutStore:
    def __init__(self):
        self.methods: dict[str, dict] = {}
        self.payouts: dict[str, dict] = {}

    def get_method(self, uid):
        return copy.deepcopy(self.methods.get(uid))

    def save_method(self, uid, method):
        self.methods[uid] = copy.deepcopy(method)

    def delete_method(self, uid):
        self.methods.pop(uid, None)

    def list_payouts(self, uid):
        rows = [{"payout_id": key, **value} for key, value in self.payouts.items() if value["uid"] == uid]
        return sorted(rows, key=lambda row: row["created_at"], reverse=True)

    def add_payout(self, payout_id, payout):
        self.payouts[payout_id] = copy.deepcopy(payout)


@pytest.fixture
def payouts(monkeypatch):
    fake = FakePayoutStore()
    monkeypatch.setattr(payouts_service, "get_store", lambda: fake)
    return fake


# ---------- IBAN ----------


@pytest.mark.parametrize("iban", [SPANISH, ITALIAN, "DE89370400440532013000", "fr14 2004 1010 0505 0001 3m02 606"])
def test_valid_ibans_pass(iban):
    assert payouts_service.iban_problem(iban) is None


@pytest.mark.parametrize(
    ("iban", "problem"),
    [
        ("ES91 2100 0418 4502 0005 1333", "checksum"),
        ("ES91 2100 0418 4502 0005 133", "length"),
        ("XX91 2100 0418 4502 0005 1332", "country"),
        ("hello", "format"),
        ("ES9A 2100 0418 4502 0005 1332", "format"),
    ],
)
def test_invalid_ibans_say_why(iban, problem):
    assert payouts_service.iban_problem(iban) == problem


def test_the_iban_is_never_shown_whole():
    assert payouts_service.mask_iban("ES9121000418450200051332") == "ES91 **** **** **** **** 1332"


def test_saving_a_valid_iban_verifies_it(payouts, clock):
    result = seller.put(f"{PAYOUTS}/method", json={"holder": "Marc Ribas", "iban": SPANISH})

    assert result.status_code == 200
    body = result.json()
    assert body["status"] == "verified" and body["iban_last4"] == "1332" and body["country"] == "ES"
    assert "2100" not in body["iban_masked"]
    assert payouts.methods[SELLER]["iban"] == "ES9121000418450200051332"


@pytest.mark.parametrize(
    ("body", "field", "reason"),
    [
        ({"holder": "Marc Ribas", "iban": "ES91 2100 0418 4502 0005 1333"}, "iban", "checksum"),
        ({"holder": "M4rc 123", "iban": SPANISH}, "holder", "invalid"),
    ],
)
def test_an_invalid_method_is_refused(payouts, clock, body, field, reason):
    result = seller.put(f"{PAYOUTS}/method", json=body)

    assert result.status_code == 422
    assert result.json()["detail"] == {"field": field, "reason": reason}
    assert payouts.methods == {}


def test_the_method_can_be_removed(store, payouts, clock):
    seller.put(f"{PAYOUTS}/method", json={"holder": "Marc Ribas", "iban": SPANISH})

    assert seller.delete(f"{PAYOUTS}/method").status_code == 204
    assert seller.get(PAYOUTS).json()["method"] is None


# ---------- balance ----------


def sell_fridge(body: dict) -> str:
    result = buyer.post(CHECKOUT, json={"cart_item_ids": ["c3"], **body})
    assert result.status_code == 200, result.text
    return result.json()["order_ids"][0]


def test_money_is_pending_until_the_parcel_is_delivered(store, payouts, clock):
    order_id = sell_fridge({"delivery": {SELLER: "ship:hodo_home"}, "shipping_address": HOME_ADDRESS})

    balance = seller.get(PAYOUTS).json()
    # The item price only: the shipping goes to the carrier.
    assert (balance["pending_cents"], balance["available_cents"]) == (12000, 0)

    seller.post(f"/api/marketplace/sales/{order_id}/ship")
    clock["ms"] += 3 * STEP
    balance = seller.get(PAYOUTS).json()
    assert (balance["pending_cents"], balance["available_cents"]) == (0, 12000)


def test_a_local_pickup_is_available_once_handed_over(store, payouts, clock):
    order_id = sell_fridge({"delivery": {SELLER: "pickup"}})
    assert seller.get(PAYOUTS).json()["pending_cents"] == 12000

    code = buyer.get(f"/api/marketplace/orders/{order_id}").json()["pickup"]["code"]
    sale = seller.post(f"/api/marketplace/sales/{order_id}/handed-over", json={"code": code}).json()

    assert sale["handed_over_at"] == clock["ms"]
    assert seller.get(PAYOUTS).json()["available_cents"] == 12000


def test_only_a_local_pickup_is_handed_over(store, payouts, clock):
    order_id = sell_fridge({"delivery": {SELLER: "ship:hodo_home"}, "shipping_address": HOME_ADDRESS})

    assert seller.post(f"/api/marketplace/sales/{order_id}/handed-over", json={"code": "000000"}).status_code == 409


def test_withdrawing_needs_a_verified_iban_and_money(store, payouts, clock):
    assert seller.post(f"{PAYOUTS}/withdraw").json()["detail"] == "add a verified IBAN first"

    seller.put(f"{PAYOUTS}/method", json={"holder": "Marc Ribas", "iban": SPANISH})
    assert seller.post(f"{PAYOUTS}/withdraw").json()["detail"] == "nothing to withdraw yet"


def test_withdrawing_sends_the_available_balance(store, payouts, clock):
    order_id = sell_fridge({"delivery": {SELLER: "pickup"}})
    code = buyer.get(f"/api/marketplace/orders/{order_id}").json()["pickup"]["code"]
    seller.post(f"/api/marketplace/sales/{order_id}/handed-over", json={"code": code})
    seller.put(f"{PAYOUTS}/method", json={"holder": "Marc Ribas", "iban": SPANISH})

    balance = seller.post(f"{PAYOUTS}/withdraw").json()

    assert balance["available_cents"] == 0 and balance["withdrawn_cents"] == 12000
    assert balance["payouts"][0]["amount_cents"] == 12000
    assert balance["payouts"][0]["iban_last4"] == "1332" and balance["payouts"][0]["status"] == "paid"


def test_the_buyer_has_no_balance_from_buying(store, payouts, clock):
    sell_fridge({"delivery": {SELLER: "pickup"}})

    balance = buyer.get(PAYOUTS).json()

    assert (balance["pending_cents"], balance["available_cents"]) == (0, 0)


def test_unpaid_sales_do_not_count(store, payouts, clock, monkeypatch, gateway):  # noqa: F811
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_123")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test_secret")
    sell_fridge({"delivery": {SELLER: "pickup"}})

    assert seller.get(PAYOUTS).json()["pending_cents"] == 0


def test_shipping_is_known_to_the_balance():
    assert shipping.is_delivered({"shipment": None}, NOW) is False


def test_another_users_token_has_its_own_balance(store, payouts, clock):
    other = TestClient(app, headers=bearer(make_token(sub="someone")))
    seller.put(f"{PAYOUTS}/method", json={"holder": "Marc Ribas", "iban": SPANISH})

    assert other.get(PAYOUTS).json()["method"] is None


# ---------- the IBAN holder is the account's own name ----------


@pytest.mark.parametrize("holder", ["Marc Ribas", "marc ribas", "RIBAS Marc", "Marc Ribas Puig", "Màrc Ribas"])
def test_the_holder_matching_the_account_name_is_accepted(payouts, clock, holder):
    result = seller.put(f"{PAYOUTS}/method", json={"holder": holder, "iban": SPANISH})

    assert result.status_code == 200, result.text
    assert result.json()["name_check"] == "match"
    assert payouts.methods[SELLER]["name_check"]["account_name"] == "Marc Ribas"


@pytest.mark.parametrize("holder", ["Laia Puig", "Marc Vidal", "Pere Ribas"])
def test_someone_elses_name_is_refused(payouts, clock, holder):
    result = seller.put(f"{PAYOUTS}/method", json={"holder": holder, "iban": SPANISH})

    assert result.status_code == 422
    assert result.json()["detail"] == {"field": "holder", "reason": "name_mismatch"}
    assert payouts.methods == {}


@pytest.mark.parametrize("holder", ["Marc Ribes", "M Ribas", "Mark Ribas", "Marc"])
def test_a_close_name_is_refused_with_the_account_name(payouts, clock, holder):
    result = seller.put(f"{PAYOUTS}/method", json={"holder": holder, "iban": SPANISH})

    assert result.status_code == 422
    assert result.json()["detail"] == {"field": "holder", "reason": "close_match", "account_name": "Marc Ribas"}


def test_an_account_without_a_full_name_must_set_it_first(payouts, clock, monkeypatch):
    import user_names

    monkeypatch.setattr(user_names, "lookup", lambda uid: None)
    nameless = TestClient(app, headers=bearer(make_token(sub="nameless")))
    first_name_only = TestClient(app, headers=bearer(make_token(sub="marc", name="Marc")))

    assert nameless.put(f"{PAYOUTS}/method", json={"holder": "Marc Ribas", "iban": SPANISH}).json()["detail"] == {
        "field": "holder", "reason": "account_name_missing"}
    assert first_name_only.put(f"{PAYOUTS}/method", json={"holder": "Marc Ribas", "iban": SPANISH}).json()[
        "detail"] == {"field": "holder", "reason": "account_name_incomplete", "account_name": "Marc"}


def test_a_renamed_account_cannot_withdraw_to_the_old_holder(store, payouts, clock):
    order_id = sell_fridge({"delivery": {SELLER: "pickup"}})
    code = buyer.get(f"/api/marketplace/orders/{order_id}").json()["pickup"]["code"]
    seller.post(f"/api/marketplace/sales/{order_id}/handed-over", json={"code": code})
    seller.put(f"{PAYOUTS}/method", json={"holder": "Marc Ribas", "iban": SPANISH})
    renamed = TestClient(app, headers=bearer(make_token(sub=SELLER, name="Jordi Vidal")))

    result = renamed.post(f"{PAYOUTS}/withdraw")

    assert result.status_code == 409
    assert result.json()["detail"] == {"field": "holder", "reason": "name_changed"}
    assert payouts.payouts == {}
