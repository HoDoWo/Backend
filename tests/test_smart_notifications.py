"""Targeted notifications for the phone: tip, energy advice, parcels, payouts, sponsored."""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import cart_service
import checkout_service
import conversations_service
import firebase_store
import notification_texts as texts
import partner_products
import pytest
import smart_notifications as smart
from fastapi.testclient import TestClient
from index import app
from jwt_helpers import bearer, make_token

MADRID = ZoneInfo("Europe/Madrid")
DAY = dt.date(2026, 12, 14)
WASHER = {"id": "a1", "name": "Lavatrice Bosch", "brand": "Bosch", "model": "WAN28201GB", "createdAt": 2}
FRIDGE = {"id": "a2", "name": "Samsung fridge", "brand": "Samsung", "category": "", "createdAt": 1}
client = TestClient(app, headers={**bearer(make_token(sub="laia")), "Accept-Language": "it"})


def at(hour, minute=0):
    return dt.datetime(2026, 12, 14, hour, minute, tzinfo=MADRID)


# ---------- appliances ----------


def test_categories_come_from_name_category_or_subtitle_in_any_language():
    appliances = [WASHER, FRIDGE, {"name": "Forno", "createdAt": 3}, {"name": "Lavadora LG", "createdAt": 0},
                  {"name": "Something else", "createdAt": 5}]

    assert smart.appliance_categories(appliances) == ["oven", "washing machine", "refrigerator"]
    assert smart.category_of("", None) is None


def test_searches_are_cleaned():
    assert smart.clean_searches(["  pump ", "", "Pump", "x" * 100, "a", "b", "c", "d"]) == [
        "pump", "x" * 60, "a", "b", "c"]
    assert smart.clean_searches(None) == []


# ---------- tip ----------


def test_the_tip_is_about_the_users_appliances_and_changes_daily():
    first = smart.tip_item(["washing machine", "oven"], "it", DAY)
    second = smart.tip_item(["washing machine", "oven"], "it", DAY + dt.timedelta(days=1))

    assert {first["category"], second["category"]} == {"washing machine", "oven"}
    assert first["title"] in ("Lavatrice · consiglio", "Forno · consiglio")
    assert first["body"] in [tip["it"] for tip in texts.TIPS[first["category"]]]
    assert first["id"] == "tip:2026-12-14" and first["unread"] is False


def test_without_appliances_the_tip_is_general():
    item = smart.tip_item([], "es", DAY)

    assert item["category"] is None
    assert item["title"] == "El consejo de hoy"
    assert item["body"] in [tip["es"] for tip in texts.TIPS["general"]]


# ---------- energy ----------


def advice(level, until="2026-12-14T14:00", start="2026-12-14T23:00", price=0.091):
    return lambda country, now: {
        "country": country, "now": {"band": "punta", "level": level, "until": until},
        "cheapest_window": {"from": start, "to": "2026-12-15T02:00", "avg_eur_kwh": price},
        "tips": [{"appliance": "washer", "start_at": start, "hours": 2}],
    }


def test_expensive_hours_say_when_to_start_the_users_appliances():
    item = smart.energy_item("ES", ["washing machine", "dishwasher", "refrigerator"], "it", at(11), advice("peak"))

    assert item["title"] == "Aspetta le ore economiche"
    assert item["body"] == ("Ora costa tanto fino alle 14:00. Avvia lavatrice e lavastoviglie alle 23:00 "
                            "(0.091 €/kWh).")
    assert item["id"] == "energy:ES:2026-12-14" and item["level"] == "peak"


def test_cheap_hours_say_it_is_the_moment():
    item = smart.energy_item("IT", ["oven"], "en", at(23), advice("cheap", until="2026-12-15T08:00"))

    assert item["title"] == "Electricity is cheap now"
    assert item["body"] == "Good time for the oven: cheap until 08:00."


def test_without_shiftable_appliances_the_advice_names_the_usual_ones_and_has_no_price():
    item = smart.energy_item("ES", [], "ca", at(9), advice("mid", price=None))

    assert item["body"] == "Ara preu mitjà fins a les 14:00. Engega rentadora i rentaplats a les 23:00."


def test_the_energy_id_stays_the_same_all_day_so_the_phone_updates_it():
    morning = smart.energy_item("ES", [], "en", at(9), advice("mid"))
    evening = smart.energy_item("ES", [], "en", at(21), advice("peak"))

    assert morning["id"] == evening["id"] and morning["body"] != evening["body"]


# ---------- parcels and payouts ----------


def test_a_parcel_at_the_point_is_notified_to_the_buyer():
    orders = [
        {"order_id": "o1", "items": [{"title": "Pump"}], "pickup": {"kind": "point", "state": "ready"},
         "shipment": {"events": [{"at": 5}]}},
        {"order_id": "o2", "pickup": {"kind": "point", "state": "waiting"}},
        {"order_id": "o3", "pickup": {"kind": "local", "state": "ready"}},
        {"order_id": "o4"},
    ]

    items = smart.parcel_items(orders, "it")

    assert [item["id"] for item in items] == ["parcel:o1:ready"]
    assert items[0]["body"] == "Pump: mostra il QR o il codice nell'ordine."
    assert items[0]["target"] == {"type": "order", "id": "o1"} and items[0]["created_at"] == 5


