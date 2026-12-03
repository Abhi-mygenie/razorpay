"""OAuth router — thin handlers delegating to RazorpayClient (Mock or Live).

Endpoints:
    GET  /api/oauth/authorize/preview  (mock mode only)
    POST /api/oauth/approve            (mock mode only)
    POST /api/oauth/deny               (mock mode only)
    POST /api/oauth/token              (both modes)
    POST /api/oauth/revoke             (both modes)
"""
import uuid
import logging
from datetime import datetime, timezone, timedelta
import jwt as pyjwt
from fastapi import APIRouter, HTTPException

from db import get_db
from config import get_settings
from crypto_utils import encrypt, decrypt
from razorpay_client import (
    get_razorpay_client, RazorpayError,
    ACCESS_TOKEN_TTL_SEC, REFRESH_TOKEN_TTL_SEC,
)
from models import TokenExchangeIn, RevokeIn, ApproveIn, DenyIn, now_iso
from audit import log_event
from pos_bridge import merchant_operation, source_token_operation

router = APIRouter(prefix="/api/oauth", tags=["oauth"])
log = logging.getLogger("mygenie.oauth")


def _raise_from(e: RazorpayError):
    raise HTTPException(status_code=e.status_code, detail=str(e) or "Razorpay error")


def _extract_scopes_from_jwt(access_token: str) -> list:
    """Razorpay's access_token is a JWT with `scopes` claim. Decode without
    signature verification (we don't have Razorpay's public key).
    """
    try:
        payload = pyjwt.decode(access_token, options={"verify_signature": False})
        scopes = payload.get("scopes") or []
        return [s for s in scopes if isinstance(s, str)]
    except Exception as e:
        log.warning("Could not extract scopes from access_token: %s", e)
        return []


# ---------- Mock-only routes ----------
@router.get("/authorize/preview")
async def authorize_preview(client_id: str, redirect_uri: str, scope: str, state: str):
    if get_settings().razorpay_mode != "mock":
        raise HTTPException(404, "Endpoint unavailable in live mode")
    try:
        return await get_razorpay_client().mock_authorize_preview(
            client_id=client_id, redirect_uri=redirect_uri, scope=scope, state=state,
        )
    except RazorpayError as e:
        _raise_from(e)


@router.post("/approve")
async def approve(payload: ApproveIn):
    if get_settings().razorpay_mode != "mock":
        raise HTTPException(404, "Endpoint unavailable in live mode")
    try:
        result = await get_razorpay_client().mock_approve(
            client_id=payload.client_id,
            redirect_uri=payload.redirect_uri,
            scope=payload.scope,
            state=payload.state,
            submerchant_email=payload.submerchant_email,
            submerchant_business=payload.submerchant_business,
            mode=payload.mode or "test",
        )
    except RazorpayError as e:
        _raise_from(e)

    partner_id = result.pop("_partner_id", None)
    if partner_id:
        await log_event(partner_id, "oauth.code.issued",
                        f"Authorization code issued for {payload.submerchant_business}",
                        {"client_id": payload.client_id})
    return result


@router.post("/deny")
async def deny(payload: DenyIn):
    if get_settings().razorpay_mode != "mock":
        raise HTTPException(404, "Endpoint unavailable in live mode")
    try:
        return await get_razorpay_client().mock_deny(
            client_id=payload.client_id, redirect_uri=payload.redirect_uri, state=payload.state,
        )
    except RazorpayError as e:
        _raise_from(e)


