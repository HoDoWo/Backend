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
    """Return a small selection of in-stock marketplace items without user data."""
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
        },
        "currency": config.get_optional_env(
            "STRIPE_CURRENCY", config.DEFAULT_STRIPE_CURRENCY
        ).upper(),
    }
