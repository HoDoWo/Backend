import os

import pytest

from jwt_helpers import TEST_SECRET

# Pin the non-secret settings before the app is imported, so tests do not
# depend on a developer's local .env. load_dotenv() never overwrites values
# that are already present in the environment.
os.environ["ALLOWED_ORIGINS"] = "http://localhost:3000,https://app.hodowo.com"
os.environ["AI_RATE_LIMIT"] = "20/minute"
os.environ["AI_LIMIT_WINDOW_SECONDS"] = "600"
os.environ["AI_LIMIT_MAX_REQUESTS"] = "20"
os.environ["AI_LIMIT_MIN_REQUESTS"] = "4"
os.environ["AI_LIMIT_CAPACITY"] = "60"
os.environ["AI_LIMIT_LOAD_WINDOW_SECONDS"] = "60"


@pytest.fixture(autouse=True)
def jwt_env(monkeypatch):
    """Give every test a known JWT configuration, ignoring any local .env."""
    monkeypatch.setenv("JWT_SECRET", TEST_SECRET)
    for name in (
        "JWT_JWKS_URL",
        "JWT_ALGORITHMS",
        "JWT_AUDIENCE",
        "JWT_ISSUER",
        "JWT_LEEWAY",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def listing_images_in_firestore(monkeypatch):
    """Listing photos use the (faked) Firestore path, never a folder in the repo."""
    monkeypatch.setenv("LISTING_IMAGES_BACKEND", "firestore")


@pytest.fixture(autouse=True)
def mock_carriers(monkeypatch):
    """Tests never call a real carrier, even if a developer's .env says sandbox."""
    monkeypatch.setenv("CARRIER_MODE", "mock")


@pytest.fixture(autouse=True)
def reset_rate_limiter():
    """Clear the in-memory rate-limit counters so tests are independent."""
    import ai_quota
    import config

    config.get_settings.cache_clear()
    config.limiter.reset()
    ai_quota.reset()
    yield
    config.limiter.reset()
    ai_quota.reset()


@pytest.fixture(autouse=True)
def conversations(monkeypatch):
    """No real Firestore for buyer-seller conversations: the cart asks them for agreed prices."""
    import conversations_service
    from marketplace_fakes import FakeConversationStore

    fake = FakeConversationStore()
    monkeypatch.setattr(conversations_service, "get_store", lambda: fake)
    return fake


class _Profiles(dict):
    """Profile names by uid; ``calls`` records every batch the names module asked for."""

    def __init__(self):
        super().__init__()
        self.calls: list[list[str]] = []


@pytest.fixture(autouse=True)
def user_profiles(monkeypatch):
    """No real Firestore/Auth for user names: tests add names to this dict."""
    import user_names

    names = _Profiles()
    user_names._cache.clear()

    def fetch_many(uids):
        names.calls.append(list(uids))
        return {uid: names.get(uid) for uid in uids}

    monkeypatch.setattr(user_names, "_fetch_many", fetch_many)
    return names
