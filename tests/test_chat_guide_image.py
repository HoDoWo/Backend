"""The chat answer keeps the generated guide image (same picture as the Home cards)."""

from __future__ import annotations

import types
from typing import Any

import pytest

from endpoints import chat

GENERATED = "https://tempfile.example/kie/annotated-guide.png"
SIGNED_ORIGINAL = "https://storage.example/manuals/user-1/manual-1.jpg?signature=abc"


@pytest.fixture()
def photo(tmp_path):
    path = tmp_path / "photo.jpg"
    path.write_bytes(b"\xff\xd8original-photo")
    return str(path)


@pytest.fixture()
def fake_store(monkeypatch):
    saved: dict[str, Any] = {}

    def save_manual(uid: str, manual: dict[str, Any], image_bytes: bytes | None = None) -> str:
        saved["manual"] = dict(manual)
        saved["image_bytes"] = image_bytes
        return "manual-1"

    blob = types.SimpleNamespace(generate_signed_url=lambda **_kwargs: SIGNED_ORIGINAL)
    monkeypatch.setattr(chat.firebase_store, "save_manual", save_manual)
    monkeypatch.setattr(chat.firebase_store, "manual_image_blob", lambda uid, manual_id: blob)
    monkeypatch.setattr(chat.auth, "get_current_user", lambda request: {"uid": "user-1"})
    return saved


def _manual(image: str | None) -> dict[str, Any]:
    return {"is_manual": True, "reply": "Steps", "steps": [], "image": image}


def test_the_generated_guide_image_is_kept(fake_store, photo):
    result = chat._persist_generated_manual(object(), _manual(GENERATED), image_path=photo)

    assert result["image"] == GENERATED
    assert result["manual_id"] == "manual-1"
    assert fake_store["manual"]["image"] == GENERATED
    assert fake_store["image_bytes"] == b"\xff\xd8original-photo"


def test_the_inline_photo_is_replaced_by_its_signed_url(fake_store, photo):
    result = chat._persist_generated_manual(object(), _manual("data:image/jpeg;base64,AAAA"), image_path=photo)

    assert result["image"] == SIGNED_ORIGINAL


def test_without_any_picture_the_signed_photo_url_is_used(fake_store, photo):
    result = chat._persist_generated_manual(object(), _manual(None), image_path=photo)

    assert result["image"] == SIGNED_ORIGINAL
