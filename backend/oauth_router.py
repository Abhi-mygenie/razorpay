"""OAuth router — implements the mock Razorpay OAuth flow.

Endpoints (mirrors Razorpay's interface):
- POST /api/oauth/approve  → simulates sub-merchant approval, returns code+state (for our mock /oauth/authorize page)
- POST /api/oauth/deny     → simulates denial
- POST /api/oauth/token    → exchange code for access token OR refresh token
- POST /api/oauth/revoke   → revoke an access or refresh token
- GET  /api/oauth/authorize/preview → resolves client_id → returns app metadata for the consent screen
"""
import uuid
import secrets
import jwt as pyjwt
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, HTTPException
from db import get_db
from models import (
    TokenExchangeIn, RevokeIn, ApproveIn, DenyIn,
    gen_account_id, now_iso,
)
from audit import log_event

router = APIRouter(prefix="/api/oauth", tags=["oauth"])

ACCESS_TOKEN_TTL_SEC = 7862400  # 90 days
REFRESH_TOKEN_TTL_SEC = 180 * 86400
CODE_TTL_SEC = 600
JWT_SECRET = "mygenie-mock-rzp"  # mock — internal only


def _make_access_jwt(merchant_id: str, account_id: str, scopes: list, audience: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "aud": audience,
        "jti": secrets.token_urlsafe(10),
        "iat": int(now.timestamp()),
        "nbf": int(now.timestamp()),
        "sub": "",
        "exp": int((now + timedelta(seconds=ACCESS_TOKEN_TTL_SEC)).timestamp()),
        "user_id": merchant_id,
        "merchant_id": account_id,
        "scopes": scopes,
    }
    return pyjwt.encode(payload, JWT_SECRET, algorithm="HS256")


def _make_opaque(prefix: str = "def502") -> str:
    return prefix + secrets.token_hex(160)


def _make_public_token(mode: str) -> str:
    return f"rzp_{mode}_oauth_" + secrets.token_urlsafe(11)[:14]


@router.get("/authorize/preview")
async def authorize_preview(client_id: str, redirect_uri: str, scope: str, state: str):
    """Used by the mock consent screen to display the app's name & metadata."""
    db = get_db()
    client = await db.clients.find_one({"client_id": client_id}, {"_id": 0})
    if not client:
        raise HTTPException(status_code=404, detail="Invalid client_id")
    if redirect_uri not in client["redirect_uris"]:
        raise HTTPException(status_code=400, detail="redirect_uri not whitelisted for this client")
    app = await db.applications.find_one({"id": client["application_id"]}, {"_id": 0})
    scopes = [s.strip() for s in scope.split() if s.strip()] or ["read_only"]
    valid = {"read_only", "read_write", "rx_read_only", "rx_read_write", "rx_partner_read_write"}
    for s in scopes:
        if s not in valid:
            raise HTTPException(status_code=400, detail=f"Invalid scope: {s}")
    return {
        "application": {
            "name": app["name"],
            "website": app["website"],
            "logo_url": app.get("logo_url", ""),
        },
        "client_env": client["env"],
        "scopes": scopes,
        "redirect_uri": redirect_uri,
        "state": state,
    }


@router.post("/approve")
async def approve(payload: ApproveIn):
    db = get_db()
    client = await db.clients.find_one({"client_id": payload.client_id}, {"_id": 0})
    if not client:
        raise HTTPException(status_code=404, detail="Invalid client_id")
    if payload.redirect_uri not in client["redirect_uris"]:
        raise HTTPException(status_code=400, detail="redirect_uri not whitelisted")
    app = await db.applications.find_one({"id": client["application_id"]}, {"_id": 0})
    scopes = [s.strip() for s in payload.scope.split() if s.strip()]

    code = _make_opaque()
    await db.oauth_codes.insert_one({
        "id": str(uuid.uuid4()),
        "code": code,
        "client_id": payload.client_id,
        "application_id": client["application_id"],
        "partner_id": app["partner_id"],
        "redirect_uri": payload.redirect_uri,
        "scopes": scopes,
        "state": payload.state,
        "mode": payload.mode or "test",
        "submerchant_email": payload.submerchant_email,
        "submerchant_business": payload.submerchant_business,
        "razorpay_account_id": gen_account_id(),
        "used": False,
        "expires_at": datetime.now(timezone.utc) + timedelta(seconds=CODE_TTL_SEC),
        "created_at": now_iso(),
    })
    await log_event(app["partner_id"], "oauth.code.issued",
                    f"Authorization code issued for {payload.submerchant_business}",
                    {"client_id": payload.client_id, "scopes": scopes})
    return {"code": code, "state": payload.state}


@router.post("/deny")
async def deny(payload: DenyIn):
    db = get_db()
    client = await db.clients.find_one({"client_id": payload.client_id}, {"_id": 0})
    if not client:
        raise HTTPException(status_code=404, detail="Invalid client_id")
    return {
        "state": payload.state,
        "error": "access_denied",
        "error_description": "The resource owner or authorization server denied the request",
        "hint": "The user denied the request",
        "message": "The resource owner or authorization server denied the request",
    }


