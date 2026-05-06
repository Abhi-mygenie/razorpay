"""Sub-merchants router — list connected accounts, view payments/orders, create order."""
import random
import secrets
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Depends, HTTPException
from auth import get_current_user
from db import get_db
from models import CreateOrderIn, gen_payment_id, gen_order_id, now_iso
from audit import log_event

router = APIRouter(prefix="/api/submerchants", tags=["submerchants"])


def _scrub(sm: dict) -> dict:
    sm.pop("_id", None)
    # mask secrets
    if sm.get("access_token"):
        sm["access_token_preview"] = sm["access_token"][:18] + "…" + sm["access_token"][-8:]
    if sm.get("refresh_token"):
        sm["refresh_token_preview"] = sm["refresh_token"][:14] + "…" + sm["refresh_token"][-6:]
    return sm


@router.get("")
async def list_submerchants(user: dict = Depends(get_current_user)):
    db = get_db()
    sms = await db.submerchants.find({"partner_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(500)
    # update expired status on read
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
        raise HTTPException(status_code=404, detail="Sub-merchant not found")
    return _scrub(sm)


def _ensure_active(sm: dict):
    if sm["status"] == "revoked":
        raise HTTPException(status_code=403, detail="Authorization revoked by sub-merchant")
    if datetime.fromisoformat(sm["expires_at"]) < datetime.now(timezone.utc):
        raise HTTPException(status_code=401, detail="Access token expired. Refresh required.")


def _ensure_scope(sm: dict, needed: list[str]):
    scopes = set(sm.get("scopes") or [])
    if not any(n in scopes for n in needed):
        raise HTTPException(status_code=403, detail=f"Insufficient scope. Required one of: {', '.join(needed)}")


@router.get("/{sm_id}/payments")
async def list_payments(sm_id: str, user: dict = Depends(get_current_user)):
    db = get_db()
    sm = await db.submerchants.find_one({"id": sm_id, "partner_id": user["id"]}, {"_id": 0})
    if not sm:
        raise HTTPException(status_code=404, detail="Sub-merchant not found")
    _ensure_active(sm)
    _ensure_scope(sm, ["read_only", "read_write"])

    payments = await db.payments.find({"submerchant_id": sm_id}, {"_id": 0}).sort("created_at", -1).to_list(200)
    if not payments:
        # seed mock payments lazily
        seed = []
        statuses = ["captured", "captured", "captured", "authorized", "failed"]
        methods = ["upi", "netbanking", "card", "wallet", "upi"]
        banks = ["KKBK", "HDFC", None, None, "ICIC"]
        for i in range(5):
            ts = int((datetime.now(timezone.utc) - timedelta(days=i, hours=random.randint(0, 12))).timestamp())
            doc = {
                "submerchant_id": sm_id,
                "id": gen_payment_id(),
                "entity": "payment",
                "amount": random.choice([90000, 50000, 29900, 100000, 18000]),
                "currency": "INR",
                "status": statuses[i],
                "order_id": gen_order_id(),
                "method": methods[i],
                "bank": banks[i],
                "vpa": "gaurav.kumar@exampleupi" if methods[i] == "upi" else None,
                "email": "gaurav.kumar@example.com",
                "contact": "+919000090000",
                "fee": random.randint(20, 100),
                "tax": random.randint(3, 18),
                "captured": statuses[i] == "captured",
                "description": "Mock payment",
                "created_at": ts,
            }
            seed.append(doc)
        await db.payments.insert_many(seed)
        payments = await db.payments.find({"submerchant_id": sm_id}, {"_id": 0}).sort("created_at", -1).to_list(200)
    return {"entity": "collection", "count": len(payments), "items": payments}


@router.get("/{sm_id}/orders")
async def list_orders(sm_id: str, user: dict = Depends(get_current_user)):
    db = get_db()
    sm = await db.submerchants.find_one({"id": sm_id, "partner_id": user["id"]}, {"_id": 0})
    if not sm:
        raise HTTPException(status_code=404, detail="Sub-merchant not found")
    _ensure_active(sm)
    _ensure_scope(sm, ["read_only", "read_write"])
    orders = await db.orders.find({"submerchant_id": sm_id}, {"_id": 0}).sort("created_at", -1).to_list(200)
    return {"entity": "collection", "count": len(orders), "items": orders}


@router.post("/{sm_id}/orders")
async def create_order(sm_id: str, payload: CreateOrderIn, user: dict = Depends(get_current_user)):
    db = get_db()
    sm = await db.submerchants.find_one({"id": sm_id, "partner_id": user["id"]}, {"_id": 0})
    if not sm:
        raise HTTPException(status_code=404, detail="Sub-merchant not found")
    _ensure_active(sm)
    _ensure_scope(sm, ["read_write"])

    order = {
        "submerchant_id": sm_id,
        "id": gen_order_id(),
        "entity": "order",
        "amount": payload.amount,
        "amount_paid": 0,
        "amount_due": payload.amount,
        "currency": payload.currency,
        "receipt": payload.receipt or f"rcpt_{secrets.token_urlsafe(6)}",
        "status": "created",
        "attempts": 0,
        "notes": payload.notes or {},
        "created_at": int(datetime.now(timezone.utc).timestamp()),
    }
    await db.orders.insert_one(order)
    order.pop("_id", None)
    await log_event(user["id"], "order.created",
                    f"Order created for {sm['business_name']} of ₹{payload.amount/100:.2f}",
                    {"order_id": order["id"], "amount": payload.amount})
    return order


@router.post("/{sm_id}/refresh")
async def refresh_submerchant_tokens(sm_id: str, user: dict = Depends(get_current_user)):
    """Convenience endpoint that the dashboard calls to refresh tokens (uses stored refresh_token)."""
    db = get_db()
    sm = await db.submerchants.find_one({"id": sm_id, "partner_id": user["id"]})
    if not sm:
        raise HTTPException(status_code=404, detail="Sub-merchant not found")
    if sm["status"] == "revoked":
        raise HTTPException(status_code=403, detail="Authorization revoked")
    client = await db.clients.find_one({"client_id": sm["client_id"]}, {"_id": 0})
    if not client:
        raise HTTPException(status_code=404, detail="Client missing")

    # delegate to oauth router logic by direct call
    import jwt as pyjwt
    from oauth_router import _make_access_jwt, _make_opaque, _make_public_token, ACCESS_TOKEN_TTL_SEC, REFRESH_TOKEN_TTL_SEC
    new_access = _make_access_jwt("merchant_" + secrets.token_urlsafe(8),
                                  sm["razorpay_account_id"], sm["scopes"], sm["client_id"])
    new_refresh = _make_opaque()
    new_public = _make_public_token(sm["mode"])
    now_dt = datetime.now(timezone.utc)
    await db.submerchants.update_one({"id": sm_id}, {"$set": {
        "access_token": new_access,
        "refresh_token": new_refresh,
        "public_token": new_public,
        "expires_at": (now_dt + timedelta(seconds=ACCESS_TOKEN_TTL_SEC)).isoformat(),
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
        raise HTTPException(status_code=404, detail="Sub-merchant not found")
    await db.submerchants.update_one({"id": sm_id}, {"$set": {"status": "revoked"}})
    await db.webhook_events.insert_one({
        "id": secrets.token_urlsafe(12),
        "partner_id": sm["partner_id"],
        "event": "account.app.authorization_revoked",
        "account_id": sm["razorpay_account_id"],
        "contains": [],
        "payload": {},
        "created_at": now_iso(),
    })
    await log_event(user["id"], "oauth.token.revoked",
                    f"Authorization revoked for {sm['business_name']}",
                    {"razorpay_account_id": sm["razorpay_account_id"]})
    return {"message": "Revoked"}
