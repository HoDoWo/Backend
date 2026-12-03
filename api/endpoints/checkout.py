"""Marketplace checkout, Stripe webhook and order history endpoints (#43)."""

from typing import Annotated, Any, Optional

import auth
import cart_service
import checkout_service
import config
import fastapi
import firebase_store
import logging_config
import schemas

logger = logging_config.get_logger(__name__)

checkout_router = fastapi.APIRouter()

# Public route (see auth.PUBLIC_PATHS): Stripe sends no JWT, the request is
# authenticated by its Stripe-Signature header instead.
WEBHOOK_PATH = "/api/marketplace/stripe/webhook"

_UNAVAILABLE = (firebase_store.FirebaseConfigurationError, config.ConfigurationError)


def _uid(request: fastapi.Request) -> str:
    user = auth.get_current_user(request)
    uid = str(user.get("uid") or user.get("sub") or "").strip()
    if not uid:
        raise fastapi.HTTPException(status_code=401, detail="authenticated user id is missing")
    return uid


def _run(action, *args):
    try:
        return action(*args)
    except checkout_service.CheckoutError as exc:
        raise fastapi.HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except _UNAVAILABLE as exc:
        logger.error("Marketplace checkout is misconfigured: %s", exc)
        raise fastapi.HTTPException(status_code=503, detail="payments are unavailable") from exc


@checkout_router.post("/api/marketplace/checkout/quote", response_model=dict)
async def quote_checkout(request: fastapi.Request, req: schemas.CartSelectionRequest) -> dict[str, Any]:
    """The cart split by seller with delivery options and the totals of the selection.

    Nothing is saved: the app calls it whenever the selection or a delivery
    method changes, and shows exactly what the checkout will charge.
    """
    return _run(cart_service.quote, _uid(request), req.cart_item_ids, req.delivery)


@checkout_router.post("/api/marketplace/checkout", response_model=dict)
async def create_checkout(
    request: fastapi.Request,
    req: Annotated[Optional[schemas.CartSelectionRequest], fastapi.Body()] = None,
) -> dict[str, Any]:
    """Create the orders for the selected cart lines and the PaymentIntent to pay them.

    Without a body the whole cart is bought with the cheapest delivery of each seller.
    """
    req = req or schemas.CartSelectionRequest()
    address = req.shipping_address.model_dump() if req.shipping_address else None
    return _run(
        checkout_service.checkout, _uid(request), req.cart_item_ids, req.delivery, req.payment_method,
        req.pickup_points, address,
    )


@checkout_router.post(WEBHOOK_PATH, response_model=dict)
async def stripe_webhook(request: fastapi.Request) -> dict[str, Any]:
    """Receive Stripe events; the raw body is needed to verify the signature."""
    payload = await request.body()
    return _run(checkout_service.handle_webhook, payload, request.headers.get("stripe-signature"))


@checkout_router.get("/api/marketplace/orders", response_model=dict)
async def list_orders(request: fastapi.Request) -> dict[str, Any]:
    """Return the user's purchase history, newest first."""
    return {"orders": _run(checkout_service.list_orders, _uid(request))}


@checkout_router.get("/api/marketplace/orders/{order_id}", response_model=dict)
async def get_order(order_id: str, request: fastapi.Request) -> dict[str, Any]:
    """Return one of the user's orders."""
    return _run(checkout_service.get_order, _uid(request), order_id)
