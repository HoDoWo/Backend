"""Test shipping: pickup points, parcel sizes and a seller's sales with their label."""

from typing import Any, Literal

import fastapi
from fastapi import responses

import sales_service
import shipping
from endpoints.checkout import _run, _uid

sales_router = fastapi.APIRouter()


@sales_router.get("/api/marketplace/shipping/options", response_model=dict)
async def shipping_options() -> dict[str, Any]:
    """Parcel sizes for the sell form and the test carriers with their prices."""
    return {
        "parcel_sizes": [{"id": size, **shipping.PARCEL_SIZES[size]} for size in shipping.SIZE_ORDER],
        "carriers": [
            {"id": carrier_id, "name": carrier["name"], "service": carrier["service"], "prices": carrier["prices"],
             "days": list(carrier["days"])}
            for carrier_id, carrier in shipping.CARRIERS.items()
        ],
        "test": True,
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


@sales_router.post("/api/marketplace/sales/{order_id}/handed-over", response_model=dict)
async def mark_handed_over(order_id: str, request: fastapi.Request) -> dict[str, Any]:
    """Local pickup: the buyer collected the item."""
    return _run(sales_service.mark_handed_over, _uid(request), order_id)


@sales_router.get("/api/marketplace/sales/{order_id}/label.{file_format}")
async def shipping_label(order_id: str, file_format: Literal["png", "pdf"], request: fastapi.Request):
    """The label to print (pdf) or to show in the app (png). Only the seller gets it."""
    content = _run(sales_service.label, _uid(request), order_id, file_format)
    media_type = "application/pdf" if file_format == "pdf" else "image/png"
    return responses.Response(
        content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'inline; filename="label-{order_id[:12]}.{file_format}"',
            "Cache-Control": "private, no-store",
        },
    )
