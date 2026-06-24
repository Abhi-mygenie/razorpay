"""CR-001 refactor regression tests.

Covers the env-driven architecture changes:
1. GET /api/config — public, no secrets
2. Encryption-at-rest for sub-merchant tokens + client_secret
3. API responses still expose plaintext tokens (decrypted)
4. Webhook signature toggle (mock mode passes through, signature_valid=null)
5. Mock-only route guards (code inspection)
6. Backward compatibility with plaintext (pre-refactor) tokens
7. config.py live-mode validation rejects empty creds
"""
import os
import sys
import uuid
import asyncio
import importlib
import requests
import pytest

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://razorpay-oauth-1.preview.emergentagent.com").rstrip("/")
ADMIN_EMAIL = "admin@mygenie.in"
ADMIN_PASSWORD = "admin123"

# Allow importing backend modules for direct Mongo + config tests
sys.path.insert(0, "/app/backend")


@pytest.fixture(scope="module")
def admin_session():
    s = requests.Session()
    r = s.post(f"{BASE_URL}/api/auth/login",
               json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, timeout=20)
    assert r.status_code == 200, r.text
    return s


# ---------- 1. /api/config ----------
class TestPublicConfig:
    def test_config_public_no_auth_required(self):
        r = requests.get(f"{BASE_URL}/api/config", timeout=10)
        assert r.status_code == 200
        body = r.json()
        # Required keys
        for k in ("razorpay_mode", "razorpay_auth_base", "frontend_url", "features"):
            assert k in body, f"missing {k}"
        assert body["razorpay_mode"] == "mock"
        assert body["razorpay_auth_base"].startswith("http")
        assert body["features"]["mock_consent_screen"] is True
        assert body["features"]["webhook_signature_required"] is False

    def test_config_never_exposes_secrets(self):
        r = requests.get(f"{BASE_URL}/api/config", timeout=10)
        text = r.text.lower()
        for forbidden in ("client_secret", "fernet", "jwt_secret", "mongo", "admin_password",
                          "razorpay_client_secret"):
            assert forbidden not in text, f"Config leaks {forbidden!r}: {r.text}"


