"""Sub-merchants router — list connected accounts, view payments/orders, create order.

Resource APIs delegate to RazorpayClient (Mock or Live).
"""
import secrets
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Depends, HTTPException

from auth import get_current_user
from db import get_db
from crypto_utils import encrypt, decrypt
from razorpay_client import (
    get_razorpay_client, RazorpayError,
    ACCESS_TOKEN_TTL_SEC, REFRESH_TOKEN_TTL_SEC,
)
from models import CreateOrderIn, now_iso
from audit import log_event
from pos_bridge import merchant_operation, pos_managed, require_portal_owner

router = APIRouter(prefix="/api/submerchants", tags=["submerchants"])


def _scrub(sm: dict) -> dict:
    """Strip internal/encrypted fields and add masked previews for the UI."""
    sm.pop("_id", None)
    sm.pop("pos_operation_lock", None)
    if pos_managed(sm):
        sm.pop("access_token", None)
        sm.pop("refresh_token", None)
        sm["access_token_preview"] = "Managed by POS V2"
        sm["refresh_token_preview"] = "Managed by POS V2"
        return sm
    if sm.get("access_token"):
        try:
            plain = decrypt(sm["access_token"])
            sm["access_token"] = plain
            sm["access_token_preview"] = plain[:18] + "…" + plain[-8:]
        except Exception:
            sm["access_token_preview"] = "<decrypt-failed>"
    if sm.get("refresh_token"):
        try:
            plain = decrypt(sm["refresh_token"])
            sm["refresh_token"] = plain
            sm["refresh_token_preview"] = plain[:14] + "…" + plain[-6:]
        except Exception:
            sm["refresh_token_preview"] = "<decrypt-failed>"
    return sm


def _raise_from(e: RazorpayError):
    raise HTTPException(status_code=e.status_code, detail=str(e) or "Razorpay error")


