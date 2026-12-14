"""Off-peak electricity (app-kotlin #16): bands, holidays, REE prices, advice."""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

import off_peak
from index import app
from jwt_helpers import bearer, make_token

MADRID = ZoneInfo("Europe/Madrid")
ROME = ZoneInfo("Europe/Rome")
client = TestClient(app, headers=bearer(make_token()))


def at(year, month, day, hour, zone=MADRID, minute=0):
    return dt.datetime(year, month, day, hour, minute, tzinfo=zone)


@pytest.fixture(autouse=True)
def no_cache():
    off_peak._price_cache.clear()
    yield
    off_peak._price_cache.clear()


# ---------- bands ----------


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (at(2026, 12, 9, 3), ("valle", "cheap")),    # Wednesday night
        (at(2026, 12, 9, 9), ("llano", "mid")),
        (at(2026, 12, 9, 11), ("punta", "peak")),
        (at(2026, 12, 9, 15), ("llano", "mid")),
        (at(2026, 12, 9, 19), ("punta", "peak")),
        (at(2026, 12, 9, 23), ("llano", "mid")),
        (at(2026, 12, 12, 19), ("valle", "cheap")),  # Saturday
        (at(2026, 12, 8, 11), ("valle", "cheap")),   # 8 December, national holiday
    ],
)
def test_spanish_2_0td_bands(moment, expected):
    assert off_peak.band("ES", moment) == expected


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (at(2026, 12, 9, 10, ROME), ("F1", "peak")),
        (at(2026, 12, 9, 7, ROME), ("F2", "mid")),
        (at(2026, 12, 9, 20, ROME), ("F2", "mid")),
        (at(2026, 12, 9, 23, ROME), ("F3", "cheap")),
        (at(2026, 12, 12, 12, ROME), ("F2", "mid")),   # Saturday daytime
        (at(2026, 12, 13, 12, ROME), ("F3", "cheap")),  # Sunday
        (at(2027, 3, 29, 12, ROME), ("F3", "cheap")),   # Easter Monday 2027
    ],
)
def test_italian_bands(moment, expected):
    assert off_peak.band("IT", moment) == expected


def test_easter():
    assert off_peak.easter(2026) == dt.date(2026, 4, 5)
    assert off_peak.easter(2027) == dt.date(2027, 3, 28)


def test_the_schedule_joins_hours_of_the_same_band():
    segments = off_peak.schedule("ES", at(2026, 12, 9, 7, minute=30))

    assert [(s["from"].hour, s["band"]) for s in segments[:4]] == [(7, "valle"), (8, "llano"), (10, "punta"), (14, "llano")]
    assert segments[0]["to"] == at(2026, 12, 9, 8)
    total = sum((s["to"].astimezone(dt.timezone.utc) - s["from"].astimezone(dt.timezone.utc)).total_seconds() for s in segments)
    assert total == 24 * 3600


def test_the_schedule_survives_the_clock_change():
    # 25 October 2026: 03:00 goes back to 02:00 in Madrid; 24 real hours are still listed.
    segments = off_peak.schedule("ES", at(2026, 10, 24, 12))
    total = sum((s["to"].astimezone(dt.timezone.utc) - s["from"].astimezone(dt.timezone.utc)).total_seconds() for s in segments)
    assert total == 24 * 3600


# ---------- prices ----------


def ree_body(day: dt.date, prices_mwh: list[float]):
    values = [
        {"value": price, "datetime": f"{day.isoformat()}T{hour:02d}:00:00.000+01:00"}
        for hour, price in enumerate(prices_mwh)
    ]
    return {"included": [
        {"attributes": {"title": "Mercado spot", "values": [{"value": 1, "datetime": values[0]["datetime"]}]}},
        {"attributes": {"title": "PVPC", "values": values}},
    ]}


def test_ree_prices_are_read_in_euro_per_kwh():
    prices = off_peak.parse_ree_prices(ree_body(dt.date(2026, 12, 9), [120.0, 95.5]), MADRID)

    assert prices == {at(2026, 12, 9, 0): 0.12, at(2026, 12, 9, 1): 0.0955}


def test_the_cheapest_three_hours_come_from_the_prices():
    day = dt.date(2026, 12, 9)
    mwh = [150.0] * 24
    mwh[14:17] = [60.0, 50.0, 70.0]
    result = off_peak.off_peak("ES", at(2026, 12, 9, 9), fetch=lambda url: ree_body(day, mwh))

    assert result["source"] == "ree"
    assert result["cheapest_window"] == {"from": "2026-12-09T14:00+01:00", "to": "2026-12-09T17:00+01:00",
                                         "avg_eur_kwh": 0.06}
    assert all(tip["start_at"] == "2026-12-09T14:00+01:00" for tip in result["tips"])
    assert result["prices"][0] == {"at": "2026-12-09T09:00+01:00", "eur_kwh": 0.15, "level": "mid"}


