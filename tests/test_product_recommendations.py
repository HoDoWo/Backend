"""Marketplace product recommendations in the AI chat."""

from __future__ import annotations

import json
import types

import pytest
from fastapi.testclient import TestClient

import firebase_store
import langchain_setup
import product_recommendations as pr
from index import app
from jwt_helpers import bearer, make_token

PRODUCTS = [
    {
        "id": "p-bosch-big", "type": "new", "title": "Bosch Serie 6 dishwasher 60 cm",
        "description": "Family dishwasher with 14 place settings", "brand": "Bosch",
        "category": "dishwasher", "price": 899.0, "condition": "new", "partner_tier": 1,
        "seller_name": "NordHome", "partner_name": "NordHome", "listing_kind": "appliance",
        "image_urls": ["https://x.test/big.jpg"],
    },
    {
        "id": "p-siemens-small", "type": "new", "title": "Siemens iQ100 dishwasher",
        "description": "Compact dishwasher, 6 place settings", "brand": "Siemens",
        "category": "dishwasher", "price": 499.0, "condition": "new", "partner_tier": 1,
        "seller_name": "VoltaCasa", "partner_name": "VoltaCasa", "listing_kind": "appliance",
        "image_urls": ["https://x.test/siemens.jpg"],
    },
    {
        "id": "p-bosch-small", "type": "new", "title": "Bosch Serie 2 slim dishwasher 45 cm",
        "description": "Compact dishwasher for small kitchens", "brand": "Bosch",
        "category": "dishwasher", "price": 549.0, "condition": "new", "partner_tier": 1,
        "seller_name": "NordHome", "partner_name": "NordHome", "listing_kind": "appliance",
        "image_urls": ["https://x.test/small.jpg"],
    },
    {
        "id": "p-tier2-bosch-small", "type": "new", "title": "Bosch Serie 2 slim dishwasher 45 cm",
        "description": "Compact dishwasher for small kitchens", "brand": "Bosch",
        "category": "dishwasher", "price": 399.0, "condition": "new", "partner_tier": 2,
        "seller_name": "Tier2Partner", "partner_name": "Tier2Partner", "listing_kind": "appliance",
        "image_urls": ["https://x.test/tier2.jpg"],
    },
    {
        "id": "p-tier3-bosch-small", "type": "new", "title": "Bosch Serie 2 slim dishwasher 45 cm",
        "description": "Compact dishwasher for small kitchens", "brand": "Bosch",
        "category": "dishwasher", "price": 299.0, "condition": "new", "partner_tier": 3,
        "seller_name": "Tier3Partner", "partner_name": "Tier3Partner", "listing_kind": "appliance",
        "image_urls": ["https://x.test/tier3.jpg"],
    },
    {
        "id": "p-used-dishwasher", "type": "used", "title": "Beko dishwasher",
        "description": "Second-hand dishwasher, works well", "brand": "Beko",
        "category": "dishwasher", "price": 250.0, "condition": "used-good",
        "seller_name": "Anna", "partner_name": None, "listing_kind": "appliance",
        "image_urls": [],
    },
    {
        "id": "p-samsung-washer", "type": "new", "title": "Samsung washing machine 8 kg",
        "description": "Everyday washing machine", "brand": "Samsung",
        "category": "washing machine", "price": 399.0, "condition": "new", "partner_tier": 1,
        "seller_name": "NordHome", "partner_name": "NordHome", "listing_kind": "appliance",
        "image_urls": [],
    },
    {
        "id": "p-bosch-fridge", "type": "new", "title": "Bosch fridge",
        "description": "Tall refrigerator", "brand": "Bosch",
        "category": "refrigerator", "price": 699.0, "condition": "new", "partner_tier": 1,
        "seller_name": "NordHome", "partner_name": "NordHome", "listing_kind": "appliance",
        "image_urls": [],
    },
]


