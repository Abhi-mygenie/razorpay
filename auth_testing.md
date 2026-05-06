# Auth Testing Playbook — myGenie Partners

## Admin
- Email: admin@mygenie.in
- Password: admin123

## Mongo Verification
```
mongosh
use mygenie_partners
db.users.find({role: "owner"}).pretty()
```
Verify bcrypt hash starts with `$2b$`.
Indexes: users.email (unique), login_attempts.identifier, password_reset_tokens.expires_at (TTL).

## API Smoke Test
```
curl -c /tmp/c.txt -X POST http://localhost:8001/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"admin@mygenie.in","password":"admin123"}'
curl -b /tmp/c.txt http://localhost:8001/api/auth/me
```
Login → returns user JSON + sets `access_token` and `refresh_token` cookies.
`/me` → returns same user via cookies.
