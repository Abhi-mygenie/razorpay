"""Server-to-server POS V2 linking and single-writer credential ownership."""
import hashlib
import hmac
import json
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException
from pymongo import ReturnDocument

from config import get_settings
from crypto_utils import decrypt
from db import get_db

IMPORT_PATH = "/api/v2/vendoremployee/razorpay-partner/import-connection"
STATUS_PATH = "/api/v2/vendoremployee/razorpay-partner/connection"
PUBLIC_FIELDS = ("restaurant_id", "enabled", "connection_status", "reconnection_required", "razorpay_account_id", "mode", "expires_at")


def pos_managed(sm):
    return sm.get("credential_owner") == "pos_v2"


def require_portal_owner(sm):
    if pos_managed(sm):
        raise HTTPException(409, "This authorization is managed by POS V2. Use POS for payments, refresh and disconnect.")


@asynccontextmanager
async def merchant_operation(sm, transfer=False):
    database = get_db()
    now = datetime.now(timezone.utc)
    lock_id = secrets.token_hex(16)
    query = {
        "id": sm["id"], "partner_id": sm["partner_id"],
        "$or": [{"pos_operation_lock": {"$exists": False}}, {"pos_operation_lock.expires_at": {"$lt": now.isoformat()}}],
    }
    if not transfer:
        query["credential_owner"] = {"$ne": "pos_v2"}
    current = await database.submerchants.find_one_and_update(query, {"$set": {
        "pos_operation_lock": {"id": lock_id, "expires_at": (now + timedelta(seconds=120)).isoformat()}
    }}, return_document=ReturnDocument.AFTER)
    if not current:
        raise HTTPException(409, "Account is POS-managed or another account operation is running. Retry after confirmation.")
    try:
        yield current
    finally:
        await database.submerchants.update_one({"id": sm["id"], "pos_operation_lock.id": lock_id}, {"$unset": {"pos_operation_lock": ""}})


@asynccontextmanager
async def source_token_operation(client_id, token, field):
    source = None
    async for candidate in get_db().submerchants.find({"client_id": client_id}):
        try:
            matches = hmac.compare_digest(decrypt(candidate.get(field, "")), token)
        except Exception:
            matches = False
        if matches:
            source = candidate
            break
    if source:
        async with merchant_operation(source) as current:
            yield current
    else:
        yield None


def bridge_target():
    settings = get_settings()
    try:
        url = urlsplit(settings.pos_v2_base_url)
        local = url.hostname in {"localhost", "127.0.0.1", "::1"}
        valid = bool(url.hostname) and not url.username and not url.password and not url.query and not url.fragment and url.path in {"", "/"}
        valid = valid and ((settings.razorpay_mode == "mock" and local and url.scheme in {"http", "https"})
                           or (settings.razorpay_mode == "live" and url.scheme == "https" and url.hostname in {"preprod.mygenie.online", "manage.mygenie.online"}))
        valid = valid and (url.port is None or 1 <= url.port <= 65535)
    except ValueError:
        valid = False
    if not valid or len(settings.pos_v2_bridge_secret) < 32:
        raise HTTPException(503, "POS V2 bridge is not configured for this environment.")
    return settings.pos_v2_base_url


def bridge_available():
    try:
        bridge_target()
        return True
    except HTTPException:
        return False


def create_pos_client():
    return httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False)


def raise_pos_error(response):
    messages = {
        400: "POS rejected the bridge request. Check the server configuration.",
        401: "POS token or bridge signature is invalid or expired.",
        403: "POS access denied. Check restaurant enablement and razorpay_manage permission.",
        404: "POS V2 endpoint or restaurant was not found.",
        409: "POS rejected the account mapping or authorization state. Review the restaurant connection.",
        422: "POS rejected the connection details. Review authorization and handover confirmation.",
        503: "POS bridge is not configured or temporarily unavailable.",
    }
    raise HTTPException(response.status_code if response.status_code in messages else 502,
                        messages.get(response.status_code, "POS did not confirm the connection. Retry after checking its status."))


def source_payload(sm, restaurant_id):
    now = datetime.now(timezone.utc)
    try:
        valid = sm.get("status") == "active" and "read_write" in sm.get("scopes", []) and sm.get("mode") in {"test", "live"}
        valid = valid and datetime.fromisoformat(sm["expires_at"]) > now and datetime.fromisoformat(sm["refresh_expires_at"]) > now
        if not valid:
            raise ValueError("unusable")
        access = decrypt(sm["access_token"])
        refresh = decrypt(sm["refresh_token"])
        if not access or not refresh or not sm.get("public_token"):
            raise ValueError("missing")
    except Exception:
        raise HTTPException(409, "Source authorization is inactive, expired or unreadable. Review it before connecting POS.") from None
    return {"restaurant_id": restaurant_id, "razorpay_account_id": sm["razorpay_account_id"], "client_id": sm["client_id"],
            "mode": sm["mode"], "status": "active", "scopes": sm["scopes"], "access_token": access,
            "refresh_token": refresh, "public_token": sm["public_token"], "expires_at": sm["expires_at"],
            "refresh_expires_at": sm["refresh_expires_at"], "handover_confirmed": True}