def fake_search(**kwargs):
    """In-memory /api/marketplace/search with the same filters as firebase_store."""
    items = []
    needle = "".join(ch for ch in str(kwargs.get("query") or "").lower() if ch.isalnum())
    for item in PRODUCTS:
        if kwargs.get("category") and pr.category_key(item["category"]) != pr.category_key(kwargs["category"]):
            continue
        if kwargs.get("brand") and item["brand"].lower() != str(kwargs["brand"]).lower():
            continue
        if kwargs.get("max_price") is not None and item["price"] > kwargs["max_price"]:
            continue
        if kwargs.get("min_price") is not None and item["price"] < kwargs["min_price"]:
            continue
        if kwargs.get("condition") == "new" and item["condition"] != "new":
            continue
        if kwargs.get("condition") == "used" and item["condition"] == "new":
            continue
        if needle:
            haystack = "".join(
                ch for ch in " ".join(
                    str(item.get(key) or "") for key in ("title", "brand", "category", "description")
                ).lower()
                if ch.isalnum()
            )
            if needle not in haystack:
                continue
        items.append(dict(item))
    return {"items": items, "next_cursor": None}


# ---------- intent and requirements ----------


@pytest.mark.parametrize(
    "message",
    [
        "i need a small bosch dishwasher",
        "Can you recommend a fridge under 600 euros?",
        "I'm looking for a new washing machine",
        "Which oven should I buy?",
        "vorrei una lavastoviglie piccola bosch",
        "necesito un lavavajillas pequeño",
        "necessito un rentaplats petit",
    ],
)
def test_shopping_requests_are_detected(message):
    assert pr.has_shopping_intent(message) is True


@pytest.mark.parametrize(
    "message",
    [
        "my dishwasher shows E18",
        "how do I fix my oven?",
        "I need help with my washing machine",
        "the drain pump is broken",
        "Hello",
        "Come imposto il timer del forno?",
    ],
)
def test_repairs_and_small_talk_are_not_shopping_requests(message):
    assert pr.has_shopping_intent(message) is False


def test_requirements_of_small_bosch_dishwasher():
    requirements = pr.extract_requirements("i need a small bosch dishwasher")

    assert requirements.category == "dishwasher"
    assert requirements.brand == "bosch"
    assert requirements.small is True
    assert requirements.max_price is None


def test_requirements_of_price_and_condition():
    requirements = pr.extract_requirements("I need a used dishwasher under 400 €")

    assert requirements.category == "dishwasher"
    assert requirements.max_price == 400.0
    assert requirements.condition == "used"


def test_requirements_with_target_price():
    requirements = pr.extract_requirements("recommend a dishwasher around 500 euros")

    assert requirements.target_price == 500.0
    assert requirements.max_price == 600.0


# ---------- recommending ----------


def test_small_bosch_dishwashers_are_recommended():
    products = pr.recommend("i need a small bosch dishwasher", searcher=fake_search)

    assert [product["id"] for product in products] == ["p-bosch-small"]


def test_tier_2_and_tier_3_products_are_not_recommended():
    products = pr.recommend("i need a small bosch dishwasher", searcher=fake_search)

    ids = {product["id"] for product in products}
    assert "p-tier2-bosch-small" not in ids
    assert "p-tier3-bosch-small" not in ids
    assert ids == {"p-bosch-small"}


def test_a_new_product_without_a_tier_defaults_to_tier_3_and_is_not_recommended():
    def searcher(**kwargs):
        return {
            "items": [
                {
                    "id": "p-no-tier", "type": "new", "title": "Bosch slim dishwasher",
                    "brand": "Bosch", "category": "dishwasher", "price": 400.0,
                    "condition": "new", "seller_name": "Partner", "partner_name": "Partner",
                    "listing_kind": "appliance",
                }
            ]
        }

    assert pr.recommend("i need a small bosch dishwasher", searcher=searcher) == []


def test_a_used_listing_without_a_tier_is_still_recommended():
    products = pr.recommend("recommend a used dishwasher under 300", searcher=fake_search)

    assert [product["id"] for product in products] == ["p-used-dishwasher"]


def test_results_keep_the_marketplace_shape():
    product = pr.recommend("i need a small bosch dishwasher", searcher=fake_search)[0]

    assert product["title"] == "Bosch Serie 2 slim dishwasher 45 cm"
    assert product["price"] == 549.0
    assert product["image_urls"] == ["https://x.test/small.jpg"]
    assert product["brand"] == "Bosch"


