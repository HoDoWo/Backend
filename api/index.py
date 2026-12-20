import pathlib
import sys
from typing import Any

# Vercel runs this file with api/ as the import root, while the tests import it
# from the repository root. Put api/ on sys.path BEFORE the local imports so
# every module is always imported once, under the same top-level name.
API_DIR = pathlib.Path(__file__).resolve().parent
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

import auth  # noqa: E402
import config  # noqa: E402
import firebase_store  # noqa: E402
import logging_config  # noqa: E402
import schemas  # noqa: E402
import slowapi  # noqa: E402
from endpoints import (  # noqa: E402
    ai_limits,
    ar_scan,
    bookmarks,
    cart,
    chat,
    checkout,
    chat_stream,
    conversations,
    donations,
    energy,
    environmental_tip,
    appliances,
    environmental_tip,
    environmental_tip,
    events,
    forum,
    guide_locate,
    listing_ai,
    listings,
    partner_campaigns,
    partner_catalogue,
    partner_stats,
    locate_buttons,
    manuals,
    marketplace,
    notifications,
    payouts,
    rating,
    reviews,
    public_home,
    sales,
    sellers,
)
from fastapi import FastAPI, HTTPException, Request, responses  # noqa: E402
from fastapi.middleware import cors  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from slowapi import errors  # noqa: E402

logger = logging_config.get_logger(__name__)

settings = config.get_settings()
app = FastAPI(title="HoDoWo backend")

app.include_router(chat.chat_router)
app.include_router(chat_stream.chat_stream_router)
app.include_router(ai_limits.ai_limits_router)
app.include_router(manuals.manuals_router)
app.include_router(rating.rate_router)
app.include_router(bookmarks.bookmark_router)
app.include_router(locate_buttons.locate_router)
app.include_router(guide_locate.guide_locate_router)
app.include_router(ar_scan.ar_scan_router)
app.include_router(environmental_tip.environmental_tip_router)
app.include_router(marketplace.marketplace_router)
app.include_router(checkout.checkout_router)
app.include_router(sales.sales_router)
app.include_router(energy.energy_router)
app.include_router(payouts.payouts_router)
app.include_router(cart.cart_router)
app.include_router(forum.forum_router)
app.include_router(partner_catalogue.partner_products_router)
app.include_router(partner_campaigns.partner_campaigns_router)
app.include_router(listings.listings_router)
app.include_router(listing_ai.listing_ai_router)
app.include_router(conversations.conversations_router)
app.include_router(notifications.notifications_router)
app.include_router(reviews.reviews_router)
app.include_router(public_home.public_home_router)
app.include_router(sellers.sellers_router)
app.include_router(events.events_router)
app.include_router(partner_stats.partner_stats_router)
app.include_router(donations.donations_router)
app.include_router(appliances.appliances_router)

# Images of the curated seed products and parts (scripts/seed/*.csv image_url).
# Public, like the listing photos: the app loads them without a token.
CATALOGUE_IMAGES_DIR = pathlib.Path(__file__).parent / "static" / "catalogue"
CATALOGUE_IMAGES_PATH = "/catalogue-images"
app.mount(CATALOGUE_IMAGES_PATH, StaticFiles(directory=CATALOGUE_IMAGES_DIR), name="catalogue-images")




# Per-IP limiter for the AI endpoints. The counter lives in process memory:
# on Vercel each request may hit a different instance, so this is basic
# protection only. A shared store (Upstash Redis) is needed for a hard limit.

app.state.limiter = config.limiter
app.add_exception_handler(errors.RateLimitExceeded, slowapi._rate_limit_exceeded_handler)


@app.middleware("http")
async def jwt_interceptor(request: Request, call_next):
    """Reject every request that lacks a valid JWT before it reaches a route."""
    # CORS preflight requests never carry credentials.
    if request.method == "OPTIONS" or auth.is_public_path(request.url.path):
        return await call_next(request)

    try:
        # Claims are available to routes as request.state.user.
        request.state.user = auth.authenticate_request(request.headers.get("authorization"))
    except auth.AuthError as exc:
        return responses.JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
            headers=exc.headers,
        )

    return await call_next(request)


# The quota is decided inside each endpoint (see ai_quota.py); this middleware
# copies the decision to response headers so the app can show the remaining
# requests after every call, not only when it is already blocked.
@app.middleware("http")
async def ai_quota_headers(request: Request, call_next):
    response = await call_next(request)
    quota = getattr(request.state, "ai_quota", None)
    if quota is not None:
        response.headers.update(quota.headers())
    return response


# CORS is added after the JWT middleware so it is the outermost layer and can
# attach its headers to every response, including authentication errors. Only
# the browser origins listed in ALLOWED_ORIGINS are accepted, never a wildcard.
app.add_middleware(
    cors.CORSMiddleware,
    allow_origins=list(settings.allowed_origins),
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
    expose_headers=[
        "Retry-After",
        "X-AI-Limit-Scope",
        "X-AI-Limit-Limit",
        "X-AI-Limit-Remaining",
        "X-AI-Limit-Reset",
        "X-AI-Limit-Window",
        "X-AI-Limit-Active-Users",
    ],
)

# Security headers found missing by the OWASP ZAP scan of Sprint 1 (#44).
# Registered last, so it is the outermost layer and also covers CORS,
# authentication and rate-limit error responses.
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}

@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Add security headers and keep API responses out of shared caches."""
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers[name] = value
    if request.url.path.startswith(CATALOGUE_IMAGES_PATH + "/"):
        # The same static image for everyone: phones may keep it for a day.
        response.headers["Cache-Control"] = "public, max-age=86400"
    else:
        # Answers depend on the user's token: no browser or proxy may store them.
        response.headers.setdefault("Cache-Control", "no-store")
    return response

@app.get("/health")
async def health() -> dict[str, str]:
    """Report that the backend is up. Public: no token required."""
    return {"status": "ok"}


@app.post("/api/feedback")
async def feedback(payload: schemas.FeedbackRequest) -> dict[str, str]:
    """Acknowledge a rating of an answer.

    The body is validated (an invalid or oversized body is a 422, never a 500)
    and only its shape is logged, never the user's text (#159).
    """
    logger.info(
        "Recorded feedback: rating=%s helpful=%s comment_chars=%d",
        payload.rating, payload.helpful, len(payload.comment or ""),
    )
    return {"status": "ok"}





@app.post("/api/manuals", response_model=dict)
async def create_manual(
    payload: schemas.SaveManualRequest, request: Request
) -> dict[str, Any]:
    """Explicitly save a manual when the client wants to persist one."""
    user = auth.get_current_user(request)
    uid = str(user.get("uid") or user.get("sub") or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="authenticated user id is missing")
    try:
        manual_id = firebase_store.save_manual(uid, payload.model_dump(mode="json"))
    except (firebase_store.FirebaseConfigurationError, RuntimeError, ValueError) as exc:
        logger.error("Manual save failed: %s", exc)
        raise HTTPException(status_code=503, detail="manual persistence is unavailable") from exc
    return {"status": "success", "manual_id": manual_id, "is_bookmarked": payload.is_bookmarked}