# ---------- 2 & 3. Encryption-at-rest + decrypted API response ----------
class TestEncryptionAtRest:
    """Create a new sub-merchant via OAuth and verify DB ciphertext + API plaintext."""

    @pytest.fixture(scope="class")
    def fresh_submerchant(self, admin_session):
        # Create application
        app_payload = {
            "name": f"TEST_CR001_App_{uuid.uuid4().hex[:6]}",
            "website": "https://cr001.example.com",
            "redirect_uris": ["https://cr001.example.com/cb"],
            "webhook_url": "https://cr001.example.com/wh",
        }
        r = admin_session.post(f"{BASE_URL}/api/applications", json=app_payload, timeout=20)
        assert r.status_code == 200, r.text
        app = r.json()
        dev = next(c for c in app["clients"] if c["env"] == "development")
        cid, csec, ruri = dev["client_id"], dev["client_secret"], dev["redirect_uris"][0]

        # Verify plaintext client_secret returned (one-time view)
        assert csec and not csec.startswith("gAAAAA"), "client_secret in API must be plaintext"

        # OAuth approve → token
        ap = admin_session.post(f"{BASE_URL}/api/oauth/approve", json={
            "client_id": cid, "redirect_uri": ruri, "state": "cr001-state",
            "scope": "read_write",
            "submerchant_email": "TEST_cr001@example.com",
            "submerchant_business": "TEST CR001 Biz",
        }, timeout=20).json()

        tok = requests.post(f"{BASE_URL}/api/oauth/token", json={
            "client_id": cid, "client_secret": csec,
            "grant_type": "authorization_code",
            "code": ap["code"], "redirect_uri": ruri,
        }, timeout=20).json()

        # API response gives plaintext tokens
        assert "access_token" in tok and not tok["access_token"].startswith("gAAAAA")
        assert "refresh_token" in tok and not tok["refresh_token"].startswith("gAAAAA")

        yield {"app_id": app["id"], "client_id": cid, "client_secret": csec,
               "account_id": tok["razorpay_account_id"],
               "plain_access": tok["access_token"], "plain_refresh": tok["refresh_token"]}

        # Teardown
        admin_session.delete(f"{BASE_URL}/api/applications/{app['id']}", timeout=20)

    def test_db_tokens_encrypted_with_fernet_prefix(self, fresh_submerchant):
        """Query MongoDB directly: tokens must start with gAAAAA."""
        from motor.motor_asyncio import AsyncIOMotorClient
        mongo_url = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
        db_name = os.environ.get("DB_NAME", "mygenie_partners")

        async def check():
            client = AsyncIOMotorClient(mongo_url)
            try:
                db = client[db_name]
                sm = await db.submerchants.find_one(
                    {"razorpay_account_id": fresh_submerchant["account_id"]})
                assert sm is not None, "Sub-merchant not found in DB"
                assert sm["access_token"].startswith("gAAAAA"), \
                    f"access_token NOT encrypted at rest: {sm['access_token'][:20]}"
                assert sm["refresh_token"].startswith("gAAAAA"), \
                    f"refresh_token NOT encrypted at rest: {sm['refresh_token'][:20]}"
                # also check client_secret encryption
                cl = await db.clients.find_one({"client_id": fresh_submerchant["client_id"]})
                assert cl["client_secret"].startswith("gAAAAA"), \
                    f"client_secret NOT encrypted at rest: {cl['client_secret'][:20]}"
            finally:
                client.close()

        asyncio.run(check())

    def test_api_returns_plaintext_for_ui(self, admin_session, fresh_submerchant):
        """Submerchant detail + applications endpoint return DECRYPTED values."""
        sms = admin_session.get(f"{BASE_URL}/api/submerchants", timeout=20).json()
        sm = next(s for s in sms if s["razorpay_account_id"] == fresh_submerchant["account_id"])
        # preview is a short masked form — must not be the Fernet ciphertext
        assert "access_token_preview" in sm
        assert not sm.get("access_token_preview", "").startswith("gAAAAA")

        # Application clients GET returns plaintext client_secret
        a = admin_session.get(f"{BASE_URL}/api/applications/{fresh_submerchant['app_id']}",
                              timeout=20).json()
        for c in a["clients"]:
            assert c.get("client_secret"), "client_secret missing"
            assert not c["client_secret"].startswith("gAAAAA"), \
                f"client_secret returned encrypted! {c['client_secret'][:20]}"

    def test_payments_work_with_encrypted_storage(self, admin_session, fresh_submerchant):
        sms = admin_session.get(f"{BASE_URL}/api/submerchants", timeout=20).json()
        sm_id = next(s["id"] for s in sms if s["razorpay_account_id"] == fresh_submerchant["account_id"])
        r = admin_session.get(f"{BASE_URL}/api/submerchants/{sm_id}/payments", timeout=20)
        assert r.status_code == 200
        assert r.json()["count"] == 5


# ---------- 4. Webhook signature toggle ----------
class TestWebhookSignature:
    def test_mock_mode_accepts_unsigned_webhook(self, admin_session):
        # Use an existing sub-merchant's account_id so the event is scoped to the admin partner
        sms = admin_session.get(f"{BASE_URL}/api/submerchants", timeout=20).json()
        assert sms, "Need at least one sub-merchant to test webhook routing"
        acct = sms[0]["razorpay_account_id"]

        unique = uuid.uuid4().hex[:8]
        body = {"event": "payment.captured", "account_id": acct,
                "contains": ["payment"], "payload": {"marker": unique}}
        r = requests.post(f"{BASE_URL}/api/webhooks/razorpay", json=body, timeout=20)
        assert r.status_code == 200
        assert r.json() == {"ok": True}

        # Verify webhook_events row has signature_valid=null in mock mode
        events = admin_session.get(f"{BASE_URL}/api/webhooks/events", timeout=20).json()
        matched = [e for e in events if (e.get("payload") or {}).get("marker") == unique]
        assert matched, "Webhook event not recorded"
        assert matched[0]["signature_valid"] is None, \
            f"Expected signature_valid=null in mock mode, got {matched[0]['signature_valid']}"


# ---------- 5. Mock-only route guard (code inspection) ----------
class TestMockGuardsExistInCode:
    def test_oauth_router_guards_present(self):
        src = open("/app/backend/oauth_router.py").read()
        # Each mock-only handler must check razorpay_mode != "mock"
        for handler_name in ("authorize_preview", "approve", "deny"):
            # find handler block (rough check — substring presence)
            assert handler_name in src
        # Expect at least 3 guard lines
        guard_count = src.count('razorpay_mode != "mock"')
        assert guard_count >= 3, \
            f"Expected >=3 mock-mode guards in oauth_router.py, found {guard_count}"


