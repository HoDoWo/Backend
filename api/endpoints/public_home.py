"""Public, read-only data for the web landing page."""

from __future__ import annotations

from typing import Any

import config
import firebase_store
import logging_config
from fastapi import APIRouter, HTTPException

logger = logging_config.get_logger(__name__)

public_home_router = APIRouter(tags=["public"])


@public_home_router.get("/api/public/home")
async def public_home() -> dict[str, Any]:
    """Return a small selection of in-stock marketplace items and real user/catalogue counts."""
    try:
        result = firebase_store.search_marketplace(
            query="",
            item_type="all",
            category=None,
            brand=None,
            min_price=None,
            max_price=None,
            cursor=None,
            limit=4,
            include_counts=True,
        )
    except (firebase_store.FirebaseConfigurationError, RuntimeError) as exc:
        logger.error("Public homepage catalogue lookup failed: %s", exc)
        raise HTTPException(
            status_code=503, detail="marketplace persistence is unavailable"
        ) from exc

    # Retrieve actual user count dynamically from Firestore or registered sellers
    user_count = 1
    db = None
    try:
        if config.get_optional_env("FIREBASE_PROJECT_ID", "").strip() or config.get_optional_env("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip():
            db = firebase_store.get_firestore_client()
    except Exception:
        db = None

    if db is not None:
        try:
            users_ref = list(db.collection("users").stream())
            partners_ref = list(db.collection("partners").stream())
            sellers_ref = list(db.collection("sellers").stream())
            db_count = len(users_ref) + len(partners_ref) + len(sellers_ref)
            if db_count > 0:
                user_count = db_count
        except Exception:
            pass

    try:
        import sellers
        if hasattr(sellers, "_registered_sellers"):
            local_count = len(sellers._registered_sellers)
            if local_count > user_count:
                user_count = local_count
    except Exception:
        pass

    total_users = max(user_count, 1)

    public_fields = (
        "id",
        "title",
        "category",
        "brand",
        "model",
        "type",
        "listing_kind",
        "price",
        "image_urls",
    )
    return {
        "items": [
            {field: item.get(field) for field in public_fields}
            for item in result["items"]
        ],
        "counts": {
            "listings": result["total_count"],
            "brands": result["brand_count"],
            "users": total_users,
        },
        "currency": config.get_optional_env(
            "STRIPE_CURRENCY", config.DEFAULT_STRIPE_CURRENCY
        ).upper(),
    }
