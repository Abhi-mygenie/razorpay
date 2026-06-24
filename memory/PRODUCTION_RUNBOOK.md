# Production Runbook — myGenie Partners

**Version:** 1.0 (post CR-001)
**Audience:** DevOps + Engineering leads going live with real Razorpay credentials

---

## 1. Pre-flight checklist

Before flipping `RAZORPAY_MODE=live`, confirm all of the following are ready:

- [ ] **Razorpay Partner account approved** (Owner user identified)
- [ ] **OAuth Application created** on Razorpay Partner Dashboard with:
  - [ ] Production redirect URI = `https://<your-prod-domain>/oauth/callback` (must be HTTPS)
  - [ ] Webhook URL = `https://<your-prod-domain>/api/webhooks/razorpay`
  - [ ] Logo + name + website filled in
- [ ] **Production domain has valid SSL** (verified via `curl -I https://<domain>`)
- [ ] **Razorpay webhook secret generated** in Partner Dashboard → Webhooks → Settings
- [ ] **Production MongoDB instance** provisioned with daily backups and replica set
- [ ] **Razorpay webhook source IPs whitelisted** at ingress (Razorpay publishes these on their docs)
- [ ] **FERNET_KEY backed up** in a password manager / Secrets Manager (losing it = losing all stored tokens)

---

## 2. Environment variable migration

### 2.1 Generate a production FERNET_KEY (do NOT reuse dev)
```bash
python /app/backend/scripts/generate_fernet_key.py
# Copy the printed key
```

### 2.2 Update production `/app/backend/.env`
```bash
# CHANGED — flip mode
RAZORPAY_MODE="live"

# UNCHANGED — Razorpay public endpoints
RAZORPAY_AUTH_BASE="https://auth.razorpay.com"
RAZORPAY_API_BASE="https://api.razorpay.com"

# FILLED — paste real values from Razorpay Partner Dashboard
RAZORPAY_CLIENT_ID_DEV="<from-razorpay-dev-client>"
RAZORPAY_CLIENT_SECRET_DEV="<from-razorpay-dev-client>"
RAZORPAY_CLIENT_ID_PROD="<from-razorpay-prod-client>"
RAZORPAY_CLIENT_SECRET_PROD="<from-razorpay-prod-client>"

# FILLED — from Razorpay Partner Dashboard → Webhooks
RAZORPAY_WEBHOOK_SECRET="<from-razorpay-webhook-settings>"

# CHANGED — rotate from dev value
FERNET_KEY="<new-prod-key-from-step-2.1>"
JWT_SECRET="<new-64-char-hex>"
ADMIN_EMAIL="<your-real-admin-email>"
ADMIN_PASSWORD="<strong-prod-password>"

# CHANGED — your production domain
FRONTEND_URL="https://<your-prod-domain>"

# CHANGED — production database
MONGO_URL="<your-prod-mongo-connection-string>"
DB_NAME="mygenie_partners_prod"
```

### 2.3 Verify settings load cleanly
```bash
cd /app/backend && python -c "from config import get_settings; s = get_settings(); print(f'Mode: {s.razorpay_mode}, Auth: {s.razorpay_auth_base}, Webhook signing: {bool(s.razorpay_webhook_secret)}')"
```
Expected output:
```
Mode: live, Auth: https://auth.razorpay.com, Webhook signing: True
```

If you see `RuntimeError: RAZORPAY_MODE=live but the following env vars are empty: ...` — fix the missing vars before proceeding.

---

## 3. Data migration

### 3.1 Encrypt existing plaintext tokens (only needed once)
```bash
python /app/backend/scripts/migrate_encrypt_tokens.py
```
Expected output:
```
Migration complete:
  submerchants: <N>
  clients: <N>
  skipped: 0
```
**Safe to re-run** — script is idempotent. Already-encrypted rows are skipped.

### 3.2 Verify encryption in DB
```bash
mongosh "$MONGO_URL/$DB_NAME"
> db.submerchants.findOne({}, {access_token: 1, refresh_token: 1})
```
Both fields must start with `gAAAAA` (Fernet token header). If not, run step 3.1 again.

---

## 4. Deployment steps

### 4.1 Backend
```bash
# In your deployment pipeline:
1. Pull latest code
2. pip install -r /app/backend/requirements.txt
3. Update /app/backend/.env (step 2.2)
4. Run migration (step 3.1) — first deploy only
5. sudo supervisorctl restart backend
6. tail -f /var/log/supervisor/backend.err.log
```

Expected boot log:
```
mygenie.config - INFO - Settings loaded: razorpay_mode=live, auth_base=https://auth.razorpay.com, webhook_signing=enabled
mygenie - INFO - myGenie Partners backend started. Mode=live, Frontend=https://<your-domain>
mygenie.razorpay_client - INFO - Razorpay client: LIVE (auth_base=https://auth.razorpay.com, api_base=https://api.razorpay.com)
```

### 4.2 Frontend
```bash
# In your deployment pipeline:
1. Update /app/frontend/.env with REACT_APP_BACKEND_URL=https://<your-prod-domain>
2. yarn build
3. Serve /app/frontend/build/ from your CDN / static host
```

No frontend code changes needed for go-live — the UI auto-detects `live` mode from `/api/config`.

---

## 5. Smoke tests (run after deployment)