# ---------- Both modes ----------
@router.post("/token")
async def token(payload: TokenExchangeIn):
    db = get_db()
    client = get_razorpay_client()

    if payload.grant_type == "authorization_code":
        if not payload.code or not payload.redirect_uri:
            raise HTTPException(400, "code and redirect_uri are required")
        try:
            data = await client.exchange_code(
                client_id=payload.client_id,
                client_secret=payload.client_secret,
                code=payload.code,
                redirect_uri=payload.redirect_uri,
                mode=payload.mode or "test",
            )
        except RazorpayError as e:
            _raise_from(e)

        # Persist sub-merchant. In mock mode the client returns extra `_*` fields.
        # In live mode we look up the partner from our `clients` collection.
        partner_id = data.pop("_partner_id", None)
        application_id = data.pop("_application_id", None)
        scopes = data.pop("_scopes", None)
        mode = data.pop("_mode", None) or payload.mode or "test"
        sm_email = data.pop("_submerchant_email", None) or ""
        sm_business = data.pop("_submerchant_business", None) or ""

        # Live-mode enrichment: scopes from JWT, business label from account_id
        if not scopes:
            scopes = _extract_scopes_from_jwt(data["access_token"])

        if not partner_id:
            # Live mode — look up which partner this client belongs to
            stored_client = await db.clients.find_one({"client_id": payload.client_id}, {"_id": 0})
            if not stored_client:
                raise HTTPException(400, "Unknown client_id — register the application first")
            app = await db.applications.find_one({"id": stored_client["application_id"]}, {"_id": 0})
            partner_id = app["partner_id"]
            application_id = stored_client["application_id"]

        # Default business label to the Razorpay account id (matches Razorpay's own dashboard)
        if not sm_business:
            sm_business = data.get("razorpay_account_id", "Unknown sub-merchant")

        now_dt = datetime.now(timezone.utc)
        token_fields = {
            "partner_id": partner_id,
            "application_id": application_id,
            "client_id": payload.client_id,
            "razorpay_account_id": data["razorpay_account_id"],
            "business_name": sm_business,
            "email": sm_email,
            "scopes": scopes,
            "mode": mode,
            "access_token": encrypt(data["access_token"]),
            "refresh_token": encrypt(data["refresh_token"]),
            "public_token": data["public_token"],
            "expires_at": (now_dt + timedelta(seconds=data.get("expires_in", ACCESS_TOKEN_TTL_SEC))).isoformat(),
            "refresh_expires_at": (now_dt + timedelta(seconds=REFRESH_TOKEN_TTL_SEC)).isoformat(),
            "status": "active",
        }

        # Upsert by (client_id, razorpay_account_id) — re-auth updates existing row
        existing = await db.submerchants.find_one({
            "client_id": payload.client_id,
            "razorpay_account_id": data["razorpay_account_id"],
        })
        if existing:
            # Preserve original id + created_at; refresh business_name only if it was empty
            if existing.get("business_name") and existing["business_name"] != existing.get("razorpay_account_id"):
                token_fields["business_name"] = existing["business_name"]
            if existing.get("email"):
                token_fields["email"] = existing["email"]
            async with merchant_operation(existing):
                await db.submerchants.update_one({"id": existing["id"]}, {"$set": token_fields})
            event_msg = f"Tokens re-issued (re-auth) for {token_fields['business_name']}"
        else:
            token_fields["id"] = str(uuid.uuid4())
            token_fields["created_at"] = now_iso()
            await db.submerchants.insert_one(token_fields)
            event_msg = f"Access token issued for {token_fields['business_name']}"

        await log_event(partner_id, "oauth.token.issued", event_msg,
                        {"razorpay_account_id": data["razorpay_account_id"], "scopes": scopes, "mode": mode})

        # Mirror Razorpay's exact response shape (no leading underscores)
        return {
            "public_token": data["public_token"],
            "token_type": data.get("token_type", "Bearer"),
            "expires_in": data.get("expires_in", ACCESS_TOKEN_TTL_SEC),
            "access_token": data["access_token"],
            "refresh_token": data["refresh_token"],
            "razorpay_account_id": data["razorpay_account_id"],
        }

    elif payload.grant_type == "refresh_token":
        if not payload.refresh_token:
            raise HTTPException(400, "refresh_token is required")
        async with source_token_operation(payload.client_id, payload.refresh_token, "refresh_token"):
            return await _refresh_source_token(payload, client, db)

    raise HTTPException(400, "Unsupported grant_type")


async def _refresh_source_token(payload, client, db):
    try:
        data = await client.refresh_access_token(client_id=payload.client_id, client_secret=payload.client_secret,
                                                 refresh_token=payload.refresh_token)
    except RazorpayError as e:
        _raise_from(e)
    sm_id = data.pop("_submerchant_id", None)
    if sm_id:
        now_dt = datetime.now(timezone.utc)
        await db.submerchants.update_one({"id": sm_id}, {"$set": {
            "access_token": encrypt(data["access_token"]), "refresh_token": encrypt(data["refresh_token"]),
            "public_token": data["public_token"],
            "expires_at": (now_dt + timedelta(seconds=data.get("expires_in", ACCESS_TOKEN_TTL_SEC))).isoformat(),
            "refresh_expires_at": (now_dt + timedelta(seconds=REFRESH_TOKEN_TTL_SEC)).isoformat(), "status": "active",
        }})
        sm = await db.submerchants.find_one({"id": sm_id}, {"_id": 0})
        await log_event(sm["partner_id"], "oauth.token.refreshed", f"Tokens refreshed for {sm['business_name']}",
                        {"razorpay_account_id": sm["razorpay_account_id"]})
    return {"public_token": data["public_token"], "token_type": data.get("token_type", "Bearer"),
            "expires_in": data.get("expires_in", ACCESS_TOKEN_TTL_SEC), "access_token": data["access_token"],
            "refresh_token": data["refresh_token"]}


@router.post("/revoke")
async def revoke(payload: RevokeIn):
    field = "refresh_token" if payload.token_type_hint == "refresh_token" else "access_token"
    async with source_token_operation(payload.client_id, payload.token, field):
        return await _revoke_source_token(payload)


async def _revoke_source_token(payload):
    db = get_db()
    try:
        result = await get_razorpay_client().revoke_token(
            client_id=payload.client_id,
            client_secret=payload.client_secret,
            token=payload.token,
            token_type_hint=payload.token_type_hint,
        )
    except RazorpayError as e:
        _raise_from(e)

    sm_id = result.pop("_submerchant_id", None)
    partner_id = result.pop("_partner_id", None)
    if sm_id:
        await db.submerchants.update_one({"id": sm_id}, {"$set": {"status": "revoked"}})
        sm = await db.submerchants.find_one({"id": sm_id}, {"_id": 0})
        await db.webhook_events.insert_one({
            "id": str(uuid.uuid4()),
            "partner_id": partner_id or sm["partner_id"],
            "event": "account.app.authorization_revoked",
            "account_id": sm["razorpay_account_id"],
            "contains": [],
            "payload": {},
            "signature_valid": None,  # internal event, no signature
            "created_at": now_iso(),
        })
        await log_event(partner_id or sm["partner_id"], "oauth.token.revoked",
                        f"Token revoked for {sm['business_name']}",
                        {"razorpay_account_id": sm["razorpay_account_id"], "type": payload.token_type_hint})
    return {"message": result.get("message", "Token Revoked")}
