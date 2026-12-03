"""Isolated bridge tests: no external databases, credentials or provider calls."""
import hashlib
import hmac
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from cryptography.fernet import Fernet
from fastapi import FastAPI
from mongomock_motor import AsyncMongoMockClient

import config
import crypto_utils
import db
import oauth_router
import pos_bridge
import pos_bridge_router
import submerchants_router
from auth import get_current_user


class PosV2BridgeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.environment = patch.dict(os.environ, {
            "RAZORPAY_MODE": "mock", "MONGO_URL": "mongodb://127.0.0.1:1", "DB_NAME": "test_only",
            "FERNET_KEY": Fernet.generate_key().decode(), "JWT_SECRET": "test-only-jwt-secret-not-for-real-use-2026",
            "RAZORPAY_CLIENT_ID_DEV": "local-client", "RAZORPAY_CLIENT_SECRET_DEV": "private-client-secret",
            "POS_V2_BASE_URL": "http://127.0.0.1:8081", "RAZORPAY_PARTNER_BRIDGE_SECRET": "test-only-bridge-secret-not-for-real-use-2026",
        })
        self.environment.start()
        config.reset_settings_cache()
        crypto_utils.reset_cache()
        self.database = AsyncMongoMockClient()["test_only"]
        self.database_patch = patch.object(db, "_db", self.database)
        self.database_patch.start()
        self.user = {"id": "owner-one", "role": "owner"}
        self.app = FastAPI(debug=True)
        self.app.include_router(pos_bridge_router.router)
        self.app.include_router(submerchants_router.router)
        self.app.include_router(oauth_router.router)
        self.app.dependency_overrides[get_current_user] = lambda: self.user
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://portal.test")
        now = datetime.now(timezone.utc)
        self.source = {
            "id": "source-one", "partner_id": "owner-one", "client_id": "local-client", "application_id": "app-one",
            "razorpay_account_id": "acc_SourceOne", "business_name": "Test Merchant", "email": "test@example.invalid",
            "status": "active", "mode": "test", "scopes": ["read_write"],
            "access_token": crypto_utils.encrypt("private-source-access"), "refresh_token": crypto_utils.encrypt("private-source-refresh"),
            "public_token": "rzp_test_oauth_source", "expires_at": (now + timedelta(days=20)).isoformat(),
            "refresh_expires_at": (now + timedelta(days=100)).isoformat(), "created_at": now.isoformat(),
        }
        await self.database.submerchants.insert_one(dict(self.source))
        await self.database.clients.insert_one({"client_id": "local-client", "client_secret": crypto_utils.encrypt("private-client-secret")})
        self.requests = []
        self.preflight_status = 200
        self.post_status = 200
        self.preflight_changes = {}
        self.response_changes = {}
        self.timeout_phase = None
        self.invalid_post_json = False
        self.pos_factory = patch.object(pos_bridge, "create_pos_client", side_effect=lambda: httpx.AsyncClient(transport=httpx.MockTransport(self.pos_response)))
        self.pos_factory.start()
        self.request = {"restaurant_id": 699, "pos_token": "pos-employee-token-699", "handover_confirmed": True}

    async def asyncTearDown(self):
        await self.client.aclose()
        self.pos_factory.stop()
        self.database_patch.stop()
        crypto_utils.reset_cache()
        config.reset_settings_cache()
        self.environment.stop()

    def pos_response(self, request):
        self.requests.append(request)
        if self.timeout_phase == request.method:
            raise httpx.ReadTimeout("private-source-access pos-employee-token-699", request=request)
        if request.method == "GET":
            connection = {"restaurant_id": 699, "enabled": True, "razorpay_account_id": None, "mode": None, "connection_status": "not_connected"}
            connection.update(self.preflight_changes)
            return httpx.Response(self.preflight_status, json={"status": True, "connection": connection})
        body = json.loads(request.content)
        signed = "razorpay-pos-v2-import\n" + request.headers["X-MyGenie-Timestamp"] + "\n" + request.headers["X-MyGenie-Nonce"] + "\n" + request.content.decode()
        expected = hmac.new(config.get_settings().pos_v2_bridge_secret.encode(), signed.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(expected, request.headers["X-MyGenie-Signature"])
        self.assertEqual("Bearer pos-employee-token-699", request.headers["Authorization"])
        self.assertEqual("private-source-access", body["access_token"])
        self.assertEqual("private-source-refresh", body["refresh_token"])
        if self.invalid_post_json:
            return httpx.Response(200, text="private-source-access not-json")
        result = {"status": True, "action": "connected", "credential_owner": "pos_v2", "payment_enabled": True,
                  "connection": {"restaurant_id": body["restaurant_id"], "razorpay_account_id": "acc_SourceOne", "mode": "test", "connection_status": "active"}}
        result.update(self.response_changes)
        if self.post_status != 200:
            result = {"message": "private-source-access pos-employee-token-699 private-client-secret"}
        return httpx.Response(self.post_status, json=result)

    async def connect(self, changes=None):
        return await self.client.post("/api/submerchants/source-one/connect-pos-v2", json=dict(self.request, **(changes or {})))

    async def row(self):
        return await self.database.submerchants.find_one({"id": "source-one"})

    async def test_success_decrypts_on_server_signs_request_and_returns_only_public_data(self):
        response = await self.connect()
        self.assertEqual(200, response.status_code)
        self.assertEqual("no-store", response.headers["Cache-Control"])
        self.assertEqual("pos_v2", response.json()["credential_owner"])
        self.assertEqual(2, len(self.requests))
        for secret in ["private-source-access", "private-source-refresh", "private-client-secret", "pos-employee-token-699"]:
            self.assertNotIn(secret, response.text)
        row = await self.row()
        self.assertEqual("pos_v2", row["credential_owner"])
        self.assertEqual([699], row["pos_restaurant_ids"])
        self.assertNotIn("pos_operation_lock", row)
        self.assertNotIn("pos-employee-token-699", str(row))
        self.assertEqual(self.source["access_token"], row["access_token"])
        self.assertEqual(1, await self.database.audit_logs.count_documents({"event_type": "pos.connection.linked"}))

    async def test_safe_retry_has_fresh_signature_and_no_duplicate_restaurant(self):
        self.assertEqual(200, (await self.connect()).status_code)
        self.response_changes["action"] = "already_connected"
        self.assertEqual(200, (await self.connect()).status_code)
        posts = [request for request in self.requests if request.method == "POST"]
        self.assertNotEqual(posts[0].headers["X-MyGenie-Nonce"], posts[1].headers["X-MyGenie-Nonce"])
        self.assertEqual([699], (await self.row())["pos_restaurant_ids"])

    async def test_another_partner_cannot_link_this_merchant(self):
        self.user = {"id": "different-owner", "role": "owner"}
        self.assertEqual(404, (await self.connect()).status_code)
        self.assertEqual([], self.requests)

    async def test_non_owner_cannot_connect(self):
        self.user["role"] = "manager"
        self.assertEqual(403, (await self.connect()).status_code)
        self.assertEqual([], self.requests)

    async def test_login_is_required(self):
        self.app.dependency_overrides.clear()
        self.assertEqual(401, (await self.connect()).status_code)

    async def test_handover_confirmation_is_required(self):
        self.assertEqual(422, (await self.connect({"handover_confirmed": False})).status_code)
        self.assertNotIn("credential_owner", await self.row())

    async def test_invalid_input_never_echoes_the_pos_token(self):
        for changes in [{"restaurant_id": "not-a-number"}, {"restaurant_id": 0}, {"pos_token": {"value": "pos-employee-token-699"}}, {"access_token": "private-source-access"}]:
            response = await self.connect(changes)
            self.assertEqual(422, response.status_code)
            self.assertNotIn("pos-employee-token-699", response.text)
            self.assertNotIn("private-source-access", response.text)
        self.assertEqual([], self.requests)

    async def test_missing_secret_fails_closed(self):
        os.environ["RAZORPAY_PARTNER_BRIDGE_SECRET"] = ""
        config.reset_settings_cache()
        self.assertEqual(503, (await self.connect()).status_code)
        self.assertEqual([], self.requests)

    async def test_mock_cannot_send_fake_credentials_to_preprod(self):
        os.environ["POS_V2_BASE_URL"] = "https://preprod.mygenie.online"
        config.reset_settings_cache()
        self.assertEqual(503, (await self.connect()).status_code)
        self.assertEqual([], self.requests)

    async def test_target_url_rejects_userinfo_query_path_and_wrong_hosts(self):
        for target in ["http://user:password@localhost:8081", "http://localhost:8081?x=1", "http://localhost:8081/api", "http://evil.example", "http://localhost:bad"]:
            os.environ["POS_V2_BASE_URL"] = target
            config.reset_settings_cache()
            self.assertEqual(503, (await self.connect()).status_code)
        self.assertEqual([], self.requests)

    async def test_expired_source_requires_review_before_handover(self):
        await self.database.submerchants.update_one({"id": "source-one"}, {"$set": {"expires_at": "2020-01-01T00:00:00+00:00"}})
        self.assertEqual(409, (await self.connect()).status_code)
        self.assertNotIn("credential_owner", await self.row())
        self.assertEqual([], self.requests)

    async def test_read_only_or_revoked_source_is_rejected(self):
        for changes in [{"scopes": ["read_only"]}, {"status": "revoked"}, {"access_token": "gAAAAA-invalid"}]:
            await self.database.submerchants.update_one({"id": "source-one"}, {"$set": dict(self.source, **changes)})
            self.assertEqual(409, (await self.connect()).status_code)
        self.assertEqual([], self.requests)

    async def test_duplicate_source_accounts_need_review(self):
        await self.database.submerchants.insert_one(dict(self.source, id="duplicate-source"))
        self.assertEqual(409, (await self.connect()).status_code)
        self.assertEqual([], self.requests)

    async def test_preflight_must_match_employee_restaurant(self):
        self.preflight_changes["restaurant_id"] = 510
        self.assertEqual(403, (await self.connect()).status_code)
        self.assertNotIn("credential_owner", await self.row())
        self.assertEqual(1, len(self.requests))

    async def test_disabled_restaurant_and_different_merchant_are_not_overwritten(self):
        for changes, expected in [({"enabled": False}, 403), ({"razorpay_account_id": "acc_Other"}, 409), ({"mode": "live"}, 409)]:
            self.preflight_changes = changes
            self.assertEqual(expected, (await self.connect()).status_code)
            self.assertNotIn("credential_owner", await self.row())
        self.assertTrue(all(request.method == "GET" for request in self.requests))

    async def test_preflight_permission_error_is_sanitized_without_freezing_source(self):
        self.preflight_status = 403
        response = await self.connect()
        self.assertEqual(403, response.status_code)
        self.assertNotIn("credential_owner", await self.row())
        self.assertNotIn("pos-employee-token-699", response.text)

    async def test_preflight_timeout_does_not_start_handover(self):
        self.timeout_phase = "GET"
        self.assertEqual(502, (await self.connect()).status_code)
        self.assertNotIn("credential_owner", await self.row())
        self.assertNotIn("pos_operation_lock", await self.row())

    async def test_post_timeout_freezes_token_operations_and_can_be_retried(self):
        self.timeout_phase = "POST"
        response = await self.connect()
        self.assertEqual(502, response.status_code)
        self.assertNotIn("private-source-access", response.text)
        self.assertEqual("pending", (await self.row())["pos_link_status"])
        self.assertEqual("pos_v2", (await self.row())["credential_owner"])
        self.timeout_phase = None
        self.assertEqual(200, (await self.connect()).status_code)

    async def test_definitive_first_rejection_restores_portal_ownership(self):
        for status in [400, 401, 403, 404, 409, 422]:
            self.post_status = status
            response = await self.connect()
            self.assertEqual(status, response.status_code)
            self.assertNotIn("private-source-access", response.text)
            self.assertNotIn("pos-employee-token-699", response.text)
            self.assertEqual("portal", (await self.row())["credential_owner"])

    async def test_pending_handover_is_not_unfrozen_by_a_later_permission_error(self):
        self.timeout_phase = "POST"
        await self.connect()
        self.timeout_phase = None
        self.post_status = 401
        self.assertEqual(401, (await self.connect()).status_code)
        self.assertEqual("pos_v2", (await self.row())["credential_owner"])

    async def test_existing_pos_mapping_is_not_unfrozen_after_first_import_rejection(self):
        self.preflight_changes.update(razorpay_account_id="acc_SourceOne", mode="test", connection_status="active")
        self.post_status = 401
        self.assertEqual(401, (await self.connect()).status_code)
        self.assertEqual("pos_v2", (await self.row())["credential_owner"])
        self.assertEqual("pending", (await self.row())["pos_link_status"])

    async def test_server_error_and_invalid_success_keep_confirmation_pending(self):
        self.post_status = 503
        self.assertEqual(503, (await self.connect()).status_code)
        self.assertEqual("pending", (await self.row())["pos_link_status"])
        self.post_status = 200
        self.invalid_post_json = True
        self.assertEqual(502, (await self.connect()).status_code)
        self.assertEqual("pending", (await self.row())["pos_link_status"])

    async def test_success_with_wrong_merchant_is_not_accepted(self):
        self.response_changes["connection"] = {"restaurant_id": 699, "razorpay_account_id": "acc_Wrong", "mode": "test", "connection_status": "active"}
        self.assertEqual(502, (await self.connect()).status_code)
        self.assertEqual("pending", (await self.row())["pos_link_status"])

    async def test_concurrent_token_operation_prevents_handover(self):
        async with pos_bridge.merchant_operation(await self.row()):
            self.assertEqual(409, (await self.connect()).status_code)
        self.assertEqual([], self.requests)

    async def test_linked_merchant_cannot_refresh_revoke_or_create_orders_in_portal(self):
        await self.connect()
        provider = Mock()
        provider.refresh_access_token = AsyncMock()
        provider.revoke_token = AsyncMock()
        provider.create_order = AsyncMock()
        with patch.object(submerchants_router, "get_razorpay_client", return_value=provider):
            for path, body in [("refresh", {}), ("revoke", {}), ("orders", {"amount": 100, "currency": "INR"})]:
                response = await self.client.post("/api/submerchants/source-one/" + path, json=body)
                self.assertEqual(409, response.status_code)
        provider.refresh_access_token.assert_not_called()
        provider.revoke_token.assert_not_called()
        provider.create_order.assert_not_called()

    async def test_linked_private_tokens_and_internal_lock_are_not_exposed(self):
        await self.connect()
        response = await self.client.get("/api/submerchants/source-one")
        self.assertEqual(200, response.status_code)
        self.assertNotIn("access_token", response.json())
        self.assertNotIn("refresh_token", response.json())
        self.assertNotIn("pos_operation_lock", response.json())
        self.assertNotIn("private-source", response.text)

    async def test_generic_oauth_refresh_and_revoke_cannot_bypass_handover(self):
        await self.connect()
        provider = Mock()
        provider.refresh_access_token = AsyncMock()
        provider.revoke_token = AsyncMock()
        with patch.object(oauth_router, "get_razorpay_client", return_value=provider):
            refresh = await self.client.post("/api/oauth/token", json={"client_id": "local-client", "client_secret": "private-client-secret", "grant_type": "refresh_token", "refresh_token": "private-source-refresh"})
            revoke = await self.client.post("/api/oauth/revoke", json={"client_id": "local-client", "client_secret": "private-client-secret", "token_type_hint": "access_token", "token": "private-source-access"})
        self.assertEqual(409, refresh.status_code)
        self.assertEqual(409, revoke.status_code)
        provider.refresh_access_token.assert_not_called()
        provider.revoke_token.assert_not_called()

    async def test_unlinked_merchant_keeps_existing_token_response_and_refresh(self):
        response = await self.client.get("/api/submerchants/source-one")
        self.assertEqual("private-source-access", response.json()["access_token"])
        provider = Mock()
        provider.refresh_access_token = AsyncMock(return_value={"access_token": "new-local-access", "refresh_token": "new-local-refresh", "public_token": "rzp_test_oauth_new", "expires_in": 1000})
        with patch.object(submerchants_router, "get_razorpay_client", return_value=provider):
            response = await self.client.post("/api/submerchants/source-one/refresh")
        self.assertEqual(200, response.status_code)
        provider.refresh_access_token.assert_awaited_once()
        self.assertNotIn("pos_operation_lock", await self.row())

    async def test_unlinked_generic_refresh_still_persists_mock_rotation(self):
        provider = Mock()
        provider.refresh_access_token = AsyncMock(return_value={"_submerchant_id": "source-one", "access_token": "new-local-access", "refresh_token": "new-local-refresh", "public_token": "rzp_test_oauth_new", "expires_in": 1000})
        with patch.object(oauth_router, "get_razorpay_client", return_value=provider):
            response = await self.client.post("/api/oauth/token", json={"client_id": "local-client", "client_secret": "private-client-secret", "grant_type": "refresh_token", "refresh_token": "private-source-refresh"})
        self.assertEqual(200, response.status_code)
        self.assertEqual("new-local-access", response.json()["access_token"])
        self.assertEqual("new-local-refresh", crypto_utils.decrypt((await self.row())["refresh_token"]))
        self.assertNotIn("pos_operation_lock", await self.row())

    async def test_unlinked_generic_revoke_still_works(self):
        provider = Mock()
        provider.revoke_token = AsyncMock(return_value={"_submerchant_id": "source-one", "_partner_id": "owner-one", "message": "Token Revoked"})
        with patch.object(oauth_router, "get_razorpay_client", return_value=provider):
            response = await self.client.post("/api/oauth/revoke", json={"client_id": "local-client", "client_secret": "private-client-secret", "token_type_hint": "refresh_token", "token": "private-source-refresh"})
        self.assertEqual(200, response.status_code)
        self.assertEqual("revoked", (await self.row())["status"])
        self.assertNotIn("pos_operation_lock", await self.row())

    async def test_payment_rollout_is_reported_not_enabled_by_portal(self):
        self.response_changes["payment_enabled"] = False
        response = await self.connect()
        self.assertEqual(200, response.status_code)
        self.assertFalse(response.json()["payment_enabled"])
        self.assertFalse((await self.row())["pos_payment_enabled"])


if __name__ == "__main__":
    unittest.main()