```bash
PROD="https://<your-prod-domain>"

# 1. Config endpoint exposes live mode
curl -s $PROD/api/config | jq .
# Expected: razorpay_mode = "live"

# 2. Login works
curl -s -c /tmp/c.txt -X POST $PROD/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"<your-admin>","password":"<your-password>"}'

# 3. Mock-only endpoints return 404 in live mode
curl -s "$PROD/api/oauth/authorize/preview?client_id=x&redirect_uri=y&scope=z&state=w"
# Expected: {"detail":"Endpoint unavailable in live mode"}

# 4. Webhook rejects unsigned requests
curl -s -X POST $PROD/api/webhooks/razorpay \
  -H "Content-Type: application/json" -d '{"event":"test"}'
# Expected: {"detail":"Invalid webhook signature"}

# 5. UI dashboard loads
curl -s -I $PROD/dashboard
# Expected: 200 OK
```

---

## 6. Real-world flow validation (with Razorpay sandbox sub-merchant)

1. Login to myGenie Partners as admin
2. Go to **Applications** → create an app (its client_id/secret will be the Razorpay-generated ones from `.env`, see note below)
3. Go to **Authorize URL Builder** → copy the generated URL → open in incognito
4. URL should point to `https://auth.razorpay.com/authorize?...`
5. Log in as a Razorpay test sub-merchant → approve consent
6. Razorpay redirects to `https://<your-domain>/oauth/callback?code=...&state=...`
7. Callback page exchanges code → sub-merchant appears in **Sub-merchants** list
8. Click sub-merchant → **Payments** tab should fetch real payment list from Razorpay
9. Try **Create Order** → real order created in Razorpay
10. Revoke from Razorpay Partner Dashboard → webhook fires → sub-merchant status updates to `revoked`

**⚠️ Note on Applications**: In live mode, the `client_id` / `client_secret` you create in myGenie's "Create Application" flow are randomly generated by us — they do **not** correspond to Razorpay applications. You have two options:

- **Option A** (recommended): Disable the in-app Application creation in live mode and seed your real Razorpay applications into MongoDB once via a script using `RAZORPAY_CLIENT_ID_PROD` env vars.
- **Option B**: Allow continued in-app creation but use the env-provided creds in `LiveRazorpayClient.exchange_code` instead of the per-row stored secret. (Requires a small follow-up code change in CR-002.)

This is the **one open question for CR-002** — see "Open items" below.

---

## 7. Rollback

If go-live fails:
```bash
# 1. Flip back to mock
echo 'RAZORPAY_MODE="mock"' >> /app/backend/.env  # overrides earlier value

# 2. Restart
sudo supervisorctl restart backend

# 3. Existing encrypted tokens stay encrypted — no data loss
# 4. Submit a bug report with relevant log lines from /var/log/supervisor/backend.err.log
```

Rolling back is **safe and reversible** because:
- Database schema is identical between modes
- Encrypted tokens stay encrypted (mock mode also reads them via decrypt())
- No destructive migrations were performed

---

## 8. Monitoring & alerting recommendations

| Signal | Threshold | Action |
|---|---|---|
| `RazorpayConnectionError` log entries | >5/min | Page on-call — Razorpay outage or network issue |
| Sub-merchants with `expires_at` < now + 14 days | any | Trigger CR-004 auto-refresh job (or alert) |
| `Invalid webhook signature` 401s | >10/min | Possible attack OR webhook secret rotated on Razorpay side — verify |
| `oauth.token.revoked` audit events spike | >baseline×3 | Sub-merchants disconnecting en-masse — investigate |
| Backend memory usage | >500MB | OOM risk — scale up or investigate |
| Failed login attempts | >100/min | Brute-force attack — tighten rate limits |

---

## 9. Common failures & fixes

| Symptom | Likely cause | Fix |
|---|---|---|
| Boot fails with `RAZORPAY_MODE=live but the following env vars are empty` | Missing creds | Fill them in `.env` |
| All sub-merchant tokens unreadable | `FERNET_KEY` rotated without migration | Restore previous key from backup, run `migrate_encrypt_tokens.py` |
| Webhook returns 401 in production | Wrong `RAZORPAY_WEBHOOK_SECRET` | Re-copy from Razorpay Partner Dashboard |
| Frontend authorize URL still points to `localhost/oauth/authorize` | Browser cached `/api/config` | Hard refresh; check `/api/config` returns `razorpay_mode=live` |
| `429 Too many failed attempts` on legitimate login | Brute-force lockout | Run `mongosh > db.login_attempts.deleteMany({})` to clear |
| `400 Invalid or used authorization code` | Code expired (10min TTL) or partner re-tried with same code | Restart OAuth flow from Authorize URL Builder |

---

## 10. Key rotation procedures

### 10.1 Rotate `FERNET_KEY`
```bash
# 1. Generate new key
NEW_KEY=$(python /app/backend/scripts/generate_fernet_key.py | head -1)

# 2. Re-encrypt all rows with the new key (write a custom script — not provided in CR-001)
#    Step-by-step:
#    a. Read row, decrypt with OLD key
#    b. Encrypt with NEW key
#    c. Update row

# 3. Swap key in .env
# 4. Restart backend
```

### 10.2 Rotate `JWT_SECRET`
- All currently-issued sessions become invalid
- Users must log in again
- Schedule during low-traffic window

### 10.3 Rotate `RAZORPAY_CLIENT_SECRET_*`
- Update from Razorpay Partner Dashboard
- Replace value in `.env`
- Restart backend
- Existing sub-merchant tokens remain valid (they were issued by previous secret but are independent)

---

## 11. Open items for CR-002 (Live cutover)

- Decide Application-management strategy (Option A vs B in §6 note)
- Add proactive token refresh scheduler (CR-004)
- Rate limiting on `/auth/login` and `/oauth/token` (CR-003)
- Verify Razorpay webhook IP whitelist at production ingress
- Smoke-test full sandbox flow before flipping production traffic

---

## 12. Support contacts

- Razorpay Partner Support: partners@razorpay.com
- myGenie Engineering: (your team's email)
- Incident war room: (your team's Slack channel)