def test_price_and_condition_filter_the_recommendations():
    used = pr.recommend("recommend a used dishwasher under 300", searcher=fake_search)
    assert [product["id"] for product in used] == ["p-used-dishwasher"]

    cheap = pr.recommend("I need a dishwasher under 500", searcher=fake_search)
    assert {product["id"] for product in cheap} == {"p-siemens-small", "p-used-dishwasher"}
    assert all(product["price"] <= 500 for product in cheap)


def test_owned_appliance_supplies_the_brand_when_asking_for_the_same():
    appliances = [{"name": "Dishwasher", "brand": "Bosch", "category": "dishwasher", "createdAt": 10}]

    requirements = pr.extract_requirements("i need a small dishwasher like mine", appliances=appliances)
    products = pr.recommend("i need a small dishwasher like mine", appliances=appliances, searcher=fake_search)

    assert requirements.category == "dishwasher"
    assert requirements.brand == "bosch"
    assert [product["id"] for product in products] == ["p-bosch-small"]


def test_owned_appliance_supplies_the_category_of_a_generic_request():
    appliances = [{"name": "Dishwasher", "brand": "Bosch", "category": "dishwasher", "createdAt": 10}]

    products = pr.recommend("i need a new one", appliances=appliances, searcher=fake_search)

    assert products
    assert all(pr.category_key(product["category"]) == "dishwasher" for product in products)


def test_owned_brand_is_preferred_when_the_brand_is_open():
    appliances = [{"name": "Dishwasher", "brand": "Bosch", "category": "dishwasher", "createdAt": 10}]

    products = pr.recommend("i need a dishwasher", appliances=appliances, searcher=fake_search)

    assert products[0]["brand"] == "Bosch"


def test_owned_appliance_without_a_category_in_its_name_uses_subtitle():
    appliances = [{"name": "Bosch Serie 4", "subtitle": "Lavastoviglie 60 cm", "brand": "Bosch",
                   "createdAt": 10}]

    requirements = pr.extract_requirements("i need a new one", appliances=appliances)

    assert requirements.category == "dishwasher"


def test_no_recommendation_without_shopping_intent():
    calls = []

    def search(**kwargs):
        calls.append(kwargs)
        return fake_search(**kwargs)

    assert pr.recommend("my dishwasher shows E18", searcher=search) == []
    assert calls == []


def test_a_catalogue_without_matches_returns_no_products():
    def empty(**kwargs):
        return {"items": []}

    assert pr.recommend("i need a small bosch dishwasher", searcher=empty) == []


def test_sellers_with_other_categories_are_not_offered_for_the_wrong_request():
    def wrong(**kwargs):
        return {"items": [PRODUCTS[-1]]}

    assert pr.recommend("i need a dishwasher", searcher=wrong) == []


# ---------- attaching to the chat answer ----------


def test_plain_answers_are_left_untouched():
    answer = {"reply": "Hello", "image": None}

    assert pr.attach_to_response(answer, "hi") is answer


def test_shopping_answer_gets_the_recommended_products(monkeypatch):
    monkeypatch.setattr(firebase_store, "list_user_appliances", lambda uid, limit=20: [])
    answer = {"reply": "Here are some options", "image": None}

    result = pr.attach_to_response(
        answer, "i need a small bosch dishwasher", user_uid="user-1", searcher=fake_search
    )

    assert [p["id"] for p in result["recommended_products"]] == ["p-bosch-small"]
    assert {k: v for k, v in result.items() if k != "recommended_products"} == answer


def test_owned_appliances_are_read_from_the_user_profile(monkeypatch):
    seen = {}

    def appliances_for(uid, limit=20):
        seen["uid"], seen["limit"] = uid, limit
        return [{"name": "Dishwasher", "brand": "Bosch", "category": "dishwasher", "createdAt": 10}]

    monkeypatch.setattr(firebase_store, "list_user_appliances", appliances_for)
    answer = {"reply": "x", "image": None}

    result = pr.attach_to_response(
        answer, "i need a small dishwasher like mine", user_uid="user-1", searcher=fake_search
    )

    assert seen["uid"] == "user-1"
    assert [p["id"] for p in result["recommended_products"]] == ["p-bosch-small"]


