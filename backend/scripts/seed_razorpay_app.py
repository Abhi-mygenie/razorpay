"""Seed the live Razorpay Application (Option A from CR-002).

Reads RAZORPAY_CLIENT_*_DEV/PROD from .env and creates ONE application row +
TWO client rows (encrypted) in MongoDB. Idempotent: re-running upserts safely.

The application is attached to the first 'owner' user found in the DB (your admin).

Usage:
    python /app/backend/scripts/seed_razorpay_app.py
"""
import asyncio
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from db import get_db  # noqa: E402
from config import get_settings  # noqa: E402
from crypto_utils import encrypt  # noqa: E402
from models import now_iso  # noqa: E402

APP_NAME = "myGenie Production"
APP_WEBSITE = "https://razorpay-oauth-1.preview.emergentagent.com"
REDIRECT_URI = "https://razorpay-oauth-1.preview.emergentagent.com/oauth/callback"


async def main():
    db = get_db()
    s = get_settings()

    dev = s.razorpay_client_creds["development"]
    prod = s.razorpay_client_creds["production"]

    if not dev["client_id"] or not dev["client_secret"]:
        print("❌ FAIL: RAZORPAY_CLIENT_ID_DEV / RAZORPAY_CLIENT_SECRET_DEV are empty in .env")
        return 1

    # Find the owner user to attach the application to
    owner = await db.users.find_one({"role": "owner"}, {"_id": 0, "id": 1, "email": 1})
    if not owner:
        print("❌ FAIL: No owner user found. Start the backend at least once to seed admin.")
        return 1
    partner_id = owner["id"]
    print(f"→ Attaching application to owner: {owner['email']} ({partner_id})")

    # Upsert the application by name+partner_id (so re-running doesn't duplicate)
    app_row = await db.applications.find_one({"partner_id": partner_id, "name": APP_NAME}, {"_id": 0})
    if app_row:
        app_id = app_row["id"]
        print(f"  Application already exists: id={app_id}")
    else:
        app_id = str(uuid.uuid4())
        await db.applications.insert_one({
            "id": app_id,
            "partner_id": partner_id,
            "name": APP_NAME,
            "website": APP_WEBSITE,
            "logo_url": "",
            "webhook_url": "https://razorpay-oauth-1.preview.emergentagent.com/api/webhooks/razorpay",
            "created_at": now_iso(),
        })
        print(f"  Created application: id={app_id}")

    # Upsert client rows (by client_id)
    clients_to_seed = [
        ("development", dev["client_id"], dev["client_secret"]),
        ("production", prod["client_id"], prod["client_secret"]),
    ]
    for env, cid, csecret in clients_to_seed:
        if not cid or not csecret:
            print(f"  ⚠️  Skipping {env} client — credentials empty in .env "
                  f"(you can re-run this script later after filling them in).")
            continue
        existing = await db.clients.find_one({"client_id": cid}, {"_id": 0})
        doc = {
            "application_id": app_id,
            "env": env,
            "client_id": cid,
            "client_secret": encrypt(csecret),
            "redirect_uris": [REDIRECT_URI],
            "created_at": now_iso(),
        }
        if existing:
            doc["id"] = existing["id"]
            await db.clients.update_one({"client_id": cid}, {"$set": doc})
            print(f"  Updated {env} client: client_id={cid}")
        else:
            doc["id"] = str(uuid.uuid4())
            await db.clients.insert_one(doc)
            print(f"  Created {env} client: client_id={cid}")

    print("\n✅ Seed complete.")
    print(f"  Application id: {app_id}")
    print(f"  Partner (owner): {owner['email']}")
    print("  Next step: flip RAZORPAY_MODE=live in .env, restart backend.")
    return 0


if __name__ == "__main__":
    rc = asyncio.run(main())
    sys.exit(rc)
