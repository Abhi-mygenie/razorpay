# myGenie Partners — Razorpay OAuth Partner Dashboard

## Original problem statement
Build a production-grade partner dashboard implementing Razorpay's OAuth integration (https://razorpay.com/docs/build/llm-docs/partners/technology-partners/onboard-businesses/integrate-oauth/integration-steps.md).

## User choices
- App type: Partner Dashboard (production-grade)
- Mock OAuth implementation (swappable to live Razorpay later)
- Auth: JWT email/password (httpOnly cookies)
- Brand: myGenie — orange primary `#FF6B00`, green secondary `#10B981`

## User personas
- **Owner partner** — registers a workspace, creates OAuth applications, builds authorize URLs, monitors connections, processes payments on sub-merchants' behalf.
- **Sub-merchant** — visits the authorize URL, sees a Razorpay-style consent screen, approves/denies access.

## Architecture
- **Backend**: FastAPI + Motor (MongoDB) — modular routers (auth, applications, oauth, submerchants, webhooks/audit)
- **Frontend**: React 19 + react-router-dom + Tailwind + shadcn/ui + Phosphor Icons; Cabinet Grotesk + Satoshi fonts via Fontshare
- **OAuth Mock Engine**: `/api/oauth/{authorize/preview, approve, deny, token, revoke}` mirrors Razorpay's spec exactly so swapping the host (`auth.razorpay.com`) later is trivial

## What's been implemented (2026-05-06)

### Backend
- ✅ JWT auth (bcrypt + httpOnly cookies, brute-force protection, admin seeding)
- ✅ Applications CRUD with auto-generated dev + prod clients (HTTPS enforcement on prod)
- ✅ OAuth: authorize/preview, approve, deny, token (authorization_code + refresh_token grants), revoke
- ✅ Sub-merchant store: scoped tokens, public_token, expiry tracking, status (active/expired/revoked)
- ✅ Mock payments (auto-seeded 5 rows) and orders (created on demand)
- ✅ Scope enforcement: `read_write` required for create-order
- ✅ Webhook receiver `POST /api/webhooks/razorpay`; auto-fires `account.app.authorization_revoked` on revoke
- ✅ Audit log of every OAuth event
- ✅ Dashboard stats endpoint
- ✅ MongoDB indexes (incl. TTL on oauth_codes and password_reset_tokens)

### Frontend
- ✅ Login (orange brand panel + form), Register, ProtectedRoute, AuthContext
- ✅ Sidebar layout with Phosphor icons, Cabinet Grotesk display font
- ✅ Dashboard with stat cards + connected-sub-merchants list + activity timeline
- ✅ Applications grid + Create modal + detail page (reveal/copy client_secret, edit redirect URIs)
- ✅ Authorize URL Builder (scope checkboxes, regen state, live preview, cURL snippet)
- ✅ Mock /oauth/authorize consent screen (Razorpay-style, with editable mock sub-merchant identity + mode selector)
- ✅ /oauth/callback page that auto-exchanges code for tokens and routes to sub-merchant detail
- ✅ Sub-merchants list + detail (payments/orders tabs, refresh/revoke, create-order modal, Checkout demo modal showing `public_token` Razorpay JS snippet)
- ✅ Webhooks events page + Audit log timeline

## Test coverage
- 24/24 backend pytest tests passing (100%)
- Frontend e2e via Playwright: 95% (only low-priority data-testid gap on Create App modal inputs)
- File: `/app/backend/tests/test_mygenie_partners.py`

## Auth credentials
Auto-seeded admin: **admin@mygenie.in / admin123**

## Backlog / Next priorities

### P1
- Real Razorpay OAuth swap-in: replace `${origin}/oauth/authorize` and `/api/oauth/token` with `auth.razorpay.com` once partner has live credentials. Code is structured to make this a one-line config change.
- Email verification on register
- Password reset (forgot-password endpoint scaffolded in playbook, not wired yet)
- Webhook signature verification (real Razorpay sends `X-Razorpay-Signature`)

### P2
- Per-application analytics (total volume processed, success rate, top payment methods)
- Bulk export of audit log to CSV
- Revoke confirmation with optional reason text
- Sub-merchant search & filter by mode/scope/status

### P3
- Multi-user partner workspaces (invite teammates with restricted roles)
- Real-time websocket updates for new webhook events
- Branded sub-merchant onboarding link with custom logo upload

## Files of note
- Backend: `/app/backend/{server.py, auth.py, models.py, db.py, audit.py, apps_router.py, oauth_router.py, submerchants_router.py, webhooks_router.py}`
- Frontend pages: `/app/frontend/src/pages/{Login, Register, Dashboard, Applications, ApplicationDetail, AuthorizeBuilder, OAuthAuthorize, OAuthCallback, SubMerchants, SubMerchantDetail, Webhooks, AuditLog}.jsx`
- Design guidelines: `/app/design_guidelines.json`
- Test credentials: `/app/memory/test_credentials.md`
