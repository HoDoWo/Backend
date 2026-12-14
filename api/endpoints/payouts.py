"""Seller payouts: the IBAN to be paid on and the balance of the sales (test mode)."""

from typing import Any

import fastapi
from pydantic import BaseModel, ConfigDict, Field

import auth
import firebase_store
import payouts_service
import user_names
from endpoints.checkout import _uid

payouts_router = fastapi.APIRouter()


class PayoutMethodRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    holder: str = Field(min_length=2, max_length=80)
    iban: str = Field(min_length=15, max_length=42)


def _account_name(request: fastapi.Request) -> str | None:
    """The name of the signed-in account (token, else Profile): the IBAN holder must match it."""
    return user_names.of_user(auth.get_current_user(request))


def _run(action, *args):
    try:
        return action(*args)
    except payouts_service.PayoutError as exc:
        raise fastapi.HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except (firebase_store.FirebaseConfigurationError, RuntimeError) as exc:
        raise fastapi.HTTPException(status_code=503, detail="payouts are unavailable") from exc


@payouts_router.get("/api/payouts", response_model=dict)
async def get_balance(request: fastapi.Request) -> dict[str, Any]:
    """Available and pending money, the IBAN (masked) and past withdrawals."""
    return _run(payouts_service.balance, _uid(request))


@payouts_router.put("/api/payouts/method", response_model=dict)
async def save_method(req: PayoutMethodRequest, request: fastapi.Request) -> dict[str, Any]:
    """Add or replace the IBAN; 422 {field, reason} when the holder or the IBAN is not valid.

    The holder must be the account's own name (reason name_mismatch, close_match with
    the suggested account_name, account_name_missing or account_name_incomplete).
    """
    return _run(payouts_service.save_method, _uid(request), req.holder, req.iban, _account_name(request))


@payouts_router.delete("/api/payouts/method", status_code=204)
async def delete_method(request: fastapi.Request) -> fastapi.Response:
    _run(payouts_service.delete_method, _uid(request))
    return fastapi.Response(status_code=204)


@payouts_router.post("/api/payouts/withdraw", response_model=dict)
async def withdraw(request: fastapi.Request) -> dict[str, Any]:
    """Send the available balance to the IBAN (simulated)."""
    return _run(payouts_service.withdraw, _uid(request), _account_name(request))
