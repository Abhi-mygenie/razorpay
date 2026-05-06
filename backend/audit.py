"""Audit log helper."""
from datetime import datetime, timezone
from db import get_db
from models import gen_event_id


async def log_event(partner_id: str, event_type: str, message: str, metadata: dict | None = None):
    db = get_db()
    await db.audit_logs.insert_one({
        "id": gen_event_id(),
        "partner_id": partner_id,
        "event_type": event_type,
        "message": message,
        "metadata": metadata or {},
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
