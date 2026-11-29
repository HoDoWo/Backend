"""Environment-backed configuration for the HoDoWo backend.

Every environment variable is read here, so the rest of the code never touches
``os.environ`` directly and a missing value fails with one clear message. In
production the values come from the Vercel project environment variables; in
development ``python-dotenv`` loads them from a local ``.env`` file.
"""

from __future__ import annotations

import dataclasses
import functools
import os

import dotenv
import fastapi
import langchain_openai
import slowapi
from slowapi import util


# Load a local .env when present. Vercel injects the values itself, so this is
# a no-op there. Existing variables are never overwritten.
dotenv.load_dotenv()

DEFAULT_ALLOWED_ORIGINS = "http://localhost:3000,https://app.hodowo.com"
DEFAULT_AI_RATE_LIMIT = "20/minute"
# Dynamic quota for chat and ARCore (see ai_quota.py). Each user gets a
# 10-minute window whose size shrinks as more users share the AI at once.
DEFAULT_AI_LIMIT_WINDOW_SECONDS = 600
DEFAULT_AI_LIMIT_MAX_REQUESTS = 20
DEFAULT_AI_LIMIT_MIN_REQUESTS = 4
DEFAULT_AI_LIMIT_CAPACITY = 60
DEFAULT_AI_LIMIT_LOAD_WINDOW_SECONDS = 60
DEFAULT_OPENROUTER_MODEL = "openrouter/free"
# AR vision calls only: Google's OpenAI-compatible Gemini endpoint. The "latest"
# alias keeps working when Google retires a version; Flash-Lite has the largest
# free daily quota.
DEFAULT_GEMINI_MODEL = "gemini-flash-lite-latest"
GEMINI_OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"

_VALID_ENVIRONMENTS = {"dev", "prod"}



class ConfigurationError(RuntimeError):
    """Raised when a required environment variable is missing or invalid."""


@dataclasses.dataclass(frozen=True)
class Settings:
    """Non-secret settings validated once at startup."""

    environment: str
    allowed_origins: tuple[str, ...]
    ai_rate_limit: str
    ai_limit_window_seconds: int
    ai_limit_max_requests: int
    ai_limit_min_requests: int
    ai_limit_capacity: int
    ai_limit_load_window_seconds: int


