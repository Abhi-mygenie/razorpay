"""End-to-end backend tests for myGenie Partners (Razorpay OAuth mock).

Covers: auth (login/me/register/logout), applications CRUD,
OAuth preview/approve/token (auth_code + refresh)/revoke, sub-merchants
(payments seed, orders, scope enforcement), webhooks, audit, dashboard stats.
"""
import os
import uuid
import requests
import pytest

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://razorpay-oauth-1.preview.emergentagent.com").rstrip("/")
ADMIN_EMAIL = "admin@mygenie.in"
ADMIN_PASSWORD = "admin123"


# ---------- Fixtures ----------
@pytest.fixture(scope="module")
def admin_session():
    """Session with admin login cookies set."""
    s = requests.Session()
    r = s.post(f"{BASE_URL}/api/auth/login",
               json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
               timeout=20)
    assert r.status_code == 200, f"Admin login failed: {r.status_code} {r.text}"
    assert "access_token" in s.cookies, "access_token cookie not set"
    assert "refresh_token" in s.cookies, "refresh_token cookie not set"
    return s


def _fresh_dev_client(session, app_id):
    """Re-fetch app to get latest redirect_uris (avoid stale fixture data)."""
    r = session.get(f"{BASE_URL}/api/applications/{app_id}", timeout=20)
    r.raise_for_status()
    a = r.json()
    return next(c for c in a["clients"] if c["env"] == "development")


@pytest.fixture(scope="module")
def created_app(admin_session):
    """Create one application that other tests can re-use."""
    payload = {
        "name": f"TEST_App_{uuid.uuid4().hex[:6]}",
        "website": "https://test-mygenie.example.com",
        "logo_url": "https://test-mygenie.example.com/logo.png",
        "redirect_uris": ["https://test-mygenie.example.com/callback",
                          "http://localhost:3000/oauth/callback"],
        "webhook_url": "https://test-mygenie.example.com/webhook",
    }
    r = admin_session.post(f"{BASE_URL}/api/applications", json=payload, timeout=20)
    assert r.status_code == 200, f"App create failed: {r.status_code} {r.text}"
    data = r.json()
    assert "clients" in data and len(data["clients"]) == 2
    yield data
    # teardown
    admin_session.delete(f"{BASE_URL}/api/applications/{data['id']}", timeout=20)


# ---------- Health ----------
def test_health_root():
    r = requests.get(f"{BASE_URL}/api/health", timeout=10)
    assert r.status_code == 200
    assert r.json().get("status") == "healthy"


# ---------- Auth ----------
class TestAuth:
    def test_login_invalid(self):
        r = requests.post(f"{BASE_URL}/api/auth/login",
                          json={"email": ADMIN_EMAIL, "password": "wrongpass"},
                          timeout=20)
        assert r.status_code == 401

    def test_login_success_sets_cookies(self, admin_session):
        # admin_session fixture already validated cookies exist
        r = admin_session.get(f"{BASE_URL}/api/auth/me", timeout=20)
        assert r.status_code == 200
        body = r.json()
        assert body["email"] == ADMIN_EMAIL
        assert body["role"] == "owner"
        assert "password_hash" not in body
        assert "_id" not in body

    def test_register_new_partner(self):
        s = requests.Session()
        email = f"test_partner_{uuid.uuid4().hex[:8]}@example.com"
        r = s.post(f"{BASE_URL}/api/auth/register",
                   json={"email": email, "password": "secret123",
                         "name": "Test Partner", "company": "TestCo"},
                   timeout=20)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["email"] == email
        assert "password_hash" not in body
        # duplicate
        r2 = requests.post(f"{BASE_URL}/api/auth/register",
                           json={"email": email, "password": "secret123",
                                 "name": "X"}, timeout=20)
        assert r2.status_code == 400

    def test_logout_clears_cookies(self):
        s = requests.Session()
        r = s.post(f"{BASE_URL}/api/auth/login",
                   json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
                   timeout=20)
        assert r.status_code == 200
        r = s.post(f"{BASE_URL}/api/auth/logout", timeout=20)
        assert r.status_code == 200
        # /me should now fail
        r2 = s.get(f"{BASE_URL}/api/auth/me", timeout=20)
        assert r2.status_code == 401

    def test_me_unauth(self):
        r = requests.get(f"{BASE_URL}/api/auth/me", timeout=10)
        assert r.status_code == 401


