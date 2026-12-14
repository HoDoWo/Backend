"""Off-peak electricity: when running appliances is cheapest (app-kotlin #16).

Two tariffs with time bands, by the user's country:

    ES  2.0TD (PVPC and most offers)  valle 00-08 and all weekend and national holidays;
                                      llano 08-10, 14-18, 22-24; punta 10-14, 18-22
    IT  ARERA bands                   F3 23-07 Mon-Sat and all Sunday and holidays;
                                      F2 07-08 and 19-23 Mon-Fri, 07-23 Saturday; F1 08-19 Mon-Fri

Bands become three levels the app shows: cheap, mid and peak. For Spain the real hourly
PVPC prices of Red Eléctrica (apidatos.ree.es, public, no key) are added when they can be
read, so the cheapest hours of the day can be found. Without them the bands alone are used.
"""

from __future__ import annotations

import datetime as dt
import json
import urllib.request
from typing import Any, Callable
from zoneinfo import ZoneInfo

import logging_config

logger = logging_config.get_logger(__name__)

CHEAP, MID, PEAK = "cheap", "mid", "peak"
COUNTRIES = ("ES", "IT")
HOURS_AHEAD = 24
WINDOW_HOURS = 3
REE_TIMEOUT_S = 4.0
REE_URL = (
    "https://apidatos.ree.es/es/datos/mercados/precios-mercados-tiempo-real"
    "?start_date={start}T00:00&end_date={end}T23:59&time_trunc=hour"
)

TARIFFS = {
    "ES": {"tariff": "2.0TD", "timezone": "Europe/Madrid"},
    "IT": {"tariff": "F1-F2-F3", "timezone": "Europe/Rome"},
}

# Appliances worth moving to cheap hours, with how long a typical cycle lasts.
APPLIANCES = (("washer", 2), ("dishwasher", 2), ("dryer", 1), ("oven", 1))

# Spain: national holidays on a fixed date count as valle all day in 2.0TD.
ES_HOLIDAYS = {(1, 1), (1, 6), (5, 1), (8, 15), (10, 12), (11, 1), (12, 6), (12, 8), (12, 25)}
IT_HOLIDAYS = {(1, 1), (1, 6), (4, 25), (5, 1), (6, 2), (8, 15), (11, 1), (12, 8), (12, 25), (12, 26)}


def easter(year: int) -> dt.date:
    """Gregorian Easter Sunday (anonymous algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7  # noqa: E741 - the algorithm's name
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return dt.date(year, month, day)


def is_holiday(country: str, day: dt.date) -> bool:
    if country == "ES":
        return (day.month, day.day) in ES_HOLIDAYS
    return (day.month, day.day) in IT_HOLIDAYS or day == easter(day.year) + dt.timedelta(days=1)


def band(country: str, moment: dt.datetime) -> tuple[str, str]:
    """(band name, level) of the hour that contains [moment], in the country's local time."""
    hour, weekday = moment.hour, moment.weekday()
    holiday = is_holiday(country, moment.date())
    if country == "ES":
        if weekday >= 5 or holiday or hour < 8:
            return "valle", CHEAP
        if 10 <= hour < 14 or 18 <= hour < 22:
            return "punta", PEAK
        return "llano", MID
    if weekday == 6 or holiday or hour >= 23 or hour < 7:
        return "F3", CHEAP
    if weekday == 5 or hour < 8 or hour >= 19:
        return "F2", MID
    return "F1", PEAK


def _hours(start: dt.datetime, count: int) -> list[dt.datetime]:
    """[count] whole local hours from the one containing [start] (DST-safe: steps in UTC)."""
    first = start.replace(minute=0, second=0, microsecond=0)
    zone = start.tzinfo
    utc = first.astimezone(dt.timezone.utc)
    return [(utc + dt.timedelta(hours=index)).astimezone(zone) for index in range(count)]


def schedule(country: str, now: dt.datetime) -> list[dict[str, Any]]:
    """The next 24 hours as segments of the same band: [{from, to, band, level}]."""
    segments: list[dict[str, Any]] = []
    for hour in _hours(now, HOURS_AHEAD):
        name, level = band(country, hour)
        end = (hour.astimezone(dt.timezone.utc) + dt.timedelta(hours=1)).astimezone(hour.tzinfo)
        if segments and segments[-1]["band"] == name:
            segments[-1]["to"] = end
        else:
            segments.append({"from": hour, "to": end, "band": name, "level": level})
    return segments


# ---------- real prices (Spain) ----------


def _fetch_json(url: str) -> Any:
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "HoDoWo"})
    with urllib.request.urlopen(request, timeout=REE_TIMEOUT_S) as response:  # noqa: S310 - fixed https URL
        return json.loads(response.read().decode("utf-8"))


def parse_ree_prices(body: Any, zone: ZoneInfo) -> dict[dt.datetime, float]:
    """Hourly PVPC prices in €/kWh from a REE apidatos answer, keyed by the local hour."""
    prices: dict[dt.datetime, float] = {}
    for indicator in (body or {}).get("included") or []:
        attributes = indicator.get("attributes") or {}
        if "PVPC" not in str(attributes.get("title", "")).upper():
            continue
        for value in attributes.get("values") or []:
            try:
                moment = dt.datetime.fromisoformat(str(value["datetime"])).astimezone(zone)
                price = float(value["value"]) / 1000  # €/MWh -> €/kWh
            except (KeyError, TypeError, ValueError):
                continue
            prices[moment.replace(minute=0, second=0, microsecond=0)] = round(price, 5)
    return prices