async def connect_pos(sm, restaurant_id, pos_token):
    target = bridge_target()
    if not 10 <= len(pos_token) <= 512 or any(ord(char) < 33 or ord(char) > 126 for char in pos_token):
        raise HTTPException(422, "Enter a valid POS employee token.")
    database = get_db()
    identity = {key: sm[key] for key in ("client_id", "razorpay_account_id", "mode")}
    if await database.submerchants.count_documents(identity) != 1:
        raise HTTPException(409, "Duplicate source authorizations need review before handover.")
    async with merchant_operation(sm, transfer=True) as current:
        payload = source_payload(current, restaurant_id)
        async with create_pos_client() as client:
            try:
                preflight = await client.get(target + STATUS_PATH, headers={"Authorization": "Bearer " + pos_token, "Accept": "application/json"})
            except httpx.HTTPError:
                raise HTTPException(502, "POS could not be reached. No handover was started.") from None
            if preflight.status_code != 200:
                raise_pos_error(preflight)
            try:
                status = preflight.json()
                connection = status["connection"]
                if status.get("status") is not True or type(connection.get("restaurant_id")) is not int:
                    raise ValueError("invalid")
            except (ValueError, KeyError, TypeError):
                raise HTTPException(502, "POS returned an invalid connection status.") from None
            if connection["restaurant_id"] != restaurant_id:
                raise HTTPException(403, "Restaurant ID does not match the POS employee token.")
            if connection.get("enabled") is not True:
                raise HTTPException(403, "Restaurant is not enabled for POS Razorpay onboarding.")
            if connection.get("razorpay_account_id") not in {None, "", current["razorpay_account_id"]}:
                raise HTTPException(409, "Restaurant is connected to another Razorpay account. It will not be overwritten.")
            if connection.get("mode") not in {None, current["mode"]}:
                raise HTTPException(409, "POS and portal account modes do not match.")
            body = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
            timestamp, nonce = str(int(time.time())), secrets.token_hex(16)
            signature = hmac.new(get_settings().pos_v2_bridge_secret.encode(),
                                 f"razorpay-pos-v2-import\n{timestamp}\n{nonce}\n{body}".encode(), hashlib.sha256).hexdigest()
            headers = {"Authorization": "Bearer " + pos_token, "Accept": "application/json", "Content-Type": "application/json",
                       "X-MyGenie-Timestamp": timestamp, "X-MyGenie-Nonce": nonce, "X-MyGenie-Signature": signature}
            was_managed = pos_managed(current) or connection.get("razorpay_account_id") == current["razorpay_account_id"]
            await database.submerchants.update_one({"id": sm["id"]}, {"$set": {
                "credential_owner": "pos_v2", "pos_link_status": "pending", "pos_link_updated_at": datetime.now(timezone.utc).isoformat()
            }})
            try:
                response = await client.post(target + IMPORT_PATH, content=body.encode(), headers=headers)
            except httpx.HTTPError:
                raise HTTPException(502, "POS confirmation is pending. Token operations remain with POS; retry this connection safely.") from None
            if response.status_code != 200:
                # These rejections cannot commit an import. Unknown/server errors must keep the handover frozen.
                if response.status_code in {400, 401, 403, 404, 409, 422} and not was_managed:
                    await database.submerchants.update_one({"id": sm["id"]}, {"$set": {"credential_owner": "portal", "pos_link_status": "not_connected"}})
                raise_pos_error(response)
            try:
                result = response.json()
                linked = result["connection"]
                if result.get("status") is not True or result.get("credential_owner") != "pos_v2" or linked.get("restaurant_id") != restaurant_id \
                        or linked.get("razorpay_account_id") != current["razorpay_account_id"] or linked.get("mode") != current["mode"] \
                        or linked.get("connection_status") != "active" or result.get("action") not in {"connected", "already_connected"}:
                    raise ValueError("invalid")
                safe = {key: linked.get(key) for key in PUBLIC_FIELDS}
            except (ValueError, KeyError, TypeError):
                raise HTTPException(502, "POS confirmation could not be verified. Token operations remain frozen pending review.") from None
            await database.submerchants.update_one({"id": sm["id"]}, {
                "$set": {"credential_owner": "pos_v2", "pos_link_status": "connected", "pos_last_connection": safe,
                         "pos_payment_enabled": result.get("payment_enabled") is True, "pos_link_updated_at": datetime.now(timezone.utc).isoformat()},
                "$addToSet": {"pos_restaurant_ids": restaurant_id},
            })
            return {"status": True, "message": "Razorpay account connected to POS V2.", "action": result["action"],
                    "credential_owner": "pos_v2", "payment_enabled": result.get("payment_enabled") is True, "connection": safe}
