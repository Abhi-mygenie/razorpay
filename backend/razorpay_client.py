"""Razorpay Client Abstraction (CR-001).

Two implementations behind one Protocol:
    - MockRazorpayClient — replays Razorpay's OAuth+API contracts locally (default)
    - LiveRazorpayClient — calls auth.razorpay.com + api.razorpay.com via httpx

The factory `get_razorpay_client()` returns the right impl based on
`RAZORPAY_MODE` env. Routers never branch on mode — they just call the client.

Error contract (both clients raise the same exception types):
    RazorpayAuthError       — 401  (invalid creds, expired token)
    RazorpayPermissionError — 403  (insufficient scope)
    RazorpayBadRequest      — 400  (validation, used code, etc.)
    RazorpayNotFound        — 404
    RazorpayServerError     — 5xx
    RazorpayConnectionError — network failure (live only)
"""
from __future__ import annotations

import secrets
import uuid
import random
import logging
import json
from datetime import datetime, timezone, timedelta
from typing import Protocol, Optional

import httpx
import jwt as pyjwt

from config import get_settings, Settings
from db import get_db

log = logging.getLogger("mygenie.razorpay_client")

# ---------- Exceptions ----------
class RazorpayError(Exception):
    """Base class — never raised directly."""
    status_code: int = 500


class RazorpayAuthError(RazorpayError):
    status_code = 401


class RazorpayPermissionError(RazorpayError):
    status_code = 403


class RazorpayBadRequest(RazorpayError):
    status_code = 400


class RazorpayNotFound(RazorpayError):
    status_code = 404


class RazorpayServerError(RazorpayError):
    status_code = 502


class RazorpayConnectionError(RazorpayError):
    status_code = 503


# ---------- Constants ----------
ACCESS_TOKEN_TTL_SEC = 7862400   # 90 days
REFRESH_TOKEN_TTL_SEC = 180 * 86400
CODE_TTL_SEC = 600
MOCK_INTERNAL_SECRET = "mygenie-mock-internal-do-not-expose"  # not user-facing


# ---------- Protocol ----------
class RazorpayClient(Protocol):
    """Common interface — both Mock and Live implement this."""

    mode: str  # "mock" | "live"

    # OAuth — common
    async def exchange_code(
        self, *, client_id: str, client_secret: str, code: str,
        redirect_uri: str, mode: str = "test",
    ) -> dict: ...

    async def refresh_access_token(
        self, *, client_id: str, client_secret: str, refresh_token: str,
    ) -> dict: ...

    async def revoke_token(
        self, *, client_id: str, client_secret: str, token: str,
        token_type_hint: str = "access_token",
    ) -> dict: ...

    # Mock-only (live impl raises NotImplementedError — frontend never calls these in live)
    async def mock_authorize_preview(
        self, *, client_id: str, redirect_uri: str, scope: str, state: str,
    ) -> dict: ...

    async def mock_approve(
        self, *, client_id: str, redirect_uri: str, scope: str, state: str,
        submerchant_email: str, submerchant_business: str, mode: str = "test",
    ) -> dict: ...

    async def mock_deny(
        self, *, client_id: str, redirect_uri: str, state: str,
    ) -> dict: ...

    # Resource APIs (operate with sub-merchant's access_token)
    async def list_payments(self, *, access_token: str) -> dict: ...

    async def list_orders(self, *, access_token: str) -> dict: ...

    async def create_order(
        self, *, access_token: str, amount: int, currency: str,
        receipt: Optional[str] = None, notes: Optional[dict] = None,
    ) -> dict: ...