@router.get("")
async def list_submerchants(user: dict = Depends(get_current_user)):
    db = get_db()
    sms = await db.submerchants.find({"partner_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(500)
    now_dt = datetime.now(timezone.utc)
    out = []
    for sm in sms:
        if sm["status"] == "active" and datetime.fromisoformat(sm["expires_at"]) < now_dt:
            sm["status"] = "expired"
        out.append(_scrub(sm))
    return out


@router.get("/{sm_id}")
async def get_submerchant(sm_id: str, user: dict = Depends(get_current_user)):
    db = get_db()
    sm = await db.submerchants.find_one({"id": sm_id, "partner_id": user["id"]}, {"_id": 0})
    if not sm:
        raise HTTPException(404, "Sub-merchant not found")
    return _scrub(sm)


def _ensure_active(sm: dict):
    require_portal_owner(sm)
    if sm["status"] == "revoked":
        raise HTTPException(403, "Authorization revoked by sub-merchant")
    if datetime.fromisoformat(sm["expires_at"]) < datetime.now(timezone.utc):
        raise HTTPException(401, "Access token expired. Refresh required.")


def _ensure_scope(sm: dict, needed: list[str]):
    scopes = set(sm.get("scopes") or [])
    if not any(n in scopes for n in needed):
        raise HTTPException(403, f"Insufficient scope. Required one of: {', '.join(needed)}")


@router.get("/{sm_id}/payments")
async def list_payments(sm_id: str, user: dict = Depends(get_current_user)):
    db = get_db()
    sm = await db.submerchants.find_one({"id": sm_id, "partner_id": user["id"]}, {"_id": 0})
    if not sm:
        raise HTTPException(404, "Sub-merchant not found")
    _ensure_active(sm)
    _ensure_scope(sm, ["read_only", "read_write"])
    access_token = decrypt(sm["access_token"])
    try:
        return await get_razorpay_client().list_payments(access_token=access_token)
    except RazorpayError as e:
        _raise_from(e)


@router.get("/{sm_id}/orders")
async def list_orders(sm_id: str, user: dict = Depends(get_current_user)):
    db = get_db()
    sm = await db.submerchants.find_one({"id": sm_id, "partner_id": user["id"]}, {"_id": 0})
    if not sm:
        raise HTTPException(404, "Sub-merchant not found")
    _ensure_active(sm)
    _ensure_scope(sm, ["read_only", "read_write"])
    access_token = decrypt(sm["access_token"])
    try:
        return await get_razorpay_client().list_orders(access_token=access_token)
    except RazorpayError as e:
        _raise_from(e)


@router.post("/{sm_id}/orders")
async def create_order(sm_id: str, payload: CreateOrderIn, user: dict = Depends(get_current_user)):
    db = get_db()
    sm = await db.submerchants.find_one({"id": sm_id, "partner_id": user["id"]}, {"_id": 0})
    if not sm:
        raise HTTPException(404, "Sub-merchant not found")
    _ensure_active(sm)
    _ensure_scope(sm, ["read_write"])
    async with merchant_operation(sm) as current:
        return await _create_owned_order(current, payload, user)


async def _create_owned_order(sm, payload, user):
    access_token = decrypt(sm["access_token"])
    try:
        order = await get_razorpay_client().create_order(
            access_token=access_token,
            amount=payload.amount,
            currency=payload.currency,
            receipt=payload.receipt,
            notes=payload.notes,
        )
    except RazorpayError as e:
        _raise_from(e)
    await log_event(user["id"], "order.created",
                    f"Order created for {sm['business_name']} of ₹{payload.amount/100:.2f}",
                    {"order_id": order.get("id"), "amount": payload.amount})
    return order


@router.post("/{sm_id}/refresh")
async def refresh_submerchant_tokens(sm_id: str, user: dict = Depends(get_current_user)):
    """Convenience: refresh tokens for a sub-merchant using stored refresh_token."""
    db = get_db()
    sm = await db.submerchants.find_one({"id": sm_id, "partner_id": user["id"]})
    if not sm:
        raise HTTPException(404, "Sub-merchant not found")
    async with merchant_operation(sm) as current:
        return await _refresh_owned_submerchant(current, user)


async def _refresh_owned_submerchant(sm, user):
    db = get_db()
    sm_id = sm["id"]
    if sm["status"] == "revoked":
        raise HTTPException(403, "Authorization revoked")
    client_row = await db.clients.find_one({"client_id": sm["client_id"]}, {"_id": 0})
    if not client_row:
        raise HTTPException(404, "Client missing")

    try:
        data = await get_razorpay_client().refresh_access_token(
            client_id=client_row["client_id"],
            client_secret=decrypt(client_row["client_secret"]),
            refresh_token=decrypt(sm["refresh_token"]),
        )
    except RazorpayError as e:
        _raise_from(e)

    now_dt = datetime.now(timezone.utc)
    # Re-extract scopes from the fresh JWT (in case Razorpay changed them — rare but possible)
    from oauth_router import _extract_scopes_from_jwt
    new_scopes = _extract_scopes_from_jwt(data["access_token"]) or sm.get("scopes", [])
    await db.submerchants.update_one({"id": sm_id}, {"$set": {
        "access_token": encrypt(data["access_token"]),
        "refresh_token": encrypt(data["refresh_token"]),
        "public_token": data["public_token"],
        "scopes": new_scopes,
        "expires_at": (now_dt + timedelta(seconds=data.get("expires_in", ACCESS_TOKEN_TTL_SEC))).isoformat(),
        "refresh_expires_at": (now_dt + timedelta(seconds=REFRESH_TOKEN_TTL_SEC)).isoformat(),
        "status": "active",
    }})
    await log_event(user["id"], "oauth.token.refreshed",
                    f"Tokens refreshed for {sm['business_name']}",
                    {"razorpay_account_id": sm["razorpay_account_id"]})
    return {"message": "Refreshed"}


@router.post("/{sm_id}/revoke")
async def revoke_submerchant(sm_id: str, user: dict = Depends(get_current_user)):
    db = get_db()
    sm = await db.submerchants.find_one({"id": sm_id, "partner_id": user["id"]})
    if not sm:
        raise HTTPException(404, "Sub-merchant not found")
    async with merchant_operation(sm) as current:
        return await _revoke_owned_submerchant(current, user)


async def _revoke_owned_submerchant(sm, user):
    db = get_db()
    sm_id = sm["id"]
    client_row = await db.clients.find_one({"client_id": sm["client_id"]}, {"_id": 0})
    if client_row:
        try:
            await get_razorpay_client().revoke_token(
                client_id=client_row["client_id"],
                client_secret=decrypt(client_row["client_secret"]),
                token=decrypt(sm["access_token"]),
                token_type_hint="access_token",
            )
        except RazorpayError:
            # Even if remote revoke fails, mark locally — sub-merchant intent is clear
            pass
    await db.submerchants.update_one({"id": sm_id}, {"$set": {"status": "revoked"}})
    await db.webhook_events.insert_one({
        "id": secrets.token_urlsafe(12),
        "partner_id": sm["partner_id"],
        "event": "account.app.authorization_revoked",
        "account_id": sm["razorpay_account_id"],
        "contains": [],
        "payload": {},
        "signature_valid": None,
        "created_at": now_iso(),
    })
    await log_event(user["id"], "oauth.token.revoked",
                    f"Authorization revoked for {sm['business_name']}",
                    {"razorpay_account_id": sm["razorpay_account_id"]})
    return {"message": "Revoked"}
