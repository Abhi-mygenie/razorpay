"""Razorpay credentials integration probe.

Calls https://auth.razorpay.com/token with the configured DEV credentials and a
deliberately-fake authorization code. We expect Razorpay to respond with an
authorization-related error (invalid_grant / unauthorized_code / etc.) which
proves the credentials themselves are accepted — without us actually triggering
a real OAuth flow.

Decision matrix:
  - Razorpay says "invalid_client"        → ❌ credentials are WRONG. Stop CR-002.
  - Razorpay says "invalid_grant" / similar → ✅ credentials are GOOD.
  - Network failure / 5xx                 → ⚠️ retry; possibly Razorpay outage.

Usage:
    python /app/backend/scripts/probe_razorpay_credentials.py
"""
import json
import sys
from pathlib import Path
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from config import get_settings  # noqa: E402


def probe():
    s = get_settings()
    dev = s.razorpay_client_creds["development"]
    if not dev["client_id"] or not dev["client_secret"]:
        print("❌ FAIL: RAZORPAY_CLIENT_ID_DEV or RAZORPAY_CLIENT_SECRET_DEV is empty in .env")
        return 1

    url = f"{s.razorpay_auth_base}/token"
    # Razorpay codes are ~326 chars: 'def502' prefix + 320 hex chars (Laravel Passport format).
    # Using a too-short fake code triggers misleading "Client authentication failed" error.
    fake_code = "def502" + ("0" * 320)
    payload = {
        "client_id": dev["client_id"],
        "client_secret": dev["client_secret"],
        "grant_type": "authorization_code",
        "redirect_uri": "https://razorpay-oauth-1.preview.emergentagent.com/oauth/callback",
        "code": fake_code,
        "mode": "test",
    }
    print(f"→ Probing {url} with client_id={dev['client_id']}")
    try:
        r = httpx.post(url, json=payload, timeout=15.0,
                       headers={"Content-type": "application/json"})
    except httpx.ConnectError as e:
        print(f"❌ NETWORK FAIL: Cannot reach Razorpay: {e}")
        return 2
    except httpx.TimeoutException as e:
        print(f"❌ TIMEOUT: Razorpay didn't respond in 15s: {e}")
        return 2

    print(f"← HTTP {r.status_code}")
    try:
        body = r.json()
        print(f"← Body: {json.dumps(body, indent=2)}")
    except Exception:
        body = {}
        print(f"← Raw: {r.text[:500]}")

    # Interpret the response
    err_code = ""
    err_desc = ""
    if isinstance(body, dict):
        if "error" in body:
            e = body["error"]
            if isinstance(e, dict):
                err_code = (e.get("code") or "").lower()
                err_desc = e.get("description") or e.get("message") or ""
            elif isinstance(e, str):
                err_code = e.lower()
        err_desc = err_desc or body.get("error_description", "") or body.get("message", "")

    indicators_credentials_bad = ["invalid_client", "unauthorized_client", "client_authentication_failed",
                                  "client authentication failed", "invalid client"]
    indicators_credentials_good = ["invalid_grant", "invalid_code", "invalid_request",
                                   "authorization_code", "bad_request_error",
                                   "the authorization code is invalid",
                                   "cannot decrypt the authorization code",
                                   "cannot decrypt"]

    text_blob = f"{err_code} {err_desc}".lower()

    if any(bad in text_blob for bad in indicators_credentials_bad):
        print("\n❌ CREDENTIALS REJECTED")
        print(f"   Razorpay says: {err_desc or err_code}")
        print("   → Stop CR-002. Verify RAZORPAY_CLIENT_ID_DEV and RAZORPAY_CLIENT_SECRET_DEV exactly match Razorpay's dev client.")
        return 3

    if any(good in text_blob for good in indicators_credentials_good):
        print("\n✅ CREDENTIALS ACCEPTED by Razorpay")
        print(f"   Razorpay rejected the fake code (expected): {err_desc or err_code}")
        print("   → Safe to proceed with Phase B (seed application).")
        return 0

    # Inconclusive
    if 200 <= r.status_code < 300:
        print("\n⚠️ UNEXPECTED SUCCESS — Razorpay returned 2xx for a fake code. Inspect response above.")
        return 4

    print("\n⚠️ INCONCLUSIVE — Razorpay's response doesn't match known patterns.")
    print(f"   Treat with caution. Check the raw response and Razorpay's error docs.")
    return 5


if __name__ == "__main__":
    sys.exit(probe())
