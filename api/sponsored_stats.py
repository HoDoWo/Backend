"""Sponsored product performance statistics (Backend#97, app-kotlin #275).

The app sends batched impressions and clicks to ``POST /api/events``; this module
validates them, attributes each one to a partner and keeps a daily aggregate.
Partners then read ``GET /api/partner/stats`` and ``GET /api/partner/stats.csv``
for their own numbers only.

No personal data is kept: an event is (what happened, which product, which
campaign, which surface, when). The signed-in uid is never stored.
"""

from __future__ import annotations

import csv
import io
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any

import logging_config

logger = logging_config.get_logger(__name__)

# What the app may report. add_to_cart and checkout are the "leads" of #97.
EVENT_TYPES = ("impression", "click", "add_to_cart", "checkout")
MAX_BATCH = 200
MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000
MAX_FUTURE_MS = 24 * 60 * 60 * 1000
MAX_RANGE_DAYS = 366
DEFAULT_RANGE_DAYS = 30
UNATTRIBUTED = "unattributed"

# Stored counter field (singular event type) -> response field (plural).
_COUNTER_FIELDS = (
    ("impression", "impressions"),
    ("click", "clicks"),
    ("add_to_cart", "add_to_cart"),
    ("checkout", "checkout"),
)


class SponsoredError(Exception):
    """Request refused; carries the HTTP status and a client-safe detail."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def get_store():
    """Return the persistence backend (replaced by a fake in the tests)."""
    import sponsored_store

    return sponsored_store


def _day(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc).date().isoformat()


def _text(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] if text else None


def _valid_event(raw: Any, now_ms: int) -> tuple[dict[str, Any] | None, str | None]:
    """Normalise one event, or return why it is refused."""
    if not isinstance(raw, dict):
        return None, "event must be an object"

    kind = str(raw.get("type") or "").strip()
    if kind not in EVENT_TYPES:
        return None, f"type must be one of {', '.join(EVENT_TYPES)}"

    product_id = _text(raw.get("product_id"), 128)
    if not product_id or "/" in product_id:
        return None, "product_id is required and may not contain '/'"

    surface = _text(raw.get("surface"), 40)
    if not surface:
        return None, "surface is required"

    try:
        timestamp = int(raw.get("timestamp"))
    except (TypeError, ValueError):
        return None, "timestamp must be epoch milliseconds"
    if timestamp <= 0:
        return None, "timestamp must be positive"
    if timestamp < now_ms - MAX_AGE_MS or timestamp > now_ms + MAX_FUTURE_MS:
        return None, "timestamp is outside the accepted window"

    return {
        "type": kind,
        "product_id": product_id,
        "partner": _text(raw.get("partner"), 120),
        "partner_id": _text(raw.get("partner_id"), 120),
        "campaign": _text(raw.get("campaign"), 120),
        "surface": surface,
        "timestamp": timestamp,
    }, None


def record_events(raw_events: Any, now_ms: int | None = None) -> dict[str, Any]:
    """Validate a batch and add it to the daily aggregates.

    The request schema already refuses malformed payloads; here stale or
    inconsistent items are skipped so they never poison an otherwise good batch.
    The response says how many were accepted.
    """
    if not isinstance(raw_events, list):
        raise SponsoredError(422, "events must be a list")
    if len(raw_events) > MAX_BATCH:
        raise SponsoredError(422, f"at most {MAX_BATCH} events per batch")

    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    store = get_store()
    names = store.partner_name_map()
    known_ids = set(names.values())

    rows: list[dict[str, Any]] = []
    rejected = 0
    for raw in raw_events:
        event, reason = _valid_event(raw, now)
        if event is None:
            rejected += 1
            logger.info("Skipped sponsored event: %s", reason)
            continue

        partner_id = event["partner_id"] if event["partner_id"] in known_ids else None
        if partner_id is None and event["partner"]:
            partner_id = names.get(event["partner"].lower())
        event["partner_id"] = partner_id or UNATTRIBUTED
        event["date"] = _day(event["timestamp"])
        rows.append(event)

    if rows:
        store.record(rows)
    return {"accepted": len(rows), "rejected": rejected}


def _parse_day(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise SponsoredError(422, "dates must use YYYY-MM-DD") from None


def date_range(from_value: str | None, to_value: str | None, today: date | None = None) -> tuple[str, str]:
    """Validate ``from``/``to`` (inclusive, ISO days) and default to the last 30 days."""
    end = _parse_day(to_value) or (today or datetime.now(timezone.utc).date())
    start = _parse_day(from_value) or (end - timedelta(days=DEFAULT_RANGE_DAYS - 1))
    if start > end:
        raise SponsoredError(422, "from must be on or before to")
    if (end - start).days >= MAX_RANGE_DAYS:
        raise SponsoredError(422, f"the range may span at most {MAX_RANGE_DAYS} days")
    return start.isoformat(), end.isoformat()


def _ctr(clicks: int, impressions: int) -> float:
    return round(clicks / impressions, 4) if impressions else 0.0


def _empty() -> dict[str, int]:
    return {field: 0 for _, field in _COUNTER_FIELDS}


def _add(target: dict[str, int], doc: dict[str, Any]) -> None:
    for event_type, field in _COUNTER_FIELDS:
        target[field] += int(doc.get(event_type) or 0)


def partner_stats(
    partner_id: str,
    from_value: str | None = None,
    to_value: str | None = None,
) -> dict[str, Any]:
    """Impressions, clicks, CTR, leads and top products/campaigns of one partner."""
    start, end = date_range(from_value, to_value)
    docs = get_store().read(partner_id, start, end)

    totals = _empty()
    products: dict[str, dict[str, Any]] = {}
    product_campaigns: dict[str, set[str]] = defaultdict(set)
    campaigns: dict[str, dict[str, Any]] = {}

    for doc in docs:
        _add(totals, doc)
        product_id = str(doc.get("product_id") or "")
        campaign = doc.get("campaign") or None

        product = products.setdefault(product_id, {**_empty(), "product_id": product_id})
        _add(product, doc)
        if campaign:
            product_campaigns[product_id].add(campaign)

        key = campaign or "none"
        campaign_row = campaigns.setdefault(key, {**_empty(), "campaign": campaign})
        _add(campaign_row, doc)

    product_rows = []
    for product_id, row in products.items():
        names = product_campaigns.get(product_id, set())
        row = {
            **row,
            "campaign": next(iter(names)) if len(names) == 1 else ("mixed" if names else None),
        }
        row["ctr"] = _ctr(row["clicks"], row["impressions"])
        row["leads"] = row["add_to_cart"] + row["checkout"]
        product_rows.append(row)
    product_rows.sort(key=lambda row: (-row["impressions"], -row["clicks"], row["product_id"]))

    campaign_rows = []
    for row in campaigns.values():
        row["ctr"] = _ctr(row["clicks"], row["impressions"])
        row["leads"] = row["add_to_cart"] + row["checkout"]
        campaign_rows.append(row)
    campaign_rows.sort(key=lambda row: (-row["impressions"], -row["clicks"], str(row["campaign"])))

    totals["ctr"] = _ctr(totals["clicks"], totals["impressions"])
    totals["leads"] = totals["add_to_cart"] + totals["checkout"]

    return {
        "partner_id": partner_id,
        "from": start,
        "to": end,
        "totals": totals,
        "products": product_rows,
        "campaigns": campaign_rows,
    }


CSV_COLUMNS = (
    "product_id",
    "campaign",
    "impressions",
    "clicks",
    "ctr",
    "add_to_cart",
    "checkout",
    "leads",
)


def partner_stats_csv(
    partner_id: str,
    from_value: str | None = None,
    to_value: str | None = None,
) -> str:
    """The same numbers as ``partner_stats``, one row per product, as CSV."""
    stats = partner_stats(partner_id, from_value, to_value)
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_COLUMNS, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for row in stats["products"]:
        writer.writerow({**row, "campaign": row.get("campaign") or ""})
    return buffer.getvalue()