# ---------- Applications ----------
class TestApplications:
    def test_list_apps(self, admin_session, created_app):
        r = admin_session.get(f"{BASE_URL}/api/applications", timeout=20)
        assert r.status_code == 200
        ids = [a["id"] for a in r.json()]
        assert created_app["id"] in ids

    def test_get_app(self, admin_session, created_app):
        r = admin_session.get(f"{BASE_URL}/api/applications/{created_app['id']}", timeout=20)
        assert r.status_code == 200
        body = r.json()
        assert body["id"] == created_app["id"]
        assert len(body["clients"]) == 2
        envs = {c["env"] for c in body["clients"]}
        assert envs == {"development", "production"}

    def test_update_redirect_uris_prod_https_required(self, admin_session, created_app):
        prod = next(c for c in created_app["clients"] if c["env"] == "production")
        # Reject http
        r = admin_session.put(
            f"{BASE_URL}/api/applications/{created_app['id']}/clients/{prod['client_id']}/redirect-uris",
            json={"redirect_uris": ["http://insecure.example.com/cb"]}, timeout=20)
        assert r.status_code == 400
        # Accept https
        r2 = admin_session.put(
            f"{BASE_URL}/api/applications/{created_app['id']}/clients/{prod['client_id']}/redirect-uris",
            json={"redirect_uris": ["https://test-mygenie.example.com/callback"]}, timeout=20)
        assert r2.status_code == 200
        assert r2.json()["redirect_uris"] == ["https://test-mygenie.example.com/callback"]

    def test_update_redirect_uris_dev_allows_http(self, admin_session, created_app):
        dev = next(c for c in created_app["clients"] if c["env"] == "development")
        r = admin_session.put(
            f"{BASE_URL}/api/applications/{created_app['id']}/clients/{dev['client_id']}/redirect-uris",
            json={"redirect_uris": ["http://localhost:3000/oauth/callback"]}, timeout=20)
        assert r.status_code == 200

    def test_app_unauth(self):
        r = requests.get(f"{BASE_URL}/api/applications", timeout=10)
        assert r.status_code == 401


# ---------- OAuth ----------
class TestOAuthFlow:
    def test_preview_invalid_client(self, admin_session):
        r = admin_session.get(f"{BASE_URL}/api/oauth/authorize/preview",
                              params={"client_id": "bogus", "redirect_uri": "x",
                                      "scope": "read_only", "state": "s"}, timeout=20)
        assert r.status_code == 404

    def test_preview_bad_redirect_uri(self, admin_session, created_app):
        dev = next(c for c in created_app["clients"] if c["env"] == "development")
        r = admin_session.get(f"{BASE_URL}/api/oauth/authorize/preview",
                              params={"client_id": dev["client_id"],
                                      "redirect_uri": "https://evil.com/cb",
                                      "scope": "read_only", "state": "s"}, timeout=20)
        assert r.status_code == 400

    def test_preview_invalid_scope(self, admin_session, created_app):
        dev = next(c for c in created_app["clients"] if c["env"] == "development")
        r = admin_session.get(f"{BASE_URL}/api/oauth/authorize/preview",
                              params={"client_id": dev["client_id"],
                                      "redirect_uri": dev["redirect_uris"][0],
                                      "scope": "totally_invalid", "state": "s"}, timeout=20)
        assert r.status_code == 400

    def test_preview_ok(self, admin_session, created_app):
        dev = _fresh_dev_client(admin_session, created_app["id"])
        r = admin_session.get(f"{BASE_URL}/api/oauth/authorize/preview",
                              params={"client_id": dev["client_id"],
                                      "redirect_uri": dev["redirect_uris"][0],
                                      "scope": "read_write", "state": "abc123"}, timeout=20)
        assert r.status_code == 200
        body = r.json()
        assert body["application"]["name"] == created_app["name"]
        assert body["state"] == "abc123"
        assert body["client_env"] == "development"

    def test_full_oauth_token_flow(self, admin_session, created_app):
        """approve → token (auth_code) → token (refresh) → revoke and verify webhook."""
        dev = _fresh_dev_client(admin_session, created_app["id"])
        cid, csec = dev["client_id"], dev["client_secret"]
        ruri = dev["redirect_uris"][0]

        # 1) approve → code
        r = admin_session.post(f"{BASE_URL}/api/oauth/approve", json={
            "client_id": cid, "redirect_uri": ruri, "state": "state-xyz",
            "scope": "read_write",
            "submerchant_email": "TEST_sm@example.com",
            "submerchant_business": "TEST Sub Business",
            "mode": "test",
        }, timeout=20)
        assert r.status_code == 200, r.text
        approved = r.json()
        assert approved["state"] == "state-xyz"
        assert approved["code"]
        code = approved["code"]

        # 2) token with wrong client_secret → 401
        r_bad = requests.post(f"{BASE_URL}/api/oauth/token", json={
            "client_id": cid, "client_secret": "wrong",
            "grant_type": "authorization_code",
            "code": code, "redirect_uri": ruri,
        }, timeout=20)
        assert r_bad.status_code == 401

        # 3) token mismatch redirect_uri → 400
        r_mm = requests.post(f"{BASE_URL}/api/oauth/token", json={
            "client_id": cid, "client_secret": csec,
            "grant_type": "authorization_code",
            "code": code, "redirect_uri": "https://other.example.com/cb",
        }, timeout=20)
        assert r_mm.status_code == 400

        # 4) token success
        r_tok = requests.post(f"{BASE_URL}/api/oauth/token", json={
            "client_id": cid, "client_secret": csec,
            "grant_type": "authorization_code",
            "code": code, "redirect_uri": ruri,
        }, timeout=20)
        assert r_tok.status_code == 200, r_tok.text
        tok = r_tok.json()
        for k in ("access_token", "refresh_token", "public_token",
                  "razorpay_account_id", "expires_in", "token_type"):
            assert k in tok
        rzp_acc = tok["razorpay_account_id"]
        assert rzp_acc.startswith("acc_")

        # 5) reusing same code → 400
        r_dup = requests.post(f"{BASE_URL}/api/oauth/token", json={
            "client_id": cid, "client_secret": csec,
            "grant_type": "authorization_code",
            "code": code, "redirect_uri": ruri,
        }, timeout=20)
        assert r_dup.status_code == 400

        # 6) refresh token flow
        r_ref = requests.post(f"{BASE_URL}/api/oauth/token", json={
            "client_id": cid, "client_secret": csec,
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"],
        }, timeout=20)
        assert r_ref.status_code == 200, r_ref.text
        refreshed = r_ref.json()
        assert refreshed["access_token"] != tok["access_token"]
        assert refreshed["refresh_token"] != tok["refresh_token"]

        # 7) old refresh_token now invalid
        r_old = requests.post(f"{BASE_URL}/api/oauth/token", json={
            "client_id": cid, "client_secret": csec,
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"],
        }, timeout=20)
        assert r_old.status_code == 400

        # store ids on class for next tests
        TestOAuthFlow._access_token = refreshed["access_token"]
        TestOAuthFlow._refresh_token = refreshed["refresh_token"]
        TestOAuthFlow._client_id = cid
        TestOAuthFlow._client_secret = csec
        TestOAuthFlow._account_id = rzp_acc

    def test_revoke_emits_webhook(self, admin_session):
        cid = TestOAuthFlow._client_id
        csec = TestOAuthFlow._client_secret
        access = TestOAuthFlow._access_token
        r = requests.post(f"{BASE_URL}/api/oauth/revoke", json={
            "client_id": cid, "client_secret": csec,
            "token_type_hint": "access_token", "token": access,
        }, timeout=20)
        assert r.status_code == 200
        # check webhook event recorded
        ev = admin_session.get(f"{BASE_URL}/api/webhooks/events", timeout=20)
        assert ev.status_code == 200
        events = ev.json()
        assert any(e["event"] == "account.app.authorization_revoked"
                   and e["account_id"] == TestOAuthFlow._account_id for e in events)


