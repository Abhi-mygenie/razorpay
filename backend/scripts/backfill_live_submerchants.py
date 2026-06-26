"""One-time cleanup for CR-002b:

1. Backfill scopes from access_token JWT for existing sub-merchants that have empty scopes
2. Backfill business_name = razorpay_account_id for "Unknown sub-merchant" labels
3. Dedupe duplicate rows (same client_id + razorpay_account_id) — keep newest, archive rest

Safe to re-run.

    python /app/backend/scripts/backfill_live_submerchants.py
"""
import sys
import asyncio
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from db import get_db  # noqa: E402
from crypto_utils import decrypt  # noqa: E402
from oauth_router import _extract_scopes_from_jwt  # noqa: E402


async def main():
    db = get_db()
    summary = {"scopes_filled": 0, "names_filled": 0, "duplicates_removed": 0, "skipped": 0}

    # 1+2. Backfill scopes & names
    async for sm in db.submerchants.find({}):
        updates = {}
        if not sm.get("scopes"):
            try:
                access = decrypt(sm["access_token"])
                scopes = _extract_scopes_from_jwt(access)
                if scopes:
                    updates["scopes"] = scopes
                    summary["scopes_filled"] += 1
            except Exception as e:
                print(f"  ⚠️  Could not decode JWT for {sm.get('id')}: {e}")
        if sm.get("business_name") in ("Unknown sub-merchant", "", None):
            updates["business_name"] = sm.get("razorpay_account_id", "Unknown sub-merchant")
            summary["names_filled"] += 1
        if updates:
            await db.submerchants.update_one({"_id": sm["_id"]}, {"$set": updates})
        else:
            summary["skipped"] += 1

    # 3. Dedupe — group by (client_id, razorpay_account_id), keep newest
    pipeline = [
        {"$group": {
            "_id": {"client_id": "$client_id", "razorpay_account_id": "$razorpay_account_id"},
            "ids": {"$push": {"id": "$id", "created_at": "$created_at", "_id": "$_id"}},
            "count": {"$sum": 1},
        }},
        {"$match": {"count": {"$gt": 1}}},
    ]
    async for group in db.submerchants.aggregate(pipeline):
        # Sort by created_at desc, keep first (newest)
        rows = sorted(group["ids"], key=lambda x: x.get("created_at", ""), reverse=True)
        keep = rows[0]
        discard = rows[1:]
        for r in discard:
            await db.submerchants.delete_one({"_id": r["_id"]})
            summary["duplicates_removed"] += 1
        print(f"  Deduped {group['_id']['razorpay_account_id']}: kept {keep['id']}, removed {len(discard)} duplicates")

    print("\n✅ Backfill complete:")
    for k, v in summary.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    asyncio.run(main())