# Today's prices per local day, with when they were read (see ree_prices).
_price_cache: dict[str, dict[str, Any]] = {}
# REE publishes tomorrow's PVPC prices around 20:15; from then on they are asked again
# until they arrive, at most every RETRY_TOMORROW_S, so REE is not called on every request.
TOMORROW_PUBLISHED = dt.time(20, 30)
RETRY_TOMORROW_S = 15 * 60


def _has_tomorrow(prices: dict[dt.datetime, float], today: dt.date) -> bool:
    return any(moment.date() > today for moment in prices)


def ree_prices(today: dt.date, zone: ZoneInfo, fetch: Callable[[str], Any] = _fetch_json,
               now: dt.datetime | None = None) -> dict[dt.datetime, float]:
    """Today's and (after ~20:30) tomorrow's prices; {} when REE cannot be read.

    Read once a day; after 20:30 they are read again (at most every 15 minutes) until
    tomorrow's prices are there, so the evening's "next cheap window" after midnight uses
    real prices and not only the tariff bands.
    """
    key = today.isoformat()
    now = now or dt.datetime.now(zone)
    cached = _price_cache.get(key)
    if cached:
        complete = _has_tomorrow(cached["prices"], today)
        too_soon = (now - cached["read_at"]).total_seconds() < RETRY_TOMORROW_S
        if complete or now.timetz().replace(tzinfo=None) < TOMORROW_PUBLISHED or too_soon:
            return cached["prices"]
    url = REE_URL.format(start=today.isoformat(), end=(today + dt.timedelta(days=1)).isoformat())
    try:
        prices = parse_ree_prices(fetch(url), zone)
    except Exception as exc:  # noqa: BLE001 - any failure only means "use the bands"
        logger.warning("REE prices unavailable: %s", exc)
        return cached["prices"] if cached else {}
    if not prices:
        return cached["prices"] if cached else {}
    _price_cache.clear()
    _price_cache[key] = {"prices": prices, "read_at": now}
    return prices


# ---------- advice ----------


def cheapest_window(hours: list[dt.datetime], prices: dict[dt.datetime, float]) -> dict[str, Any] | None:
    """The [WINDOW_HOURS] consecutive hours with the lowest average price, among [hours]."""
    best = None
    for index in range(len(hours) - WINDOW_HOURS + 1):
        block = hours[index:index + WINDOW_HOURS]
        if any(hour not in prices for hour in block):
            continue
        average = sum(prices[hour] for hour in block) / WINDOW_HOURS
        if best is None or average < best[0]:
            best = (average, block[0], block[-1])
    if best is None:
        return None
    end = (best[2].astimezone(dt.timezone.utc) + dt.timedelta(hours=1)).astimezone(best[2].tzinfo)
    return {"from": best[1], "to": end, "avg_eur_kwh": round(best[0], 4)}


_REE = object()


def off_peak(country: str, now: dt.datetime, fetch: Any = _REE) -> dict[str, Any]:
    """Everything the Home card shows. [now] must be timezone-aware; [fetch] None skips the prices."""
    if fetch is _REE:
        fetch = _fetch_json
    country = country if country in COUNTRIES else "ES"
    zone = ZoneInfo(TARIFFS[country]["timezone"])
    local = now.astimezone(zone)
    segments = schedule(country, local)
    current = segments[0]
    next_cheap = next((segment for segment in segments if segment["level"] == CHEAP), None)

    prices: dict[dt.datetime, float] = {}
    if country == "ES" and fetch is not None:
        prices = ree_prices(local.date(), zone, fetch, now=local)
    hours = _hours(local, HOURS_AHEAD)
    window = cheapest_window(hours, prices) if prices else None
    if window is None and next_cheap is not None:
        window = {"from": next_cheap["from"], "to": next_cheap["to"], "avg_eur_kwh": None}
    start = window["from"] if window else local
    # Now is fine when it is already cheap and no cheaper window is known.
    if current["level"] == CHEAP and (window is None or window["avg_eur_kwh"] is None):
        start = local

    def iso(moment: dt.datetime) -> str:
        return moment.isoformat(timespec="minutes")

    return {
        "country": country,
        "tariff": TARIFFS[country]["tariff"],
        "timezone": TARIFFS[country]["timezone"],
        "source": "ree" if prices else "schedule",
        "now": {"band": current["band"], "level": current["level"], "until": iso(current["to"])},
        "next_cheap": None if current["level"] == CHEAP or next_cheap is None
        else {"from": iso(next_cheap["from"]), "to": iso(next_cheap["to"])},
        "schedule": [
            {"from": iso(s["from"]), "to": iso(s["to"]), "band": s["band"], "level": s["level"]} for s in segments
        ],
        "prices": [
            {"at": iso(hour), "eur_kwh": prices[hour], "level": band(country, hour)[1]}
            for hour in hours if hour in prices
        ],
        "cheapest_window": None if window is None else {
            "from": iso(window["from"]), "to": iso(window["to"]), "avg_eur_kwh": window["avg_eur_kwh"],
        },
        "tips": [{"appliance": appliance, "start_at": iso(start), "hours": length} for appliance, length in APPLIANCES],
    }
