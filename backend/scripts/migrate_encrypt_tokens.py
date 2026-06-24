"""One-time idempotent migration: encrypt plaintext tokens at rest.

Run once after deploying CR-001 changes:
    python /app/backend/scripts/migrate_encrypt_tokens.py

Safe to re-run — `crypto_utils.encrypt()` detects already-encrypted values
and leaves them alone.

Migrates:
    - submerchants.access_token  → encrypted in place
    - submerchants.refresh_token → encrypted in place
    - clients.client_secret      → encrypted in place
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from db import get_db   # noqa: E402
from crypto_utils import encrypt, is_encrypted  # noqa: E402


async def main():
    db = get_db()
    summary = {"submerchants": 0, "clients": 0, "skipped": 0}

    # Sub-merchants
    async for sm in db.submerchants.find({}, {"_id": 1, "access_token": 1, "refresh_token": 1}):
        updates = {}
        for field in ("access_token", "refresh_token"):
            v = sm.get(field, "")
            if v and not is_encrypted(v):
                updates[field] = encrypt(v)
        if updates:
            await db.submerchants.update_one({"_id": sm["_id"]}, {"$set": updates})
            summary["submerchants"] += 1
        else:
            summary["skipped"] += 1

    # Clients
    async for c in db.clients.find({}, {"_id": 1, "client_secret": 1}):
        v = c.get("client_secret", "")
        if v and not is_encrypted(v):
            await db.clients.update_one({"_id": c["_id"]}, {"$set": {"client_secret": encrypt(v)}})
            summary["clients"] += 1
        else:
            summary["skipped"] += 1

    print("Migration complete:")
    for k, v in summary.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    asyncio.run(main())
