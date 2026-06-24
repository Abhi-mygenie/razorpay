"""Database connection (single source of truth)."""
from motor.motor_asyncio import AsyncIOMotorClient
from config import get_settings

_client: AsyncIOMotorClient | None = None
_db = None


def get_client() -> AsyncIOMotorClient:
    global _client
    if _client is None:
        _client = AsyncIOMotorClient(get_settings().mongo_url)
    return _client


def get_db():
    global _db
    if _db is None:
        _db = get_client()[get_settings().db_name]
    return _db


async def create_indexes():
    db = get_db()
    await db.users.create_index("email", unique=True)
    await db.login_attempts.create_index("identifier")
    await db.password_reset_tokens.create_index("expires_at", expireAfterSeconds=0)
    await db.applications.create_index("partner_id")
    await db.clients.create_index("client_id", unique=True)
    await db.clients.create_index("application_id")
    await db.submerchants.create_index([("partner_id", 1), ("razorpay_account_id", 1)])
    await db.submerchants.create_index("status")
    await db.oauth_codes.create_index("expires_at", expireAfterSeconds=0)
    await db.audit_logs.create_index([("partner_id", 1), ("created_at", -1)])
    await db.webhook_events.create_index([("partner_id", 1), ("created_at", -1)])
