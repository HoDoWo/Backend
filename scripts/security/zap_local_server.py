"""Run the backend on this computer with an in-memory Firestore, for the OWASP ZAP scans (#159, #277).

    python scripts/security/zap_local_server.py            # http://127.0.0.1:8080

Nothing reaches Firebase, Stripe (simulated checkout), OpenRouter or Kie: the
real endpoints, validation, auth and rate limits run on fake data, so ZAP can
attack them without touching production. The seed catalogue is loaded and two
users get a listing, a cart line and a paid order, so the IDOR checks have
something to steal.

The JWTs of the two test users (HS256, local secret) are written to
``scripts/security/out/tokens.json``; ZAP sends user A's as the bearer token.

Sprint 3 (#277) adds what its endpoints need: user A sold a listing to user B
(a sale with a pickup code), two partners (``partner-a``/``partner-b`` claims)
and two verified Seller Central companies with an admin and a non-admin seller
each, whose seller session tokens are written to the same file.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
OUT = ROOT / "scripts" / "security" / "out"
SECRET = "local-zap-secret-not-used-anywhere-else-0123456789"

# Settings before the app is imported: local JWT secret, no third-party keys.
os.environ.update({
    "JWT_SECRET": SECRET,
    "ALLOWED_ORIGINS": "http://localhost:3000",
    "LISTING_IMAGES_BACKEND": "firestore",
    # A local webhook secret, so a webhook without a valid Stripe signature is checked (and refused).
    "STRIPE_WEBHOOK_SECRET": "whsec_local_zap_only",
})
for name in ("JWT_JWKS_URL", "STRIPE_SECRET_KEY", "OPENROUTER_API_KEY", "KIE_API_KEY",
             "FIREBASE_SERVICE_ACCOUNT_JSON"):
    os.environ.pop(name, None)
sys.path[:0] = [str(ROOT / "api"), str(ROOT / "tests")]

import catalogue_import
import firebase_store
import jwt
import uvicorn
from firebase_admin import firestore
from test_forum_store import Batch, Collection, Db, Inc

firestore.Increment = Inc  # the fake applies Inc counters


_where = Collection.where


def _where_with_filter(self, field=None, op=None, value=None, *, filter=None):
    """The fake also takes ``where(filter=FieldFilter(...))``, as firebase_store writes it."""
    if filter is not None:
        field, op, value = filter.field_path, filter.op_string, filter.value
    return _where(self, field, op, value)


Collection.where = _where_with_filter


class _Batch(Batch):
    def set(self, ref, data, merge=False):  # catalogue import writes with merge=True
        super().set(ref, data)


class LocalDb(Db):
    def batch(self):
        return _Batch(self)


DB = LocalDb()
firebase_store.get_firestore_client = lambda: DB


def token(uid: str, name: str) -> str:
    return jwt.encode({"sub": uid, "name": name, "exp": int(time.time()) + 7 * 24 * 3600}, SECRET, algorithm="HS256")


def seed() -> dict[str, str]:
    catalogue_import.import_seed(catalogue_import.FirestoreCatalogue(DB), ROOT / "scripts" / "seed", dry_run=False)
    now = int(time.time() * 1000)
    for uid, listing in (("user-a", "listing-a"), ("user-b", "listing-b")):
        DB.docs[f"listings/{listing}"] = {
            "title": f"Fridge of {uid}", "description": "Works well, collected from home.", "price": 120.0,
            "category": "refrigerator", "owner_uid": uid, "seller_name": uid, "status": "active", "quantity": 1,
            "condition": "used-good", "listing_kind": "appliance", "image_urls": [], "created_at": now,
            "handover_methods": ["pickup"], "pickup_zip": "28001", "type": "used",
        }
        DB.docs[f"carts/cart-{uid}"] = {
            "uid": uid, "product_type": "part", "product_id": "HDW-P-001", "quantity": 1,
            "added_price_cents": 2490, "added_at": now,
        }
        DB.docs[f"orders/order-{uid}"] = {
            "uid": uid, "checkout_id": f"co-{uid}", "status": "paid", "created_at": now, "paid_at": now,
            "seller_id": "hodowo", "seller_name": "HoDoWo", "currency": "eur", "subtotal_cents": 2490,
            "shipping_cents": 0, "total_cents": 2490, "shipping_method": "shipping", "delivery": None,
            "items": [{"product_type": "part", "product_id": "HDW-P-001", "title": "Drain pump", "quantity": 1,
                       "unit_price_cents": 2490, "price_cents": 2490, "offer_id": None}],
        }
    # Sprint 3: a paid sale of A's listing to B, handed over at pickup.
    DB.docs["orders/sale-user-a"] = {
        "uid": "user-b", "seller_id": "user-a", "checkout_id": "co-sale-a", "status": "paid",
        "created_at": now, "paid_at": now, "seller_name": "user-a", "currency": "eur",
        "subtotal_cents": 12000, "shipping_cents": 0, "total_cents": 12000, "shipping_method": "pickup",
        "delivery": None, "pickup_code": "482913",
        "items": [{"product_type": "used", "product_id": "listing-a", "title": "Fridge of user-a", "quantity": 1,
                   "unit_price_cents": 12000, "price_cents": 12000, "offer_id": None}],
    }
    for partner in ("partner-a", "partner-b"):
        DB.docs[f"partners/{partner}"] = {"name": f"Zap {partner}", "status": "approved", "active": True}
        DB.docs[f"partner_products/{partner}-pump"] = {
            "id": f"{partner}-pump", "partner_id": partner, "partner_name": partner, "title": "Drain pump",
            "price_cents": 2490, "stock": 5, "available": True, "category": "parts",
        }
    tokens = {uid: token(uid, f"Zap Tester {uid[-1].upper()}") for uid in ("user-a", "user-b", "user-c")}
    for partner in ("partner-a", "partner-b"):
        tokens[partner] = jwt.encode({"sub": f"uid-{partner}", "name": partner, "role": "partner",
                                      "partner_id": partner, "exp": int(time.time()) + 7 * 24 * 3600},
                                     SECRET, algorithm="HS256")
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "tokens.json").write_text(json.dumps(tokens, indent=2))
    return tokens


def seed_sellers(tokens: dict[str, str]) -> None:
    """Two verified Seller Central companies, each with an admin and a non-admin seller."""
    import seller_auth
    from endpoints import sellers

    for key in ("a", "b"):
        company = f"zap-company-{key}"
        sellers._registered_companies[company] = {
            "id": company, "legal_name": f"Zap Test Company {key.upper()} S.L.", "vat_id": f"ESB0000000{key}",
            "status": "verified", "verified": True, "partner_tier": 3, "domain": f"zap-{key}.example",
        }
        for role, is_admin in (("admin", True), ("staff", False)):
            seller = {"id": f"seller-{key}-{role}", "company_id": company, "full_name": f"Zap {role} {key}",
                      "email": f"{role}@zap-{key}.example", "role": "Admin" if is_admin else "Catalog",
                      "password_hash": seller_auth.hash_password(f"local-only-{key}-{role}-pass"),
                      "status": "active", "is_admin": is_admin, "email_verified_at": "seed"}
            sellers._registered_sellers[seller["email"]] = seller
            tokens[f"seller-{key}-{role}"] = seller_auth.create_seller_token(seller)
        DB.docs[f"partner_products/prod-{key}"] = {
            "id": f"prod-{key}", "partner_id": company, "title": f"Drain pump {key.upper()}", "sku": f"ZAP-{key}",
            "status": "Active", "price_cents": 2490, "stock": 5, "category": "parts",
        }
        DB.docs[f"orders/corder-{key}"] = {
            "uid": "user-c", "seller_id": company, "status": "paid", "created_at": int(time.time() * 1000),
            "total_cents": 2490, "currency": "eur",
            "items": [{"product_type": "new", "product_id": f"prod-{key}", "title": "Drain pump", "quantity": 1,
                       "unit_price_cents": 2490, "price_cents": 2490}],
        }
    (OUT / "tokens.json").write_text(json.dumps(tokens, indent=2))


if __name__ == "__main__":
    tokens = seed()
    from index import app

    seed_sellers(tokens)

    port = int(os.getenv("PORT", "8080"))
    print(f"HoDoWo backend on http://127.0.0.1:{port} (in-memory Firestore), tokens in {OUT / 'tokens.json'}")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