# ---------- Sub-merchants ----------
class TestSubMerchants:
    def test_list_includes_revoked(self, admin_session):
        r = admin_session.get(f"{BASE_URL}/api/submerchants", timeout=20)
        assert r.status_code == 200
        sms = r.json()
        # Find the revoked sub-merchant from prior test
        target = [sm for sm in sms if sm["razorpay_account_id"] == TestOAuthFlow._account_id]
        assert target, "Expected revoked sub-merchant in list"
        # sensitive tokens must be masked
        sm = target[0]
        assert "access_token_preview" in sm
        TestSubMerchants._sm_id_revoked = sm["id"]

    def test_revoked_payments_returns_403(self, admin_session):
        r = admin_session.get(
            f"{BASE_URL}/api/submerchants/{TestSubMerchants._sm_id_revoked}/payments", timeout=20)
        assert r.status_code == 403

    def test_active_submerchant_full_flow(self, admin_session, created_app):
        """Create a fresh sub-merchant with read_only scope and verify scope enforcement."""
        dev = _fresh_dev_client(admin_session, created_app["id"])
        cid, csec, ruri = dev["client_id"], dev["client_secret"], dev["redirect_uris"][0]

        # approve with read_only
        r = admin_session.post(f"{BASE_URL}/api/oauth/approve", json={
            "client_id": cid, "redirect_uri": ruri, "state": "s2",
            "scope": "read_only",
            "submerchant_email": "TEST_ro@example.com",
            "submerchant_business": "TEST RO Biz",
        }, timeout=20)
        assert r.status_code == 200
        code = r.json()["code"]
        r2 = requests.post(f"{BASE_URL}/api/oauth/token", json={
            "client_id": cid, "client_secret": csec,
            "grant_type": "authorization_code",
            "code": code, "redirect_uri": ruri,
        }, timeout=20)
        assert r2.status_code == 200
        acc = r2.json()["razorpay_account_id"]

        # find sm_id
        sms = admin_session.get(f"{BASE_URL}/api/submerchants", timeout=20).json()
        sm = next(s for s in sms if s["razorpay_account_id"] == acc)
        sm_id = sm["id"]

        # GET detail
        r_det = admin_session.get(f"{BASE_URL}/api/submerchants/{sm_id}", timeout=20)
        assert r_det.status_code == 200
        assert r_det.json()["business_name"] == "TEST RO Biz"

        # payments → seeds 5 mock entries
        r_pay = admin_session.get(f"{BASE_URL}/api/submerchants/{sm_id}/payments", timeout=20)
        assert r_pay.status_code == 200
        body = r_pay.json()
        assert body["count"] == 5
        assert len(body["items"]) == 5
        for p in body["items"]:
            assert p["id"].startswith("pay_")

        # orders empty
        r_o = admin_session.get(f"{BASE_URL}/api/submerchants/{sm_id}/orders", timeout=20)
        assert r_o.status_code == 200
        assert r_o.json()["count"] == 0

        # create order with read_only → 403
        r_co = admin_session.post(f"{BASE_URL}/api/submerchants/{sm_id}/orders",
                                  json={"amount": 50000, "currency": "INR",
                                        "receipt": "TEST_r1"}, timeout=20)
        assert r_co.status_code == 403

        # refresh
        r_rf = admin_session.post(f"{BASE_URL}/api/submerchants/{sm_id}/refresh", timeout=20)
        assert r_rf.status_code == 200

        # revoke
        r_rv = admin_session.post(f"{BASE_URL}/api/submerchants/{sm_id}/revoke", timeout=20)
        assert r_rv.status_code == 200

        # subsequent payments → 403
        r_pay2 = admin_session.get(f"{BASE_URL}/api/submerchants/{sm_id}/payments", timeout=20)
        assert r_pay2.status_code == 403

    def test_create_order_with_read_write(self, admin_session, created_app):
        dev = _fresh_dev_client(admin_session, created_app["id"])
        cid, csec, ruri = dev["client_id"], dev["client_secret"], dev["redirect_uris"][0]
        r = admin_session.post(f"{BASE_URL}/api/oauth/approve", json={
            "client_id": cid, "redirect_uri": ruri, "state": "s3",
            "scope": "read_write",
            "submerchant_email": "TEST_rw@example.com",
            "submerchant_business": "TEST RW Biz",
        }, timeout=20)
        code = r.json()["code"]
        r2 = requests.post(f"{BASE_URL}/api/oauth/token", json={
            "client_id": cid, "client_secret": csec,
            "grant_type": "authorization_code",
            "code": code, "redirect_uri": ruri,
        }, timeout=20)
        acc = r2.json()["razorpay_account_id"]
        sms = admin_session.get(f"{BASE_URL}/api/submerchants", timeout=20).json()
        sm_id = next(s["id"] for s in sms if s["razorpay_account_id"] == acc)
        r_co = admin_session.post(f"{BASE_URL}/api/submerchants/{sm_id}/orders",
                                  json={"amount": 50000, "currency": "INR",
                                        "receipt": "TEST_rw_order"}, timeout=20)
        assert r_co.status_code == 200
        order = r_co.json()
        assert order["amount"] == 50000
        assert order["status"] == "created"


