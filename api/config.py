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
import pathlib

import dotenv
import fastapi
import langchain_openai
import slowapi
from slowapi import util


def _load_local_env_files() -> None:
    """Load Backend/.env and Backend/api/.env without overwriting non-empty env vars."""
    dotenv.load_dotenv()
    api_dir = pathlib.Path(__file__).resolve().parent
    for env_path in (api_dir.parent / ".env", api_dir / ".env"):
        if not env_path.is_file():
            continue
        for key, value in dotenv.dotenv_values(env_path).items():
            if value is None or not value.strip():
                continue
            if not os.environ.get(key, "").strip():
                os.environ[key] = value


# Load a local .env when present. Vercel injects the values itself, so this is
# a no-op there. Existing non-empty variables are never overwritten.
_load_local_env_files()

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
# Fallback for the direct AI calls (manual, panel...): Flash places the step pins
# on the photo much better than Flash-Lite, which often returns no pins.
DEFAULT_GEMINI_FALLBACK_MODEL = "gemini-flash-latest"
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

def _openrouter_chat() -> langchain_openai.ChatOpenAI:
    """One plain OpenRouter client, without fallbacks."""
    return langchain_openai.ChatOpenAI(
        model=get_openrouter_model(),
        api_key=get_openrouter_api_key(),
        base_url="https://openrouter.ai/api/v1",
        temperature=0,
        # A stuck model call must not use up the whole 300 s of Vercel.
        timeout=60,
        max_retries=1,
    )


# A fallback that hangs must leave time for the next one (Vercel stops at 300 s).
GEMINI_FALLBACK_TIMEOUT_SECONDS = 30


def _gemini_chat(
    api_key: str, model: str | None = None, timeout: int = 60
) -> langchain_openai.ChatOpenAI:
    """Gemini through its OpenAI-compatible endpoint."""
    return langchain_openai.ChatOpenAI(
        model=model or get_gemini_model(),
        api_key=api_key,
        base_url=GEMINI_OPENAI_BASE_URL,
        temperature=0,
        timeout=timeout,
        # A 429 means the daily quota is gone: move on at once.
        max_retries=0,
    )


def get_openrouter_llm():
    """The model for every AI feature that calls a model directly.

    The free OpenRouter router often answers 503 (no free instance) or 429
    (rate limit), so with ``GEMINI_API_KEY`` set the call falls back to Gemini
    Flash (better step pins), then Gemini Flash-Lite (Flash is often
    overloaded: 503 or no answer), then asks OpenRouter once more (it usually
    routes to another free model). Attributes such as ``model_name`` still
    read the OpenRouter client.
    """
    fallbacks: list[langchain_openai.ChatOpenAI] = []
    api_key = get_optional_env("GEMINI_API_KEY")
    if api_key:
        flash = get_gemini_fallback_model()
        fallbacks.append(_gemini_chat(api_key, flash, timeout=GEMINI_FALLBACK_TIMEOUT_SECONDS))
        if get_gemini_model() != flash:
            fallbacks.append(_gemini_chat(api_key, get_gemini_model(), timeout=GEMINI_FALLBACK_TIMEOUT_SECONDS))
    fallbacks.append(_openrouter_chat())
    return _openrouter_chat().with_fallbacks(fallbacks)


def get_gemini_fallback_model() -> str:
    """The Gemini model used when OpenRouter fails on a direct AI call."""
    model = get_optional_env("GEMINI_FALLBACK_MODEL", DEFAULT_GEMINI_FALLBACK_MODEL)
    return model or DEFAULT_GEMINI_FALLBACK_MODEL


