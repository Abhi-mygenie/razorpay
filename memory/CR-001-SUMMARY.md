# CR-001 Implementation Summary

**Status:** ✅ Completed 2026-05-06
**Engineer:** E1
**Scope:** Refactor mock-hardcoded Razorpay integration to fully env-driven architecture

---

## What changed

### New files (8)
- `/app/backend/config.py` — centralized settings loader, validates live-mode creds on boot
- `/app/backend/crypto_utils.py` — Fernet encrypt/decrypt helpers (backward-compatible)
- `/app/backend/razorpay_client.py` — Protocol + MockClient + LiveClient implementations
- `/app/backend/scripts/generate_fernet_key.py` — one-time key generator
- `/app/backend/scripts/migrate_encrypt_tokens.py` — idempotent token encryption migration
- `/app/memory/PRODUCTION_RUNBOOK.md` — comprehensive go-live runbook
- `/app/memory/CR-001-SUMMARY.md` — this file

### Files modified
- `.env` — 7 new vars added, 2 dead vars removed, FERNET_KEY generated
- `server.py` — wired settings loader, added `GET /api/config`, removed direct os.environ access
- `auth.py` — uses `get_settings()` instead of `os.environ`
- `db.py` — uses `get_settings()` for Mongo URL + DB name
- `apps_router.py` — encrypts `client_secret` on write, decrypts on read
- `oauth_router.py` — full rewrite as thin delegator to `RazorpayClient`
- `submerchants_router.py` — full rewrite as thin delegator + token encryption
- `webhooks_router.py` — added HMAC-SHA256 signature verification
- `AuthorizeBuilder.jsx` — reads `auth_base` from `/api/config`, switches per mode
- `App.js` — conditionally mounts `/oauth/authorize` route only in mock mode
- `api.js` — added `getServerConfig()` with caching

## Key behaviors

### Mock mode (default, current behavior preserved)
- Authorize URL → `{frontend}/oauth/authorize`
- Code exchange → local mock JWT generation
- Payments → seeded mock data on first read
- Webhook → accepts unsigned payloads

### Live mode (one-line flip via `RAZORPAY_MODE=live`)
- Authorize URL → `https://auth.razorpay.com/authorize`
- Code exchange → `POST https://auth.razorpay.com/token` via httpx
- Payments → `GET https://api.razorpay.com/v1/payments` via httpx
- Webhook → HMAC-SHA256 signature required
- Mock-only routes (`/oauth/approve`, `/oauth/deny`, `/oauth/authorize/preview`) return 404
- Boot fails fast if any Razorpay credential is missing

### Security improvements
- Sub-merchant `access_token` + `refresh_token` encrypted at rest (Fernet)
- Application `client_secret` encrypted at rest
- `/api/config` exposes only safe fields — no secrets ever leak
- Webhook signature validated when secret is set
- All `os.environ[...]` access centralized in `config.py`

## Verified end-to-end
- ✅ Mock mode: backend boots, full OAuth flow (preview → approve → token exchange) works
- ✅ Encryption: tokens in MongoDB start with `gAAAAA` (Fernet header)
- ✅ Live mode validation: empty creds → boot rejected with clear error message
- ✅ `/api/config` returns expected shape with no secrets
- ✅ Webhook accepts unsigned in mock mode
- ✅ All backend Python files compile, frontend lints cleanly
- ✅ Backward-compatible: existing plaintext tokens in DB still decrypt-as-passthrough (no data loss)

## Production go-live (CR-002 — deferred)
See `/app/memory/PRODUCTION_RUNBOOK.md` for the complete checklist.

**To flip to production:**
1. Fill 5 env vars (`RAZORPAY_CLIENT_ID_DEV/PROD`, `RAZORPAY_CLIENT_SECRET_DEV/PROD`, `RAZORPAY_WEBHOOK_SECRET`)
2. Rotate `FERNET_KEY` + `JWT_SECRET` to fresh production values
3. Set `RAZORPAY_MODE="live"`
4. Restart backend
5. **Zero code changes required.**

## Open items for next CRs
- **CR-002:** Real Razorpay live testing (needs your real credentials)
- **CR-003:** Rate limiting + structured logging + production hardening
- **CR-004:** Token auto-refresh background scheduler (avoid 90-day silent expiry)
- **CR-005:** Application management decision — env-driven single app vs in-app multi-app (see Runbook §6)