def test_a_profile_failure_does_not_break_the_recommendation(monkeypatch):
    def broken(uid, limit=20):
        raise RuntimeError("Firestore down")

    monkeypatch.setattr(firebase_store, "list_user_appliances", broken)
    answer = {"reply": "x", "image": None}

    result = pr.attach_to_response(
        answer, "i need a small bosch dishwasher", user_uid="user-1", searcher=fake_search
    )

    assert [p["id"] for p in result["recommended_products"]] == ["p-bosch-small"]


def test_a_catalogue_failure_never_breaks_the_answer():
    def broken(**kwargs):
        raise RuntimeError("Firestore down")

    answer = {"reply": "x", "image": None}

    assert pr.attach_to_response(answer, "i need a small bosch dishwasher", searcher=broken) is answer


def test_an_answer_without_matches_is_left_untouched():
    def empty(**kwargs):
        return {"items": []}

    answer = {"reply": "x", "image": None}

    assert pr.attach_to_response(answer, "i need a small bosch dishwasher", searcher=empty) is answer


# ---------- the chat endpoints ----------


client = TestClient(app, headers=bearer(make_token(sub="user-1")))


class FakeAgent:
    def invoke(self, request):
        return {"messages": [type("Message", (), {"content": "Here are some options"})()]}


@pytest.fixture
def chat_dependencies(monkeypatch):
    monkeypatch.setattr(langchain_setup, "build_agent", lambda image_path, **_: FakeAgent())
    monkeypatch.setattr(langchain_setup, "ensure_image_overlay", lambda *args: None)
    monkeypatch.setattr(firebase_store, "search_marketplace", fake_search)
    seen = {}

    def appliances_for(uid, limit=20):
        seen["uid"] = uid
        return [{"name": "Dishwasher", "brand": "Bosch", "category": "dishwasher", "createdAt": 10}]

    monkeypatch.setattr(firebase_store, "list_user_appliances", appliances_for)
    return seen


def test_chat_endpoint_attaches_recommended_products(chat_dependencies):
    response = client.post("/api/chat", json={"message": "i need a small bosch dishwasher"})

    assert response.status_code == 200
    body = response.json()
    assert body["reply"] == "Here are some options"
    assert [p["id"] for p in body["recommended_products"]] == ["p-bosch-small"]
    assert chat_dependencies["uid"] == "user-1"


def test_chat_endpoint_keeps_plain_answers_unchanged(chat_dependencies):
    response = client.post("/api/chat", json={"message": "Hello"})

    assert response.status_code == 200
    assert response.json() == {"reply": "Here are some options", "image": None}


def test_chat_endpoint_survives_a_broken_catalogue(monkeypatch):
    monkeypatch.setattr(langchain_setup, "build_agent", lambda image_path, **_: FakeAgent())
    monkeypatch.setattr(langchain_setup, "ensure_image_overlay", lambda *args: None)
    monkeypatch.setattr(firebase_store, "search_marketplace", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("down")))
    monkeypatch.setattr(firebase_store, "list_user_appliances", lambda uid, limit=20: [])

    response = client.post("/api/chat", json={"message": "i need a small bosch dishwasher"})

    assert response.status_code == 200
    assert response.json() == {"reply": "Here are some options", "image": None}


def test_chat_stream_attaches_recommended_products(chat_dependencies, monkeypatch):
    class StreamAgent:
        async def astream_events(self, request, version):
            yield {
                "event": "on_chain_end",
                "data": {"output": {"messages": [types.SimpleNamespace(content="Here are some options")]}},
            }

    monkeypatch.setattr(langchain_setup, "build_agent", lambda image_path, **_: StreamAgent())

    with client.stream("POST", "/api/chat/stream", json={"message": "i need a small bosch dishwasher"}) as response:
        text = response.read().decode()

    payloads = [
        json.loads(line.removeprefix("data: "))
        for line in text.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    final = next(payload for payload in payloads if "reply" in payload)
    assert final["reply"] == "Here are some options"
    assert [p["id"] for p in final["recommended_products"]] == ["p-bosch-small"]
