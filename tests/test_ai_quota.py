"""Dynamic AI quota shared by the chat and ARCore endpoints."""

import time

import pytest
from fastapi.testclient import TestClient

import ai_quota
import ar_scan as scan_module
import config
from index import app
from jwt_helpers import bearer, make_token

client = TestClient(app)


class FakeAgent:
    def invoke(self, request):
        return {"messages": [type("Message", (), {"content": "ok"})()]}


@pytest.fixture(autouse=True)
def fake_ai(monkeypatch):
    monkeypatch.setattr("langchain_setup.build_agent", lambda image_path, **_: FakeAgent())
    monkeypatch.setattr("langchain_setup.ensure_image_overlay", lambda *args: None)

    def fake_scan(frame_path, language="en"):
        return scan_module.ArScan(device=None, controls=[])

    monkeypatch.setattr("ar_scan.scan_frame", fake_scan)


def _configure(monkeypatch, **values):
    for name, value in values.items():
        monkeypatch.setenv(name, str(value))
    config.get_settings.cache_clear()


def _chat(token=None):
    return client.post(
        "/api/chat",
        json={"message": "hi"},
        headers=bearer(token or make_token()),
    )


def _scan(token=None):
    return client.post(
        "/api/ar/scan",
        files={"image": ("frame.jpg", b"frame-bytes", "image/jpeg")},
        headers=bearer(token or make_token()),
    )


def _freeze(monkeypatch, start=1_000_000.0):
    clock = [start]
    monkeypatch.setattr(ai_quota, "_now", lambda: clock[0])
    return clock


# --- headers and rejection -------------------------------------------------


def test_chat_returns_the_quota_headers(monkeypatch):
    _configure(
        monkeypatch,
        AI_LIMIT_MAX_REQUESTS=2,
        AI_LIMIT_MIN_REQUESTS=1,
        AI_LIMIT_CAPACITY=2,
    )

    response = _chat()

    assert response.status_code == 200
    assert response.headers["x-ai-limit-scope"] == "chat"
    assert response.headers["x-ai-limit-limit"] == "2"
    assert response.headers["x-ai-limit-remaining"] == "1"
    assert response.headers["x-ai-limit-window"] == "600"
    assert int(response.headers["x-ai-limit-reset"]) > int(time.time())


def test_chat_is_blocked_with_a_json_body_and_retry_after(monkeypatch):
    _configure(
        monkeypatch,
        AI_LIMIT_MAX_REQUESTS=1,
        AI_LIMIT_MIN_REQUESTS=1,
        AI_LIMIT_CAPACITY=1,
    )
    token = make_token()

    assert _chat(token).status_code == 200
    blocked = client.post("/api/chat", json={"message": "again"}, headers=bearer(token))

    assert blocked.status_code == 429
    body = blocked.json()
    assert body["code"] == "ai_rate_limited"
    assert body["scope"] == "chat"
    assert body["remaining"] == 0
    assert body["retry_after_seconds"] > 0
    assert "detail" in body
    assert blocked.headers["retry-after"] == str(body["retry_after_seconds"])
    assert blocked.headers["x-ai-limit-remaining"] == "0"


# --- 10 minute refresh -----------------------------------------------------


def test_the_window_refreshes_after_ten_minutes(monkeypatch):
    clock = _freeze(monkeypatch)
    _configure(
        monkeypatch,
        AI_LIMIT_MAX_REQUESTS=1,
        AI_LIMIT_MIN_REQUESTS=1,
        AI_LIMIT_CAPACITY=1,
    )
    token = make_token()

    assert _chat(token).status_code == 200
    assert _chat(token).status_code == 429

    clock[0] += 600

    assert _chat(token).status_code == 200


def test_requests_do_not_expire_before_the_window_ends(monkeypatch):
    clock = _freeze(monkeypatch)
    _configure(
        monkeypatch,
        AI_LIMIT_MAX_REQUESTS=1,
        AI_LIMIT_MIN_REQUESTS=1,
        AI_LIMIT_CAPACITY=1,
    )
    token = make_token()

    assert _chat(token).status_code == 200
    clock[0] += 599

    assert _chat(token).status_code == 429