def test_money_available_follows_the_payouts_rule():
    sales = [{"order_id": "s1", "subtotal_cents": 12000, "items": [{"title": "Fridge"}], "paid_at": 3},
             {"order_id": "s2", "subtotal_cents": 500}]

    items = smart.money_available_items(sales, "en", lambda sale: sale["order_id"] == "s1")

    assert [item["title"] for item in items] == ["Money available: €120.00"]
    assert items[0]["body"] == "Fridge was delivered: you can withdraw it in Payouts."
    assert items[0]["target"] == {"type": "payouts"}


# ---------- sponsored ----------


PUMP = {"id": "p1", "title": "Drain pump for Bosch WAN28201GB", "brand": "Bosch", "category": "washing machine",
        "price_cents": 2490, "partner_name": "EcoRicambi"}
COFFEE = {"id": "p2", "title": "Aurora espresso machine", "brand": "Aurora", "category": "coffee machine",
          "price_cents": 24900, "partner_name": "VoltaCasa"}
OVEN = {"id": "p3", "title": "Kelvo oven", "brand": "Kelvo", "category": "oven", "price_cents": 39900}


def test_sponsored_fits_the_users_appliance_first():
    product, reason, about = smart.pick_sponsored([COFFEE, PUMP, OVEN], [FRIDGE, WASHER], ["espresso"], 1)

    assert (product["id"], reason, about) == ("p1", "appliance", "washing machine")


def test_then_the_last_searches():
    product, reason, about = smart.pick_sponsored([PUMP, COFFEE], [FRIDGE], ["aurora espresso"], 1)

    assert (product["id"], reason, about) == ("p2", "search", "aurora espresso")


def test_else_a_different_product_each_day():
    first = smart.pick_sponsored([PUMP, COFFEE], [], ["vacuum cleaner"], 0)
    second = smart.pick_sponsored([PUMP, COFFEE], [], [], 1)

    assert first[1] == second[1] == "generic" and first[0]["id"] != second[0]["id"]
    assert smart.pick_sponsored([], [WASHER], [], 0) is None


def test_an_appliance_of_another_brand_does_not_match():
    lg = {"name": "LG washing machine", "brand": "LG", "createdAt": 1}

    assert smart.pick_sponsored([PUMP], [lg], [], 0)[1] == "generic"
    assert smart._matches_appliance(PUMP, {"name": "Washer", "brand": ""})


def test_the_sponsored_text_says_why():
    by_appliance = smart.sponsored_item([PUMP], [WASHER], [], "it", DAY)[0]
    by_search = smart.sponsored_item([COFFEE], [], ["espresso"], "en", DAY)[0]
    generic = smart.sponsored_item([OVEN], [], [], "es", DAY)[0]

    assert by_appliance["body"] == "Per il tuo elettrodomestico (lavatrice): Drain pump for Bosch WAN28201GB, €24.90"
    assert by_appliance["title"] == "Sponsorizzato" and by_appliance["reason"] == "appliance"
    assert by_search["body"] == "You searched “espresso”: Aurora espresso machine, €249.00"
    assert generic["body"] == "Kelvo oven de HoDoWo, €399.00"
    assert by_appliance["id"] == "sponsored:p1:2026-12-14"
    assert smart.sponsored_item([], [], [], "en", DAY) == []


# ---------- endpoint ----------


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(checkout_service, "now_ms", lambda: int(at(11).timestamp() * 1000))
    monkeypatch.setattr(cart_service, "get_cart", lambda uid: {"items": []})
    monkeypatch.setattr(conversations_service, "list_conversations", lambda uid: {"results": []})
    monkeypatch.setattr(checkout_service, "list_recent_sales", lambda uid, now: [])
    monkeypatch.setattr(checkout_service, "list_orders", lambda uid: [])
    monkeypatch.setattr(firebase_store, "list_user_appliances", lambda uid: [WASHER])
    monkeypatch.setattr(partner_products, "list_products", lambda user, **kw: {"items": [
        {**COFFEE, "sponsored": True}, {**PUMP, "sponsored": True}]})
    import off_peak
    monkeypatch.setattr(off_peak, "off_peak", advice("peak"))


def test_the_phone_gets_tip_energy_and_a_fitting_sponsored_product(quiet):
    body = client.get("/api/notifications", params={"country": "es", "q": ["espresso"]}).json()

    kinds = [item["kind"] for item in body["items"]]
    assert kinds == ["tip", "energy", "sponsored"]
    assert body["unread"] == 0
    assert body["items"][0]["title"] == "Lavatrice · consiglio"
    assert body["items"][1]["body"].startswith("Ora costa tanto fino alle 14:00. Avvia lavatrice alle 23:00")
    assert body["items"][2]["reason"] == "appliance"


def test_without_a_country_the_bell_has_no_tip_or_energy(quiet):
    kinds = [item["kind"] for item in client.get("/api/notifications").json()["items"]]

    assert kinds == ["sponsored"]


def test_failing_appliances_or_energy_do_not_hide_the_rest(quiet, monkeypatch):
    import off_peak

    def broken(*args, **kwargs):
        raise RuntimeError("down")

    monkeypatch.setattr(firebase_store, "list_user_appliances", broken)
    monkeypatch.setattr(off_peak, "off_peak", broken)

    body = client.get("/api/notifications", params={"country": "IT", "q": ["espresso"]}).json()

    assert [item["kind"] for item in body["items"]] == ["tip", "sponsored"]
    assert body["items"][1]["reason"] == "search"
