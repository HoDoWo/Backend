"""Test shipping: pickup points, parcel sizes and a seller's sales with their label."""

from typing import Any, Literal

import fastapi
from pydantic import BaseModel, ConfigDict, Field
from fastapi import responses

import carrier_gateway
import config
import pickup_codes
import sales_service
import shipping
from endpoints.checkout import _run, _uid

sales_router = fastapi.APIRouter()


@sales_router.get("/api/marketplace/shipping/options", response_model=dict)
async def shipping_options() -> dict[str, Any]:
    """Parcel sizes and the carriers of the configured mode (mock or real test APIs)."""
    settings = config.get_carrier_settings()
    return {
        "parcel_sizes": [{"id": size, **shipping.PARCEL_SIZES[size]} for size in shipping.SIZE_ORDER],
        "carriers": [
            {"id": carrier_id, "name": carrier["name"], "service": carrier["service"], "prices": carrier["prices"],
             "days": list(carrier["days"])}
            for carrier_id, carrier in shipping.active_carriers().items()
        ],
        "mode": settings.mode,
        "providers": carrier_gateway.provider_status(),
        "test": settings.mode != "live",
    }


@sales_router.get("/api/marketplace/shipping/points", response_model=dict)
async def pickup_points(
    request: fastapi.Request,
    carrier: str = fastapi.Query(min_length=2, max_length=30),
    zip: str = fastapi.Query(min_length=2, max_length=12),  # noqa: A002 - the API's name
) -> dict[str, Any]:
    """Pickup points or lockers of [carrier] near the buyer's postcode (fictional, test)."""
    _uid(request)
    return {"points": _run(sales_service.pickup_points, carrier, zip)}


@sales_router.get("/api/marketplace/sales", response_model=dict)
async def list_sales(request: fastapi.Request) -> dict[str, Any]:
    """The user's sold listings, newest first, with the shipment of each."""
    return {"sales": _run(sales_service.list_sales, _uid(request))}


@sales_router.get("/api/marketplace/sales/{order_id}", response_model=dict)
async def get_sale(order_id: str, request: fastapi.Request) -> dict[str, Any]:
    return _run(sales_service.get_sale, _uid(request), order_id)


@sales_router.post("/api/marketplace/sales/{order_id}/ship", response_model=dict)
async def mark_shipped(order_id: str, request: fastapi.Request) -> dict[str, Any]:
    """The seller dropped the parcel off at the carrier: the tracking starts."""
    return _run(sales_service.mark_shipped, _uid(request), order_id)


class PickupCodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The 6 digits, or the content of the buyer's QR.
    code: str = Field(min_length=1, max_length=120)


class CollectRequest(PickupCodeRequest):
    order_id: str = Field(min_length=1, max_length=80)


@sales_router.post("/api/marketplace/sales/{order_id}/handed-over", response_model=dict)
async def mark_handed_over(order_id: str, req: PickupCodeRequest, request: fastapi.Request) -> dict[str, Any]:
    """Local pickup: the buyer collected the item; needs the buyer's collection code.

    422 {reason: wrong_pickup_code, attempts_left}, 429 after 5 wrong codes (15 minutes).
    """
    return _run(sales_service.mark_handed_over, _uid(request), order_id, req.code)


@sales_router.post("/api/marketplace/shipping/collect", response_model=dict)
async def collect_at_point(req: CollectRequest, request: fastapi.Request) -> dict[str, Any]:
    """Test pickup point terminal: the buyer's QR or code releases a parcel that is ready_for_pickup."""
    _uid(request)
    return _run(pickup_codes.collect, req.order_id, req.code)


@sales_router.get("/api/marketplace/sales/{order_id}/label.{file_format}")
async def shipping_label(order_id: str, file_format: Literal["png", "pdf"], request: fastapi.Request):
    """The label to print (pdf) or to show in the app (png). Only the seller gets it.

    A real carrier label is always the PDF returned by Correos/GLS/SEUR, even
    when the caller asked for the PNG preview.
    """
    content, media_type = _run(sales_service.label, _uid(request), order_id, file_format)
    extension = "pdf" if media_type == "application/pdf" else "png"
    return responses.Response(
        content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'inline; filename="label-{order_id[:12]}.{extension}"',
            "Cache-Control": "private, no-store",
        },
    )