# --- dynamic limit ---------------------------------------------------------


def test_the_limit_shrinks_as_more_users_use_the_ai(monkeypatch):
    _freeze(monkeypatch)
    _configure(
        monkeypatch,
        AI_LIMIT_MAX_REQUESTS=10,
        AI_LIMIT_MIN_REQUESTS=2,
        AI_LIMIT_CAPACITY=10,
    )

    for number in range(5):
        assert _chat(make_token(sub=f"user-{number}")).status_code == 200

    response = _chat(make_token(sub="user-new"))

    assert response.status_code == 200
    # 10 shared requests / 5 active users = 2 per user.
    assert response.headers["x-ai-limit-limit"] == "2"
    assert response.headers["x-ai-limit-remaining"] == "1"
    assert response.headers["x-ai-limit-active-users"] == "6"


def test_the_limit_never_drops_below_the_floor(monkeypatch):
    _freeze(monkeypatch)
    _configure(
        monkeypatch,
        AI_LIMIT_MAX_REQUESTS=20,
        AI_LIMIT_MIN_REQUESTS=4,
        AI_LIMIT_CAPACITY=10,
    )

    for number in range(20):
        _chat(make_token(sub=f"user-{number}"))

    response = _chat(make_token(sub="user-last"))

    assert response.headers["x-ai-limit-limit"] == "4"


def test_a_blocked_user_does_not_count_as_load(monkeypatch):
    clock = _freeze(monkeypatch)
    _configure(
        monkeypatch,
        AI_LIMIT_MAX_REQUESTS=1,
        AI_LIMIT_MIN_REQUESTS=1,
        AI_LIMIT_CAPACITY=1,
        AI_LIMIT_LOAD_WINDOW_SECONDS=60,
    )
    blocked_user = make_token(sub="heavy")

    assert _chat(blocked_user).status_code == 200

    # The user is no longer "active" (60 s of silence), but is still blocked by
    # the 10-minute window. The rejected retry must not make them count again.
    clock[0] += 61
    assert _chat(blocked_user).status_code == 429

    response = _chat(make_token(sub="fresh"))

    assert response.headers["x-ai-limit-active-users"] == "1"


# --- scopes ----------------------------------------------------------------


def test_chat_and_ar_have_independent_windows(monkeypatch):
    _configure(
        monkeypatch,
        AI_LIMIT_MAX_REQUESTS=1,
        AI_LIMIT_MIN_REQUESTS=1,
        AI_LIMIT_CAPACITY=1,
    )
    token = make_token()

    assert _chat(token).status_code == 200
    assert _scan(token).status_code == 200
    assert _chat(token).status_code == 429
    assert _scan(token).status_code == 429


def test_status_reports_both_scopes_without_consuming(monkeypatch):
    _configure(
        monkeypatch,
        AI_LIMIT_MAX_REQUESTS=5,
        AI_LIMIT_MIN_REQUESTS=1,
        AI_LIMIT_CAPACITY=5,
    )
    token = make_token()

    empty = client.get("/api/ai/limits", headers=bearer(token)).json()
    assert empty["window_seconds"] == 600
    assert empty["limits"]["chat"]["used"] == 0
    assert empty["limits"]["ar"]["used"] == 0

    _chat(token)

    used = client.get("/api/ai/limits", headers=bearer(token)).json()
    assert used["limits"]["chat"]["used"] == 1
    assert used["limits"]["chat"]["remaining"] == 4
    assert used["limits"]["ar"]["used"] == 0


def test_status_requires_a_token():
    assert client.get("/api/ai/limits").status_code == 401


# --- configuration ---------------------------------------------------------


def test_min_requests_cannot_exceed_max(monkeypatch):
    monkeypatch.setenv("AI_LIMIT_MIN_REQUESTS", "30")
    monkeypatch.setenv("AI_LIMIT_MAX_REQUESTS", "10")
    config.get_settings.cache_clear()

    with pytest.raises(config.ConfigurationError, match="AI_LIMIT_MIN_REQUESTS"):
        config.get_settings()