# ---------- 6. Backward compatibility — plaintext tokens decrypt to themselves ----------
class TestBackwardCompat:
    def test_decrypt_passes_plaintext_through(self):
        """The decrypt() helper must leave non-Fernet strings unchanged."""
        # Ensure backend .env is loaded since prior monkeypatch tests reloaded config
        from dotenv import load_dotenv
        load_dotenv("/app/backend/.env", override=True)
        import config as cfg
        importlib.reload(cfg)
        import crypto_utils
        importlib.reload(crypto_utils)
        from crypto_utils import decrypt, is_encrypted, encrypt
        plaintext_legacy = "rzp_test_plain_legacy_token"
        assert not is_encrypted(plaintext_legacy)
        assert decrypt(plaintext_legacy) == plaintext_legacy
        # round-trip
        ct = encrypt(plaintext_legacy)
        assert is_encrypted(ct)
        assert decrypt(ct) == plaintext_legacy

    def test_existing_plaintext_submerchant_payments_work(self, admin_session):
        """Find a pre-existing sub-merchant (if any) and verify payments still work."""
        from motor.motor_asyncio import AsyncIOMotorClient
        mongo_url = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
        db_name = os.environ.get("DB_NAME", "mygenie_partners")

        async def find_plain_sm():
            client = AsyncIOMotorClient(mongo_url)
            try:
                db = client[db_name]
                async for sm in db.submerchants.find({"status": "active"}):
                    tok = sm.get("access_token", "")
                    if tok and not tok.startswith("gAAAAA"):
                        return sm["id"]
            finally:
                client.close()
            return None

        plain_id = asyncio.run(find_plain_sm())
        if not plain_id:
            pytest.skip("No legacy-plaintext sub-merchants in DB (all already encrypted)")
        r = admin_session.get(f"{BASE_URL}/api/submerchants/{plain_id}/payments", timeout=20)
        assert r.status_code == 200, \
            f"Legacy plaintext sub-merchant payments broke: {r.status_code} {r.text}"


# ---------- 7. config.py live-mode validation ----------
class TestConfigLiveValidation:
    def test_live_mode_with_empty_creds_raises(self, monkeypatch):
        """Run _build_settings() with RAZORPAY_MODE=live and empty creds → must raise."""
        # Set live mode + empty creds in a snapshot env
        monkeypatch.setenv("RAZORPAY_MODE", "live")
        monkeypatch.setenv("RAZORPAY_CLIENT_ID_DEV", "")
        monkeypatch.setenv("RAZORPAY_CLIENT_SECRET_DEV", "")
        monkeypatch.setenv("RAZORPAY_CLIENT_ID_PROD", "")
        monkeypatch.setenv("RAZORPAY_CLIENT_SECRET_PROD", "")
        # Ensure other required vars exist
        monkeypatch.setenv("FERNET_KEY", "do63jBEgInQaNKh_QSTqxnDVwC0CUV93C2Y6gb3-0j4=")
        monkeypatch.setenv("JWT_SECRET", "x" * 40)
        monkeypatch.setenv("MONGO_URL", "mongodb://localhost:27017")
        monkeypatch.setenv("DB_NAME", "test_db")

        import config as cfg
        importlib.reload(cfg)  # reload to clear lru_cache and re-read env
        with pytest.raises(RuntimeError) as exc:
            cfg._build_settings()
        msg = str(exc.value)
        assert "live" in msg.lower() and ("missing" in msg.lower() or "empty" in msg.lower())

    def test_invalid_mode_raises(self, monkeypatch):
        monkeypatch.setenv("RAZORPAY_MODE", "garbage")
        monkeypatch.setenv("FERNET_KEY", "do63jBEgInQaNKh_QSTqxnDVwC0CUV93C2Y6gb3-0j4=")
        monkeypatch.setenv("JWT_SECRET", "x" * 40)
        monkeypatch.setenv("MONGO_URL", "mongodb://localhost:27017")
        monkeypatch.setenv("DB_NAME", "test_db")
        import config as cfg
        importlib.reload(cfg)
        with pytest.raises(RuntimeError):
            cfg._build_settings()
