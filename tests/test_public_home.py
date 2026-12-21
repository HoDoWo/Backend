from fastapi.testclient import TestClient

import firebase_store
from index import app


client = TestClient(app)


def test_public_home_returns_live_catalogue_items_without_auth(monkeypatch):
    captured = {}
    items = [
        {
            "id": "part-1",
            "title": "Drain pump",
            "category": "washing machine",
            "brand": "Bosch",
            "model": "Series 4",
            "type": "part",
            "listing_kind": "part",
            "price": 24.9,
            "image_urls": [],
            "location": "private location",
            "owner_uid": "private-user-id",
        }
    ]

    def search(**kwargs):
        captured.update(kwargs)
        return {
            "items": items,
            "next_cursor": None,
            "total_count": 43,
            "brand_count": 12,
        }

    monkeypatch.setattr(firebase_store, "search_marketplace", search)

    response = client.get("/api/public/home")

    data = response.json()
    assert response.status_code == 200
    assert data["items"] == [
        {
            "id": "part-1",
            "title": "Drain pump",
            "category": "washing machine",
            "brand": "Bosch",
            "model": "Series 4",
            "type": "part",
            "listing_kind": "part",
            "price": 24.9,
            "image_urls": [],
        }
    ]
    assert data["counts"]["listings"] == 43
    assert data["counts"]["brands"] == 12
    # User count must be real (dynamically computed), never hardcoded.
    assert isinstance(data["counts"]["users"], int) and data["counts"]["users"] >= 1
    assert data["currency"] == "EUR"
    assert captured["item_type"] == "all"
    assert captured["limit"] == 4
    assert captured["include_counts"] is True


def test_public_home_surfaces_marketplace_unavailability(monkeypatch):
    def search(**kwargs):
        raise RuntimeError("Firestore is unavailable")

    monkeypatch.setattr(firebase_store, "search_marketplace", search)

    response = client.get("/api/public/home")

    assert response.status_code == 503
    assert response.json() == {"detail": "marketplace persistence is unavailable"}