def test_without_ree_the_bands_are_used():
    def broken(url):
        raise OSError("offline")

    result = off_peak.off_peak("ES", at(2026, 12, 9, 11), fetch=broken)

    assert result["source"] == "schedule" and result["prices"] == []
    assert result["now"] == {"band": "punta", "level": "peak", "until": "2026-12-09T14:00+01:00"}
    assert result["next_cheap"] == {"from": "2026-12-10T00:00+01:00", "to": "2026-12-10T08:00+01:00"}
    assert result["cheapest_window"]["from"] == "2026-12-10T00:00+01:00"
    assert {tip["appliance"] for tip in result["tips"]} == {"washer", "dishwasher", "dryer", "oven"}


def test_when_it_is_already_cheap_the_appliances_can_start_now():
    result = off_peak.off_peak("ES", at(2026, 12, 12, 16, minute=20), fetch=None)

    assert result["now"]["level"] == "cheap"
    assert result["next_cheap"] is None
    assert result["tips"][0]["start_at"] == "2026-12-12T16:20+01:00"


def test_italy_uses_the_bands_and_rome_time():
    result = off_peak.off_peak("IT", at(2026, 12, 9, 10, ROME))

    assert result["tariff"] == "F1-F2-F3" and result["timezone"] == "Europe/Rome"
    assert result["now"]["band"] == "F1" and result["source"] == "schedule"
    assert result["next_cheap"]["from"] == "2026-12-09T23:00+01:00"


def test_prices_are_fetched_once_a_day():
    calls = []
    day = dt.date(2026, 12, 9)

    def fetch(url):
        calls.append(url)
        return ree_body(day, [100.0] * 24)

    off_peak.off_peak("ES", at(2026, 12, 9, 9), fetch=fetch)
    off_peak.off_peak("ES", at(2026, 12, 9, 10), fetch=fetch)

    assert len(calls) == 1
    assert "start_date=2026-12-09T00:00" in calls[0]


def test_tomorrows_prices_are_read_again_in_the_evening():
    today, tomorrow = dt.date(2026, 12, 9), dt.date(2026, 12, 10)
    calls = []
    published = {"tomorrow": False}

    def fetch(url):
        calls.append(url)
        body = ree_body(today, [100.0] * 24)
        if published["tomorrow"]:
            body["included"][1]["attributes"]["values"] += ree_body(tomorrow, [40.0] * 24)["included"][1][
                "attributes"]["values"]
        return body

    off_peak.off_peak("ES", at(2026, 12, 9, 9), fetch=fetch)       # morning: today only
    off_peak.off_peak("ES", at(2026, 12, 9, 20, minute=10), fetch=fetch)
    assert len(calls) == 1                                           # before 20:30: cached

    off_peak.off_peak("ES", at(2026, 12, 9, 20, minute=31), fetch=fetch)
    assert len(calls) == 2                                           # not published yet
    off_peak.off_peak("ES", at(2026, 12, 9, 20, minute=40), fetch=fetch)
    assert len(calls) == 2                                           # waits 15 minutes

    published["tomorrow"] = True
    result = off_peak.off_peak("ES", at(2026, 12, 9, 20, minute=47), fetch=fetch)
    assert len(calls) == 3
    assert result["cheapest_window"]["avg_eur_kwh"] == 0.04          # tomorrow night, real prices
    off_peak.off_peak("ES", at(2026, 12, 9, 23), fetch=fetch)
    assert len(calls) == 3                                           # complete: no more calls


def test_a_failed_evening_read_keeps_todays_prices():
    today = dt.date(2026, 12, 9)
    answers = [ree_body(today, [100.0] * 24)]

    def fetch(url):
        if answers:
            return answers.pop()
        raise OSError("REE down")

    off_peak.off_peak("ES", at(2026, 12, 9, 9), fetch=fetch)
    result = off_peak.off_peak("ES", at(2026, 12, 9, 21), fetch=fetch)

    assert result["source"] == "ree"
    assert result["prices"][0]["eur_kwh"] == 0.1


# ---------- endpoint ----------


def test_endpoint(monkeypatch):
    monkeypatch.setattr(off_peak, "_fetch_json", lambda url: (_ for _ in ()).throw(OSError("offline")))

    body = client.get("/api/energy/off-peak", params={"country": "it"}).json()

    assert body["country"] == "IT" and body["now"]["level"] in {"cheap", "mid", "peak"}
    assert len(body["tips"]) == 4


def test_an_unknown_country_uses_spain():
    assert off_peak.off_peak("FR", at(2026, 12, 9, 11), fetch=None)["country"] == "ES"


def test_the_endpoint_needs_a_token():
    assert TestClient(app).get("/api/energy/off-peak").status_code == 401