# ---------- Webhooks / Audit / Stats ----------
class TestWebhooksAuditStats:
    def test_webhook_endpoint_records_event(self, admin_session):
        # Use a known account_id from prior tests
        body = {"event": "payment.captured", "account_id": "acc_unknown_test",
                "contains": ["payment"], "payload": {"foo": "bar"}}
        r = requests.post(f"{BASE_URL}/api/webhooks/razorpay", json=body, timeout=20)
        assert r.status_code == 200

    def test_audit_logs_present(self, admin_session):
        r = admin_session.get(f"{BASE_URL}/api/audit-logs", timeout=20)
        assert r.status_code == 200
        logs = r.json()
        # Created apps + oauth flows should have generated entries
        kinds = {l["action"] for l in logs} if logs and "action" in logs[0] else \
                {l.get("event") or l.get("type") or l.get("kind") for l in logs}
        assert len(logs) > 0

    def test_dashboard_stats(self, admin_session):
        r = admin_session.get(f"{BASE_URL}/api/dashboard/stats", timeout=20)
        assert r.status_code == 200
        s = r.json()
        for k in ("applications", "submerchants_total", "submerchants_active",
                  "submerchants_revoked", "webhook_events", "audit_events"):
            assert k in s
            assert isinstance(s[k], int)
        assert s["applications"] >= 1
        assert s["submerchants_total"] >= 1