def get_gemini_model() -> str:
    """Return the Gemini model id for the AR calls, falling back to the default."""
    model = get_optional_env("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
    return model or DEFAULT_GEMINI_MODEL


def get_ar_vision_llm():
    """The model for the AR camera calls (scan, guide locate).

    With ``GEMINI_API_KEY`` set they go straight to Gemini, and fall back to
    OpenRouter when Gemini fails (quota used up, outage). Without it they use
    OpenRouter like the rest of the app. Everywhere else the same key is only
    a fallback (see :func:`get_openrouter_llm`).
    """
    openrouter = get_openrouter_llm()
    api_key = get_optional_env("GEMINI_API_KEY")
    if not api_key:
        return openrouter
    return _gemini_chat(api_key).with_fallbacks([_openrouter_chat()])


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


# --- Carrier integrations (Correos, GLS, SEUR) ----------------------------
#
# "mock" keeps the fictional HoDoWo carriers: no network, deterministic
# tracking, ideal for demos and CI. "sandbox" uses each carrier's test API when
# its credentials are configured and falls back to the mock otherwise. "live"
# never falls back silently: it is only used with real credentials and a real
# payment.
DEFAULT_CARRIER_MODE = "mock"
DEFAULT_CARRIER_TIMEOUT_SECONDS = 15.0
_VALID_CARRIER_MODES = {"mock", "sandbox", "live"}
# Public documentation:
#   GLS ShipIT REST: https://shipit.gls-group.eu/documentation/
#   SEUR Atlas:      https://servicios.apipre.seur.io (test), https://servicios.api.seur.io (prod)
#   Correos:         https://developers.correos.es (preproduction labeler endpoint below)
DEFAULT_SEUR_SANDBOX_BASE_URL = "https://servicios.apipre.seur.io"
DEFAULT_SEUR_LIVE_BASE_URL = "https://servicios.api.seur.io"
DEFAULT_CORREOS_SANDBOX_BASE_URL = "https://preregistroenviospre.correos.es/preregistroenvios"
DEFAULT_CORREOS_LIVE_BASE_URL = "https://preregistroenvios.correos.es/preregistroenvios"
# ShipStation API V2 (formerly ShipEngine). Sandbox and production share the
# same host; the key decides the environment (sandbox keys start with TEST_).
DEFAULT_SHIPSTATION_BASE_URL = "https://api.shipstation.com/v2"


@dataclasses.dataclass(frozen=True)
class CarrierSettings:
    """Carrier test/live configuration (secrets are never logged)."""

    mode: str
    timeout_seconds: float

    gls_base_url: str
    gls_contact_id: str
    gls_username: str
    gls_password: str

    seur_base_url: str
    seur_client_id: str
    seur_client_secret: str
    seur_username: str
    seur_password: str
    seur_account_code: str
    seur_vat: str
    seur_sender_name: str
    seur_sender_email: str
    seur_sender_phone: str
    seur_sender_street: str
    seur_sender_city: str
    seur_sender_zip: str
    seur_sender_country: str

    correos_base_url: str
    correos_username: str
    correos_password: str
    correos_labeler_code: str
    correos_sender_name: str
    correos_sender_nif: str
    correos_sender_company: str
    correos_sender_street: str
    correos_sender_city: str
    correos_sender_province: str
    correos_sender_zip: str
    correos_sender_phone: str
    correos_sender_email: str

    shipstation_base_url: str
    shipstation_api_key: str
    # Empty means "auto-discover with GET /v2/carriers" (first available service).
    shipstation_carrier_id: str
    shipstation_service_code: str
    shipstation_package_code: str
    # The ShipStation sandbox does not simulate carrier scans: HoDoWo advances
    # the demo timeline locally (never applied in live mode).
    shipstation_demo_tracking: bool
    shipstation_sender_name: str
    shipstation_sender_company: str
    shipstation_sender_phone: str
    shipstation_sender_email: str
    shipstation_sender_street: str
    shipstation_sender_city: str
    shipstation_sender_province: str
    shipstation_sender_zip: str
    shipstation_sender_country: str
    # Official-partner orders do not collect a full address in the app: missing
    # fields are filled with this demo address (a buyer postcode/name is kept).
    shipstation_demo_recipient_name: str
    shipstation_demo_street: str
    shipstation_demo_city: str
    shipstation_demo_province: str
    shipstation_demo_zip: str
    shipstation_demo_phone: str


def _positive_float_env(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigurationError(f"{name} must be a number, got {raw!r}.") from None
    if value <= 0:
        raise ConfigurationError(f"{name} must be greater than 0, got {value}.")
    return value


def get_carrier_settings() -> CarrierSettings:
    """Return the carrier mode and credentials.

    Missing credentials are not an error: the gateway falls back to the mock
    carrier so the marketplace always works. A bad mode is always an error, so
    a typo cannot silently book real shipments.
    """
    mode = (get_optional_env("CARRIER_MODE", DEFAULT_CARRIER_MODE) or DEFAULT_CARRIER_MODE).lower()
    if mode not in _VALID_CARRIER_MODES:
        raise ConfigurationError(
            f"CARRIER_MODE must be one of {sorted(_VALID_CARRIER_MODES)}, got {mode!r}."
        )

    if mode == "live":
        seur_default = DEFAULT_SEUR_LIVE_BASE_URL
        correos_default = DEFAULT_CORREOS_LIVE_BASE_URL
    else:
        seur_default = DEFAULT_SEUR_SANDBOX_BASE_URL
        correos_default = DEFAULT_CORREOS_SANDBOX_BASE_URL

    # The ShipStation sandbox only has US carriers (UPS/FedEx/USPS), which reject
    # non-US origins and destinations, so its defaults are a US demo address.
    # Live/mock keep the Spanish HoDoWo address. Sender names need two words for
    # Stamps.com labels.
    if mode == "sandbox":
        shipstation_defaults = {
            "sender_name": "HoDoWo Team",
            "sender_company": "HoDoWo",
            "sender_phone": "+1 512 555 0100",
            "sender_email": "no-reply@hodowo.com",
            "sender_street": "100 Congress Ave",
            "sender_city": "Austin",
            "sender_province": "TX",
            "sender_zip": "78701",
            "sender_country": "US",
            "demo_recipient_name": "Laia Puig",
            "demo_street": "200 Congress Ave",
            "demo_city": "Austin",
            "demo_province": "TX",
            "demo_zip": "78701",
            "demo_phone": "+1 512 555 0101",
        }
    else:
        shipstation_defaults = {
            "sender_name": "HoDoWo Team",
            "sender_company": "HoDoWo",
            "sender_phone": "+34 600 000 000",
            "sender_email": "no-reply@hodowo.com",
            "sender_street": "Carrer de la Prova 1",
            "sender_city": "Barcelona",
            "sender_province": "Barcelona",
            "sender_zip": "08001",
            "sender_country": "ES",
            "demo_recipient_name": "Laia Puig",
            "demo_street": "Carrer de la Prova 5",
            "demo_city": "Barcelona",
            "demo_province": "Barcelona",
            "demo_zip": "08001",
            "demo_phone": "+34 600 000 000",
        }

    shipstation_key = get_optional_env("SHIPSTATION_API_KEY")
    # Sandbox keys (TEST_...) and live keys must never be mixed up.
    if shipstation_key and mode == "live" and shipstation_key.startswith("TEST_"):
        raise ConfigurationError(
            "SHIPSTATION_API_KEY must be a live key when CARRIER_MODE=live."
        )
    if shipstation_key and mode != "live" and not shipstation_key.startswith("TEST_"):
        raise ConfigurationError(
            "SHIPSTATION_API_KEY must be a sandbox key (TEST_...) unless CARRIER_MODE=live."
        )

    return CarrierSettings(
        mode=mode,
        timeout_seconds=_positive_float_env(
            "CARRIER_TIMEOUT_SECONDS", DEFAULT_CARRIER_TIMEOUT_SECONDS
        ),
        gls_base_url=get_optional_env("GLS_BASE_URL"),
        gls_contact_id=get_optional_env("GLS_CONTACT_ID"),
        gls_username=get_optional_env("GLS_USERNAME"),
        gls_password=get_optional_env("GLS_PASSWORD"),
        seur_base_url=get_optional_env("SEUR_BASE_URL", seur_default) or seur_default,
        seur_client_id=get_optional_env("SEUR_CLIENT_ID"),
        seur_client_secret=get_optional_env("SEUR_CLIENT_SECRET"),
        seur_username=get_optional_env("SEUR_USERNAME"),
        seur_password=get_optional_env("SEUR_PASSWORD"),
        seur_account_code=get_optional_env("SEUR_ACCOUNT_CODE"),
        seur_vat=get_optional_env("SEUR_VAT"),
        seur_sender_name=get_optional_env("SEUR_SENDER_NAME", "HoDoWo") or "HoDoWo",
        seur_sender_email=get_optional_env("SEUR_SENDER_EMAIL", "no-reply@hodowo.com"),
        seur_sender_phone=get_optional_env("SEUR_SENDER_PHONE"),
        seur_sender_street=get_optional_env("SEUR_SENDER_STREET", "Carrer de la Prova 1"),
        seur_sender_city=get_optional_env("SEUR_SENDER_CITY", "Barcelona"),
        seur_sender_zip=get_optional_env("SEUR_SENDER_ZIP", "08001"),
        seur_sender_country=(get_optional_env("SEUR_SENDER_COUNTRY", "ES") or "ES").upper(),
        correos_base_url=get_optional_env("CORREOS_BASE_URL", correos_default) or correos_default,
        correos_username=get_optional_env("CORREOS_USERNAME"),
        correos_password=get_optional_env("CORREOS_PASSWORD"),
        correos_labeler_code=get_optional_env("CORREOS_LABELER_CODE"),
        correos_sender_name=get_optional_env("CORREOS_SENDER_NAME", "HoDoWo"),
        correos_sender_nif=get_optional_env("CORREOS_SENDER_NIF"),
        correos_sender_company=get_optional_env("CORREOS_SENDER_COMPANY", "HoDoWo"),
        correos_sender_street=get_optional_env("CORREOS_SENDER_STREET", "Carrer de la Prova 1"),
        correos_sender_city=get_optional_env("CORREOS_SENDER_CITY", "Barcelona"),
        correos_sender_province=get_optional_env("CORREOS_SENDER_PROVINCE", "Barcelona"),
        correos_sender_zip=get_optional_env("CORREOS_SENDER_ZIP", "08001"),
        correos_sender_phone=get_optional_env("CORREOS_SENDER_PHONE"),
        correos_sender_email=get_optional_env("CORREOS_SENDER_EMAIL", "no-reply@hodowo.com"),
        shipstation_base_url=(
            get_optional_env("SHIPSTATION_BASE_URL", DEFAULT_SHIPSTATION_BASE_URL)
            or DEFAULT_SHIPSTATION_BASE_URL
        ).rstrip("/"),
        shipstation_api_key=shipstation_key,
        shipstation_carrier_id=get_optional_env("SHIPSTATION_CARRIER_ID"),
        shipstation_service_code=get_optional_env("SHIPSTATION_SERVICE_CODE"),
        shipstation_package_code=get_optional_env("SHIPSTATION_PACKAGE_CODE"),
        shipstation_demo_tracking=(
            mode != "live"
            and (get_optional_env("SHIPSTATION_DEMO_TRACKING", "true") or "true").lower()
            not in ("0", "false", "no", "off")
        ),
        shipstation_sender_name=get_optional_env(
            "SHIPSTATION_SENDER_NAME", shipstation_defaults["sender_name"]
        ),
        shipstation_sender_company=get_optional_env(
            "SHIPSTATION_SENDER_COMPANY", shipstation_defaults["sender_company"]
        ),
        shipstation_sender_phone=get_optional_env(
            "SHIPSTATION_SENDER_PHONE", shipstation_defaults["sender_phone"]
        ),
        shipstation_sender_email=get_optional_env(
            "SHIPSTATION_SENDER_EMAIL", shipstation_defaults["sender_email"]
        ),
        shipstation_sender_street=get_optional_env(
            "SHIPSTATION_SENDER_STREET", shipstation_defaults["sender_street"]
        ),
        shipstation_sender_city=get_optional_env(
            "SHIPSTATION_SENDER_CITY", shipstation_defaults["sender_city"]
        ),
        shipstation_sender_province=get_optional_env(
            "SHIPSTATION_SENDER_PROVINCE", shipstation_defaults["sender_province"]
        ),
        shipstation_sender_zip=get_optional_env(
            "SHIPSTATION_SENDER_ZIP", shipstation_defaults["sender_zip"]
        ),
        shipstation_sender_country=(
            get_optional_env(
                "SHIPSTATION_SENDER_COUNTRY", shipstation_defaults["sender_country"]
            )
            or shipstation_defaults["sender_country"]
        ).upper(),
        shipstation_demo_recipient_name=get_optional_env(
            "SHIPSTATION_DEMO_RECIPIENT_NAME", shipstation_defaults["demo_recipient_name"]
        ),
        shipstation_demo_street=get_optional_env(
            "SHIPSTATION_DEMO_STREET", shipstation_defaults["demo_street"]
        ),
        shipstation_demo_city=get_optional_env(
            "SHIPSTATION_DEMO_CITY", shipstation_defaults["demo_city"]
        ),
        shipstation_demo_province=get_optional_env(
            "SHIPSTATION_DEMO_PROVINCE", shipstation_defaults["demo_province"]
        ),
        shipstation_demo_zip=get_optional_env(
            "SHIPSTATION_DEMO_ZIP", shipstation_defaults["demo_zip"]
        ),
        shipstation_demo_phone=get_optional_env(
            "SHIPSTATION_DEMO_PHONE", shipstation_defaults["demo_phone"]
        ),
    )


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

# Sponsored impression/click batches from the app (#97). A busy screen sends a
# batch every 30 s, so this is generous for a person and useless for a flood.
DEFAULT_EVENTS_RATE_LIMIT = "120/minute"
events_rate_limit = limiter.limit(
    os.getenv("EVENTS_RATE_LIMIT", DEFAULT_EVENTS_RATE_LIMIT).strip() or DEFAULT_EVENTS_RATE_LIMIT,
    key_func=_user_or_ip,
)