def _split_csv(value: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _positive_int_env(name: str, default: int) -> int:
    """Read a positive integer setting, failing with the variable name."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigurationError(f"{name} must be an integer, got {raw!r}.") from None
    if value < 1:
        raise ConfigurationError(f"{name} must be at least 1, got {value}.")
    return value


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return and validate the non-secret settings from the environment."""
    environment = os.getenv("HODOWO_ENV", "dev").strip().lower()
    if environment not in _VALID_ENVIRONMENTS:
        raise ConfigurationError(
            "HODOWO_ENV must be either 'dev' or 'prod', "
            f"got {environment!r}."
        )

    allowed_origins = _split_csv(
        os.getenv("ALLOWED_ORIGINS", DEFAULT_ALLOWED_ORIGINS)
    )
    if not allowed_origins:
        raise ConfigurationError(
            "ALLOWED_ORIGINS must list at least one browser origin."
        )
    if "*" in allowed_origins:
        raise ConfigurationError(
            "ALLOWED_ORIGINS must list explicit origins; '*' is not allowed."
        )

    ai_rate_limit = os.getenv("AI_RATE_LIMIT", DEFAULT_AI_RATE_LIMIT).strip()
    if not ai_rate_limit:
        raise ConfigurationError("AI_RATE_LIMIT must not be empty.")

    ai_limit_window_seconds = _positive_int_env(
        "AI_LIMIT_WINDOW_SECONDS", DEFAULT_AI_LIMIT_WINDOW_SECONDS
    )
    ai_limit_max_requests = _positive_int_env(
        "AI_LIMIT_MAX_REQUESTS", DEFAULT_AI_LIMIT_MAX_REQUESTS
    )
    ai_limit_min_requests = _positive_int_env(
        "AI_LIMIT_MIN_REQUESTS", DEFAULT_AI_LIMIT_MIN_REQUESTS
    )
    ai_limit_capacity = _positive_int_env(
        "AI_LIMIT_CAPACITY", DEFAULT_AI_LIMIT_CAPACITY
    )
    ai_limit_load_window_seconds = _positive_int_env(
        "AI_LIMIT_LOAD_WINDOW_SECONDS", DEFAULT_AI_LIMIT_LOAD_WINDOW_SECONDS
    )
    if ai_limit_min_requests > ai_limit_max_requests:
        raise ConfigurationError(
            "AI_LIMIT_MIN_REQUESTS must not be greater than AI_LIMIT_MAX_REQUESTS."
        )

    return Settings(
        environment=environment,
        allowed_origins=allowed_origins,
        ai_rate_limit=ai_rate_limit,
        ai_limit_window_seconds=ai_limit_window_seconds,
        ai_limit_max_requests=ai_limit_max_requests,
        ai_limit_min_requests=ai_limit_min_requests,
        ai_limit_capacity=ai_limit_capacity,
        ai_limit_load_window_seconds=ai_limit_load_window_seconds,
    )


def get_required_env(name: str) -> str:
    """Return a required environment variable or fail with an actionable error."""
    value = os.getenv(name, "").strip()
    if not value:
        raise ConfigurationError(
            f"Missing required environment variable {name}. "
            "Set it in .env locally or in the Vercel project environment variables."
        )
    return value


def get_optional_env(name: str, default: str = "") -> str:
    """Return an optional environment variable, trimmed."""
    return os.getenv(name, default).strip()


def get_openrouter_api_key() -> str:
    """Return the OpenRouter API key used by every AI call."""
    return get_required_env("OPENROUTER_API_KEY")


def get_openrouter_model() -> str:
    """Return the OpenRouter model id, falling back to the free default."""
    model = get_optional_env("OPENROUTER_MODEL", DEFAULT_OPENROUTER_MODEL)
    return model or DEFAULT_OPENROUTER_MODEL

def get_openrouter_llm() -> langchain_openai.ChatOpenAI:
    return langchain_openai.ChatOpenAI(
        model=get_openrouter_model(),
        api_key=get_openrouter_api_key(),
        base_url="https://openrouter.ai/api/v1",
        temperature=0,
        # A stuck model call must not use up the whole 300 s of Vercel.
        timeout=60,
        max_retries=1,
    )


def get_gemini_model() -> str:
    """Return the Gemini model id for the AR calls, falling back to the default."""
    model = get_optional_env("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
    return model or DEFAULT_GEMINI_MODEL


def get_ar_vision_llm():
    """The model for the AR camera calls (scan, guide locate).

    With ``GEMINI_API_KEY`` set they go straight to Gemini, and fall back to
    OpenRouter when Gemini fails (quota used up, outage). Without it they use
    OpenRouter like the rest of the app. Chat and every other AI feature keep
    using :func:`get_openrouter_llm` and are not affected.
    """
    openrouter = get_openrouter_llm()
    api_key = get_optional_env("GEMINI_API_KEY")
    if not api_key:
        return openrouter
    gemini = langchain_openai.ChatOpenAI(
        model=get_gemini_model(),
        api_key=api_key,
        base_url=GEMINI_OPENAI_BASE_URL,
        temperature=0,
        timeout=60,
        # A 429 means the daily quota is gone: go to OpenRouter at once.
        max_retries=0,
    )
    return gemini.with_fallbacks([openrouter])
    

DEFAULT_STRIPE_CURRENCY = "eur"


@dataclasses.dataclass(frozen=True)
class StripeSettings:
    """Stripe keys for the marketplace checkout (#43).

    Without a secret key the checkout runs in simulated mode: orders are still
    recorded, but flagged ``simulated`` and no payment is taken.
    """

    secret_key: str | None
    webhook_secret: str | None
    currency: str

    @property
    def enabled(self) -> bool:
        return self.secret_key is not None


def get_stripe_settings() -> StripeSettings:
    """Return the Stripe settings, refusing anything that is not a test key."""
    secret_key = get_optional_env("STRIPE_SECRET_KEY") or None
    webhook_secret = get_optional_env("STRIPE_WEBHOOK_SECRET") or None
    currency = (get_optional_env("STRIPE_CURRENCY", DEFAULT_STRIPE_CURRENCY) or DEFAULT_STRIPE_CURRENCY).lower()

    # The marketplace is a demo: a live key must never reach this backend.
    if secret_key and not secret_key.startswith(("sk_test_", "rk_test_")):
        raise ConfigurationError(
            "STRIPE_SECRET_KEY must be a Stripe test-mode key (sk_test_... or rk_test_...)."
        )
    if secret_key and not webhook_secret:
        raise ConfigurationError(
            "STRIPE_WEBHOOK_SECRET is required when STRIPE_SECRET_KEY is set, "
            "otherwise paid orders are never confirmed."
        )
    return StripeSettings(secret_key=secret_key, webhook_secret=webhook_secret, currency=currency)


def _client_ip(request: fastapi.Request) -> str:
    """Return the caller IP, honouring the proxy header Vercel sets."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",", 1)[0].strip()
    return util.get_remote_address(request)

def _user_or_ip(request: fastapi.Request) -> str:
    """Count per signed-in user (the JWT middleware runs first), else per IP."""
    user = getattr(request.state, "user", None) or {}
    uid = str(user.get("uid") or user.get("sub") or "").strip()
    return f"user:{uid}" if uid else _client_ip(request)


limiter = slowapi.Limiter(key_func=_client_ip)
ai_rate_limit = limiter.limit(get_settings().ai_rate_limit)

# Forum posts, answers, votes and reports: enough for a person, not for a bot.
DEFAULT_FORUM_RATE_LIMIT = "10/minute"
forum_rate_limit = limiter.limit(
    os.getenv("FORUM_RATE_LIMIT", DEFAULT_FORUM_RATE_LIMIT).strip() or DEFAULT_FORUM_RATE_LIMIT,
    key_func=_user_or_ip,
)

# Messages and offers between buyers and sellers: a chat, but not spam.
DEFAULT_MESSAGES_RATE_LIMIT = "30/minute"
messages_rate_limit = limiter.limit(
    os.getenv("MESSAGES_RATE_LIMIT", DEFAULT_MESSAGES_RATE_LIMIT).strip() or DEFAULT_MESSAGES_RATE_LIMIT,
    key_func=_user_or_ip,
)
