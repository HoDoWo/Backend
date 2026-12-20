"""Appliance efficiency (#22): lookup, best class in category and running cost."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import appliance_efficiency
from index import app
from jwt_helpers import bearer, make_token

API = "/api/appliances/efficiency"
user = TestClient(app, headers=bearer(make_token(sub="user-1")))

DOCS = [
    {
        "brand": "Aurora", "model": "AW-107", "category": "washing machine",
        "energy_class": "B", "annual_kwh": 120.0, "water_l": 9000, "noise_db": 74,
        "source": "EU energy label",
    },
    {
        "brand": "Aurora", "model": "AW-114", "category": "washing machine",
        "energy_class": "A", "annual_kwh": 90.0, "water_l": 8500, "noise_db": 72,
        "source": "EU energy label",
    },
    {
        "brand": "Kelvo", "model": "KW-128", "category": "washing machine",
        "energy_class": "A+++", "annual_kwh": 80.0, "water_l": 8000, "noise_db": 70,
        "source": "EU energy label",
    },
]


class FakeEfficiencyStore:
    def __init__(self, docs=None):
        self.docs = list(DOCS if docs is None else docs)

    def get(self, brand, model):
        for doc in self.docs:
            if doc["brand"].lower() == brand.lower() and doc["model"].lower() == model.lower():
                return dict(doc)
        return None

    def list_category(self, category):
        return [doc for doc in self.docs if doc.get("category") == category]


@pytest.fixture
def store(monkeypatch):
    fake = FakeEfficiencyStore()
    monkeypatch.setattr(appliance_efficiency, "get_store", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def no_price_env(monkeypatch):
    monkeypatch.delenv("ENERGY_PRICE_EUR_PER_KWH", raising=False)


def test_a_known_model_returns_its_label_and_cost(store):
    response = user.get(API, params={"brand": "Aurora", "model": "AW-107", "price_per_kwh": 0.2})

    assert response.status_code == 200
    body = response.json()
    assert body["found"] is True
    assert body["energy_class"] == "B"
    assert body["annual_kwh"] == 120.0
    assert body["water_l"] == 9000
    assert body["noise_db"] == 74
    # 120 kWh * 0.20 €/kWh
    assert body["estimated_yearly_cost"] == 24.0
    assert body["price_per_kwh"] == 0.2
    assert body["currency"] == "EUR"


def test_the_best_class_of_the_category_is_reported(store):
    body = user.get(API, params={"brand": "Aurora", "model": "AW-107"}).json()
    assert body["best_class"] == "A+++"


def test_brand_and_model_are_matched_without_case(store):
    body = user.get(API, params={"brand": "aurora", "model": "aw-107"}).json()
    assert body["found"] is True


def test_an_unknown_model_has_no_invented_numbers(store):
    body = user.get(API, params={"brand": "Aurora", "model": "AW-999"}).json()

    assert body == {
        "found": False,
        "brand": "Aurora",
        "model": "AW-999",
        "category": None,
        "best_class": None,
        "price_per_kwh": 0.15,
        "currency": "EUR",
    }


def test_the_price_can_come_from_the_environment(store, monkeypatch):
    monkeypatch.setenv("ENERGY_PRICE_EUR_PER_KWH", "0.3")

    body = user.get(API, params={"brand": "Aurora", "model": "AW-107"}).json()

    assert body["price_per_kwh"] == 0.3
    assert body["estimated_yearly_cost"] == 36.0


def test_the_cost_is_rounded_to_cents(store):
    body = user.get(
        API, params={"brand": "Aurora", "model": "AW-114", "price_per_kwh": 0.1733}
    ).json()
    assert body["estimated_yearly_cost"] == 15.6


def test_a_model_without_annual_consumption_has_no_cost(store):
    store.docs = [{
        "brand": "Aurora", "model": "AW-200", "category": "washing machine",
        "energy_class": "A", "annual_kwh": None, "water_l": None, "noise_db": None,
        "source": "EU energy label",
    }]

    body = user.get(API, params={"brand": "Aurora", "model": "AW-200"}).json()

    assert body["found"] is True
    assert body["estimated_yearly_cost"] is None


def test_the_best_class_includes_the_model_itself(store):
    store.docs = [{
        "brand": "Aurora", "model": "AW-300", "category": "oven",
        "energy_class": "A", "annual_kwh": 50.0, "water_l": None, "noise_db": None,
        "source": "EU energy label",
    }]

    body = user.get(API, params={"brand": "Aurora", "model": "AW-300", "category": "oven"}).json()

    assert body["found"] is True
    assert body["best_class"] == "A"


def test_missing_brand_or_model_is_refused(store):
    assert user.get(API, params={"model": "AW-107"}).status_code == 422
    assert user.get(API, params={"brand": "Aurora"}).status_code == 422


def test_a_negative_price_is_refused(store):
    assert user.get(API, params={"brand": "Aurora", "model": "AW-107", "price_per_kwh": -1}).status_code == 422


def test_efficiency_needs_a_signed_in_user(store):
    assert TestClient(app).get(API, params={"brand": "Aurora", "model": "AW-107"}).status_code == 401


# ---------- seed import ----------

import pathlib  # noqa: E402

import catalogue_import  # noqa: E402
import efficiency_import  # noqa: E402

SEED = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "seed" / "appliance_efficiency.csv"


class FakeCatalogue:
    """In-memory stand-in for catalogue_import.FirestoreCatalogue."""

    def __init__(self):
        self.collections: dict[str, dict] = {}

    def read(self, collection):
        return dict(self.collections.get(collection, {}))

    def write(self, collection, documents):
        self.collections.setdefault(collection, {}).update(documents)


def test_the_seed_covers_every_seeded_model():
    catalogue = FakeCatalogue()
    report = efficiency_import.import_file(catalogue, SEED)

    assert report.rejected == []
    assert len(report.new) == 60
    assert len(catalogue.collections[appliance_efficiency.COLLECTION]) == 60


def test_importing_twice_changes_nothing():
    catalogue = FakeCatalogue()
    efficiency_import.import_file(catalogue, SEED)

    second = efficiency_import.import_file(catalogue, SEED)

    assert second.new == [] and second.updated == {}
    assert second.unchanged == 60


def test_a_dry_run_writes_nothing():
    catalogue = FakeCatalogue()

    report = efficiency_import.import_file(catalogue, SEED, dry_run=True)

    assert len(report.new) == 60
    assert catalogue.collections == {}


def test_a_row_without_a_real_label_is_rejected():
    catalogue = FakeCatalogue()
    rows = [
        (2, {"brand": "Aurora", "model": "AW-1", "category": "washing machine", "energy_class": "Z", "annual_kwh": "90"}),
        (3, {"brand": "Aurora", "model": "AW-2", "category": "washing machine", "energy_class": "A", "annual_kwh": ""}),
    ]

    report = efficiency_import.import_rows(catalogue, rows)

    assert len(report.rejected) == 2
    assert catalogue.collections == {}


def test_an_imported_label_is_read_back_by_the_lookup(store):
    catalogue = FakeCatalogue()
    efficiency_import.import_file(catalogue, SEED)
    store.docs = list(catalogue.collections[appliance_efficiency.COLLECTION].values())

    body = user.get(API, params={"brand": "Nordwind", "model": "NW-149"}).json()

    assert body["found"] is True
    assert body["energy_class"] == "C"
    assert body["best_class"] == "A+++"