@router.post("/token")
async def token(payload: TokenExchangeIn):
    db = get_db()
    client = await db.clients.find_one({"client_id": payload.client_id}, {"_id": 0})
    if not client or client["client_secret"] != payload.client_secret:
        raise HTTPException(status_code=401, detail="Invalid client credentials")

    if payload.grant_type == "authorization_code":
        if not payload.code or not payload.redirect_uri:
            raise HTTPException(status_code=400, detail="code and redirect_uri are required")
        oc = await db.oauth_codes.find_one({"code": payload.code})
        if not oc or oc.get("used"):
            raise HTTPException(status_code=400, detail="Invalid or used authorization code")
        if oc["client_id"] != payload.client_id:
            raise HTTPException(status_code=400, detail="Code does not belong to this client")
        if oc["redirect_uri"] != payload.redirect_uri:
            raise HTTPException(status_code=400, detail="redirect_uri mismatch")

        mode = payload.mode or oc.get("mode") or "test"
        if client["env"] == "production" and mode != "live":
            mode = "live"
        scopes = oc["scopes"]
        account_id = oc["razorpay_account_id"]
        access = _make_access_jwt("merchant_" + secrets.token_urlsafe(8), account_id, scopes, payload.client_id)
        refresh = _make_opaque()
        public = _make_public_token(mode)

        # Persist sub-merchant
        sm_id = str(uuid.uuid4())
        now_dt = datetime.now(timezone.utc)
        sm_doc = {
            "id": sm_id,
            "partner_id": oc["partner_id"],
            "application_id": oc["application_id"],
            "client_id": payload.client_id,
            "razorpay_account_id": account_id,
            "business_name": oc["submerchant_business"],
            "email": oc["submerchant_email"],
            "scopes": scopes,
            "mode": mode,
            "access_token": access,
            "refresh_token": refresh,
            "public_token": public,
            "expires_at": (now_dt + timedelta(seconds=ACCESS_TOKEN_TTL_SEC)).isoformat(),
            "refresh_expires_at": (now_dt + timedelta(seconds=REFRESH_TOKEN_TTL_SEC)).isoformat(),
            "status": "active",
            "created_at": now_iso(),
        }
        await db.submerchants.insert_one(sm_doc)
        await db.oauth_codes.update_one({"_id": oc["_id"]}, {"$set": {"used": True}})
        await log_event(oc["partner_id"], "oauth.token.issued",
                        f"Access token issued for {oc['submerchant_business']}",
                        {"razorpay_account_id": account_id, "scopes": scopes, "mode": mode})

        return {
            "public_token": public,
            "token_type": "Bearer",
            "expires_in": ACCESS_TOKEN_TTL_SEC,
            "access_token": access,
            "refresh_token": refresh,
            "razorpay_account_id": account_id,
        }

    elif payload.grant_type == "refresh_token":
        if not payload.refresh_token:
            raise HTTPException(status_code=400, detail="refresh_token is required")
        sm = await db.submerchants.find_one({"refresh_token": payload.refresh_token, "client_id": payload.client_id})
        if not sm:
            raise HTTPException(status_code=400, detail="Invalid refresh token")
        if sm["status"] == "revoked":
            raise HTTPException(status_code=400, detail="Authorization revoked")
        if datetime.fromisoformat(sm["refresh_expires_at"]) < datetime.now(timezone.utc):
            raise HTTPException(status_code=400, detail="Refresh token expired")
        new_access = _make_access_jwt("merchant_" + secrets.token_urlsafe(8),
                                      sm["razorpay_account_id"], sm["scopes"], payload.client_id)
        new_refresh = _make_opaque()
        new_public = _make_public_token(sm["mode"])
        now_dt = datetime.now(timezone.utc)
        await db.submerchants.update_one({"id": sm["id"]}, {"$set": {
            "access_token": new_access,
            "refresh_token": new_refresh,
            "public_token": new_public,
            "expires_at": (now_dt + timedelta(seconds=ACCESS_TOKEN_TTL_SEC)).isoformat(),
            "refresh_expires_at": (now_dt + timedelta(seconds=REFRESH_TOKEN_TTL_SEC)).isoformat(),
            "status": "active",
        }})
        await log_event(sm["partner_id"], "oauth.token.refreshed",
                        f"Tokens refreshed for {sm['business_name']}",
                        {"razorpay_account_id": sm["razorpay_account_id"]})
        return {
            "public_token": new_public,
            "token_type": "Bearer",
            "expires_in": ACCESS_TOKEN_TTL_SEC,
            "access_token": new_access,
            "refresh_token": new_refresh,
        }
    else:
        raise HTTPException(status_code=400, detail="Unsupported grant_type")


@router.post("/revoke")
async def revoke(payload: RevokeIn):
    db = get_db()
    client = await db.clients.find_one({"client_id": payload.client_id}, {"_id": 0})
    if not client or client["client_secret"] != payload.client_secret:
        raise HTTPException(status_code=401, detail="Invalid client credentials")
    field = "access_token" if payload.token_type_hint == "access_token" else "refresh_token"
    sm = await db.submerchants.find_one({field: payload.token, "client_id": payload.client_id})
    if not sm:
        raise HTTPException(status_code=404, detail="Token not found")
    await db.submerchants.update_one({"id": sm["id"]}, {"$set": {"status": "revoked"}})
    await log_event(sm["partner_id"], "oauth.token.revoked",
                    f"Token revoked for {sm['business_name']}",
                    {"razorpay_account_id": sm["razorpay_account_id"], "type": payload.token_type_hint})
    # Internally fire the authorization_revoked webhook event
    await db.webhook_events.insert_one({
        "id": str(uuid.uuid4()),
        "partner_id": sm["partner_id"],
        "event": "account.app.authorization_revoked",
        "account_id": sm["razorpay_account_id"],
        "contains": [],
        "payload": {},
        "created_at": now_iso(),
    })
    return {"message": "Token Revoked"}
