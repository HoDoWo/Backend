"""Partner tier plans and seller-portal feature entitlements.

Single source of truth for what each partner tier can access in Seller Central.
The frontend mirrors the feature keys so a partner sees exactly the dashboard
benefits their current tier includes, while the API enforces the same rules.
"""

from __future__ import annotations

from typing import Any

# Features exposed by the seller portal. Keys are shared with the web client.
TIER_FEATURES: tuple[str, ...] = (
    "overview",
    "inventory",
    "add_product",
    "orders",
    "analytics",
    "ai_diagnostic_demand",
)

TIER_PLANS: dict[int, dict[str, Any]] = {
    1: {
        "tier": 1,
        "name": "Tier 1 Partner",
        "monthly_price_usd": 199,
        "commission_pct": 0.05,
    },
    2: {
        "tier": 2,
        "name": "Tier 2 Partner",
        "monthly_price_usd": 79,
        "commission_pct": 0.03,
    },
    3: {
        "tier": 3,
        "name": "Tier 3 / Standard",
        "monthly_price_usd": 29,
        "commission_pct": 0.01,
    },
}

TIER_BENEFITS: dict[int, dict[str, bool]] = {
    1: {
        "overview": True,
        "inventory": True,
        "add_product": True,
        "orders": True,
        "analytics": True,
        "ai_diagnostic_demand": True,
    },
    2: {
        "overview": True,
        "inventory": True,
        "add_product": True,
        "orders": True,
        "analytics": True,
        "ai_diagnostic_demand": False,
    },
    3: {
        "overview": False,
        "inventory": True,
        "add_product": True,
        "orders": True,
        "analytics": False,
        "ai_diagnostic_demand": False,
    },
}


def normalize_tier(value: Any) -> int:
    """Map any stored tier value to a supported tier (defaults to 3)."""
    try:
        tier = int(value)
    except (TypeError, ValueError):
        return 3
    return tier if tier in TIER_PLANS else 3


def tier_plan(tier: Any) -> dict[str, Any]:
    return dict(TIER_PLANS[normalize_tier(tier)])


def tier_benefits(tier: Any) -> dict[str, bool]:
    return dict(TIER_BENEFITS[normalize_tier(tier)])


def tier_features(tier: Any) -> list[str]:
    benefits = tier_benefits(tier)
    return [feature for feature in TIER_FEATURES if benefits[feature]]


def has_tier_feature(tier: Any, feature: str) -> bool:
    return bool(tier_benefits(tier).get(feature))


def tier_entitlements(company: dict[str, Any] | None) -> dict[str, Any]:
    """Public entitlement payload for a company document."""
    raw_tier = (company or {}).get("partner_tier")
    tier = normalize_tier(raw_tier)
    plan = tier_plan(tier)
    return {
        "partner_tier": tier,
        "commission_pct": plan["commission_pct"],
        "plan": plan,
        "benefits": tier_benefits(tier),
        "features": tier_features(tier),
    }