# ---------- Mock Implementation ----------
class MockRazorpayClient:
    """In-memory + MongoDB-backed mock that mirrors Razorpay's exact response shapes.

    Used in mock mode to support local development and demos without real Razorpay.
    Sub-merchant payments are seeded lazily on first /list_payments call.
    """

    mode = "mock"

    def __init__(self, settings: Settings):
        self.settings = settings
        self.db = get_db()

    # ---- helpers ----
    @staticmethod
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
        return pyjwt.encode(payload, MOCK_INTERNAL_SECRET, algorithm="HS256")

    @staticmethod
    def _make_opaque(prefix: str = "def502") -> str:
        return prefix + secrets.token_hex(160)

    @staticmethod
    def _make_public_token(mode: str) -> str:
        return f"rzp_{mode}_oauth_" + secrets.token_urlsafe(11)[:14]

    @staticmethod
    def _gen_account_id() -> str:
        return "acc_" + secrets.token_urlsafe(11)[:14]

    # ---- mock-only authorize flow ----
    async def mock_authorize_preview(self, *, client_id, redirect_uri, scope, state):
        from crypto_utils import decrypt
        client = await self.db.clients.find_one({"client_id": client_id}, {"_id": 0})
        if not client:
            raise RazorpayNotFound("Invalid client_id")
        if redirect_uri not in client["redirect_uris"]:
            raise RazorpayBadRequest("redirect_uri not whitelisted for this client")
        app = await self.db.applications.find_one({"id": client["application_id"]}, {"_id": 0})
        scopes = [s.strip() for s in scope.split() if s.strip()] or ["read_only"]
        valid = {"read_only", "read_write", "rx_read_only", "rx_read_write", "rx_partner_read_write"}
        for s in scopes:
            if s not in valid:
                raise RazorpayBadRequest(f"Invalid scope: {s}")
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

    async def mock_approve(self, *, client_id, redirect_uri, scope, state,
                           submerchant_email, submerchant_business, mode="test"):
        client = await self.db.clients.find_one({"client_id": client_id}, {"_id": 0})
        if not client:
            raise RazorpayNotFound("Invalid client_id")
        if redirect_uri not in client["redirect_uris"]:
            raise RazorpayBadRequest("redirect_uri not whitelisted")
        app = await self.db.applications.find_one({"id": client["application_id"]}, {"_id": 0})
        scopes = [s.strip() for s in scope.split() if s.strip()]

        code = self._make_opaque()
        await self.db.oauth_codes.insert_one({
            "id": str(uuid.uuid4()),
            "code": code,
            "client_id": client_id,
            "application_id": client["application_id"],
            "partner_id": app["partner_id"],
            "redirect_uri": redirect_uri,
            "scopes": scopes,
            "state": state,
            "mode": mode,
            "submerchant_email": submerchant_email,
            "submerchant_business": submerchant_business,
            "razorpay_account_id": self._gen_account_id(),
            "used": False,
            "expires_at": datetime.now(timezone.utc) + timedelta(seconds=CODE_TTL_SEC),
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        return {"code": code, "state": state, "_partner_id": app["partner_id"]}

    async def mock_deny(self, *, client_id, redirect_uri, state):
        client = await self.db.clients.find_one({"client_id": client_id}, {"_id": 0})
        if not client:
            raise RazorpayNotFound("Invalid client_id")
        return {
            "state": state,
            "error": "access_denied",
            "error_description": "The resource owner or authorization server denied the request",
            "hint": "The user denied the request",
            "message": "The resource owner or authorization server denied the request",
        }

    # ---- token exchange ----
    async def exchange_code(self, *, client_id, client_secret, code, redirect_uri, mode="test"):
        from crypto_utils import decrypt
        client = await self.db.clients.find_one({"client_id": client_id}, {"_id": 0})
        if not client:
            raise RazorpayAuthError("Invalid client credentials")
        if decrypt(client["client_secret"]) != client_secret:
            raise RazorpayAuthError("Invalid client credentials")

        oc = await self.db.oauth_codes.find_one({"code": code})
        if not oc or oc.get("used"):
            raise RazorpayBadRequest("Invalid or used authorization code")
        if oc["client_id"] != client_id:
            raise RazorpayBadRequest("Code does not belong to this client")
        if oc["redirect_uri"] != redirect_uri:
            raise RazorpayBadRequest("redirect_uri mismatch")

        if client["env"] == "production" and mode != "live":
            mode = "live"
        scopes = oc["scopes"]
        account_id = oc["razorpay_account_id"]
        access = self._make_access_jwt("merchant_" + secrets.token_urlsafe(8), account_id, scopes, client_id)
        refresh = self._make_opaque()
        public = self._make_public_token(mode)

        await self.db.oauth_codes.update_one({"_id": oc["_id"]}, {"$set": {"used": True}})

        return {
            "public_token": public,
            "token_type": "Bearer",
            "expires_in": ACCESS_TOKEN_TTL_SEC,
            "access_token": access,
            "refresh_token": refresh,
            "razorpay_account_id": account_id,
            # mock-only fields used by oauth_router to build the SubMerchant row
            "_partner_id": oc["partner_id"],
            "_application_id": oc["application_id"],
            "_scopes": scopes,
            "_mode": mode,
            "_submerchant_email": oc["submerchant_email"],
            "_submerchant_business": oc["submerchant_business"],
        }

    async def refresh_access_token(self, *, client_id, client_secret, refresh_token):
        # In mock, we look the refresh_token up in submerchants
        # The router handles the actual DB update; here we just produce new tokens.
        from crypto_utils import decrypt
        client = await self.db.clients.find_one({"client_id": client_id}, {"_id": 0})
        if not client or decrypt(client["client_secret"]) != client_secret:
            raise RazorpayAuthError("Invalid client credentials")
        # Match by encrypted-or-plaintext refresh token
        sm = None
        async for candidate in self.db.submerchants.find({"client_id": client_id}):
            stored = candidate.get("refresh_token", "")
            try:
                if decrypt(stored) == refresh_token:
                    sm = candidate
                    break
            except Exception:
                continue
        if not sm:
            raise RazorpayBadRequest("Invalid refresh token")
        if sm["status"] == "revoked":
            raise RazorpayBadRequest("Authorization revoked")
        if datetime.fromisoformat(sm["refresh_expires_at"]) < datetime.now(timezone.utc):
            raise RazorpayBadRequest("Refresh token expired")
        new_access = self._make_access_jwt("merchant_" + secrets.token_urlsafe(8),
                                           sm["razorpay_account_id"], sm["scopes"], client_id)
        new_refresh = self._make_opaque()
        new_public = self._make_public_token(sm["mode"])
        return {
            "public_token": new_public,
            "token_type": "Bearer",
            "expires_in": ACCESS_TOKEN_TTL_SEC,
            "access_token": new_access,
            "refresh_token": new_refresh,
            "_submerchant_id": sm["id"],
        }

    async def revoke_token(self, *, client_id, client_secret, token, token_type_hint="access_token"):
        from crypto_utils import decrypt
        client = await self.db.clients.find_one({"client_id": client_id}, {"_id": 0})
        if not client or decrypt(client["client_secret"]) != client_secret:
            raise RazorpayAuthError("Invalid client credentials")
        field = "access_token" if token_type_hint == "access_token" else "refresh_token"
        # Match by decrypting candidates
        sm = None
        async for candidate in self.db.submerchants.find({"client_id": client_id}):
            try:
                if decrypt(candidate.get(field, "")) == token:
                    sm = candidate
                    break
            except Exception:
                continue
        if not sm:
            raise RazorpayNotFound("Token not found")
        return {"message": "Token Revoked", "_submerchant_id": sm["id"], "_partner_id": sm["partner_id"]}

    # ---- resource APIs (mock) ----
    async def list_payments(self, *, access_token: str) -> dict:
        # In mock mode, find sub-merchant by access_token to scope payments
        from crypto_utils import decrypt
        sm = None
        async for candidate in self.db.submerchants.find({}):
            try:
                if decrypt(candidate.get("access_token", "")) == access_token:
                    sm = candidate
                    break
            except Exception:
                continue
        if not sm:
            raise RazorpayAuthError("Invalid access token")

        # Seed mock payments lazily once per sub-merchant
        existing = await self.db.payments.find(
            {"submerchant_id": sm["id"]}, {"_id": 0}
        ).sort("created_at", -1).to_list(200)
        if not existing:
            seed = self._generate_seed_payments(sm["id"])
            await self.db.payments.insert_many(seed)
            existing = await self.db.payments.find(
                {"submerchant_id": sm["id"]}, {"_id": 0}
            ).sort("created_at", -1).to_list(200)
        return {"entity": "collection", "count": len(existing), "items": existing}

    @staticmethod
    def _generate_seed_payments(sm_id: str) -> list:
        statuses = ["captured", "captured", "captured", "authorized", "failed"]
        methods = ["upi", "netbanking", "card", "wallet", "upi"]
        banks = ["KKBK", "HDFC", None, None, "ICIC"]
        seed = []
        for i in range(5):
            ts = int((datetime.now(timezone.utc) - timedelta(days=i, hours=random.randint(0, 12))).timestamp())
            seed.append({
                "submerchant_id": sm_id,
                "id": "pay_" + secrets.token_urlsafe(11)[:14],
                "entity": "payment",
                "amount": random.choice([90000, 50000, 29900, 100000, 18000]),
                "currency": "INR",
                "status": statuses[i],
                "order_id": "order_" + secrets.token_urlsafe(11)[:14],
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
            })
        return seed

    async def list_orders(self, *, access_token: str) -> dict:
        from crypto_utils import decrypt
        sm = None
        async for candidate in self.db.submerchants.find({}):
            try:
                if decrypt(candidate.get("access_token", "")) == access_token:
                    sm = candidate
                    break
            except Exception:
                continue
        if not sm:
            raise RazorpayAuthError("Invalid access token")
        items = await self.db.orders.find(
            {"submerchant_id": sm["id"]}, {"_id": 0}
        ).sort("created_at", -1).to_list(200)
        return {"entity": "collection", "count": len(items), "items": items}

    async def create_order(self, *, access_token, amount, currency, receipt=None, notes=None):
        from crypto_utils import decrypt
        sm = None
        async for candidate in self.db.submerchants.find({}):
            try:
                if decrypt(candidate.get("access_token", "")) == access_token:
                    sm = candidate
                    break
            except Exception:
                continue
        if not sm:
            raise RazorpayAuthError("Invalid access token")
        if "read_write" not in (sm.get("scopes") or []):
            raise RazorpayPermissionError("Insufficient scope. Required: read_write")
        order = {
            "submerchant_id": sm["id"],
            "id": "order_" + secrets.token_urlsafe(11)[:14],
            "entity": "order",
            "amount": amount,
            "amount_paid": 0,
            "amount_due": amount,
            "currency": currency,
            "receipt": receipt or f"rcpt_{secrets.token_urlsafe(6)}",
            "status": "created",
            "attempts": 0,
            "notes": notes or {},
            "created_at": int(datetime.now(timezone.utc).timestamp()),
        }
        await self.db.orders.insert_one(order)
        order.pop("_id", None)
        return order


# ---------- Live Implementation ----------
class LiveRazorpayClient:
    """Calls real Razorpay endpoints via httpx.

    All errors are translated into Razorpay* exceptions for a uniform contract.
    """

    mode = "live"

    def __init__(self, settings: Settings):
        self.settings = settings
        self._client = httpx.AsyncClient(timeout=15.0)

    async def aclose(self):
        await self._client.aclose()

    async def _request(self, method: str, url: str, **kwargs) -> dict:
        try:
            r = await self._client.request(method, url, **kwargs)
        except httpx.ConnectError as e:
            raise RazorpayConnectionError(f"Cannot reach Razorpay: {e}") from e
        except httpx.TimeoutException as e:
            raise RazorpayConnectionError(f"Razorpay request timed out: {e}") from e

        if r.status_code == 401:
            raise RazorpayAuthError(self._safe_msg(r))
        if r.status_code == 403:
            raise RazorpayPermissionError(self._safe_msg(r))
        if r.status_code == 404:
            raise RazorpayNotFound(self._safe_msg(r))
        if 400 <= r.status_code < 500:
            raise RazorpayBadRequest(self._safe_msg(r))
        if r.status_code >= 500:
            raise RazorpayServerError(self._safe_msg(r))
        try:
            return r.json()
        except json.JSONDecodeError:
            return {"raw": r.text}

    @staticmethod
    def _safe_msg(r: httpx.Response) -> str:
        try:
            j = r.json()
            return (j.get("error", {}) or {}).get("description") or j.get("message") or r.text
        except Exception:
            return r.text or f"HTTP {r.status_code}"

    # ---- OAuth (live) ----
    async def exchange_code(self, *, client_id, client_secret, code, redirect_uri, mode="test"):
        data = await self._request(
            "POST", f"{self.settings.razorpay_auth_base}/token",
            json={
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
                "code": code,
                "mode": mode,
            },
            headers={"Content-type": "application/json"},
        )
        # Note: live response has no `_partner_id` etc — router will need to look up
        # which partner owns the client_id and which sub-merchant context to create.
        return data

    async def refresh_access_token(self, *, client_id, client_secret, refresh_token):
        return await self._request(
            "POST", f"{self.settings.razorpay_auth_base}/token",
            json={
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
            headers={"Content-type": "application/json"},
        )

    async def revoke_token(self, *, client_id, client_secret, token, token_type_hint="access_token"):
        return await self._request(
            "POST", f"{self.settings.razorpay_auth_base}/revoke",
            json={
                "client_id": client_id,
                "client_secret": client_secret,
                "token_type_hint": token_type_hint,
                "token": token,
            },
            headers={"Content-type": "application/json"},
        )

    # ---- Mock-only methods unavailable in live ----
    async def mock_authorize_preview(self, **_):
        raise NotImplementedError("mock_authorize_preview is unavailable in live mode")

    async def mock_approve(self, **_):
        raise NotImplementedError("mock_approve is unavailable in live mode")

    async def mock_deny(self, **_):
        raise NotImplementedError("mock_deny is unavailable in live mode")

    # ---- Resource APIs (live) ----
    async def list_payments(self, *, access_token: str) -> dict:
        return await self._request(
            "GET", f"{self.settings.razorpay_api_base}/v1/payments",
            headers={"Authorization": f"Bearer {access_token}"},
        )

    async def list_orders(self, *, access_token: str) -> dict:
        return await self._request(
            "GET", f"{self.settings.razorpay_api_base}/v1/orders",
            headers={"Authorization": f"Bearer {access_token}"},
        )

    async def create_order(self, *, access_token, amount, currency, receipt=None, notes=None):
        return await self._request(
            "POST", f"{self.settings.razorpay_api_base}/v1/orders",
            json={"amount": amount, "currency": currency, "receipt": receipt, "notes": notes or {}},
            headers={"Authorization": f"Bearer {access_token}", "Content-type": "application/json"},
        )


# ---------- Factory ----------
_client_instance: RazorpayClient | None = None


def get_razorpay_client() -> RazorpayClient:
    global _client_instance
    if _client_instance is None:
        s = get_settings()
        if s.razorpay_mode == "live":
            log.info("Razorpay client: LIVE (auth_base=%s, api_base=%s)", s.razorpay_auth_base, s.razorpay_api_base)
            _client_instance = LiveRazorpayClient(s)
        else:
            log.info("Razorpay client: MOCK")
            _client_instance = MockRazorpayClient(s)
    return _client_instance


def reset_client_cache() -> None:
    """For tests only."""
    global _client_instance
    _client_instance = None
