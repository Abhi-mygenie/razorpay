"""Webhooks + Audit log routers."""
import uuid
from fastapi import APIRouter, Depends, Request
from auth import get_current_user
from db import get_db
from models import now_iso

router = APIRouter(prefix="/api", tags=["webhooks"])


@router.post("/webhooks/razorpay")
async def receive_webhook(request: Request):
    """Public webhook endpoint. In real Razorpay, validate signature header.
    Here, we accept any payload and route by event type.
    """
    body = await request.json()
    event = body.get("event", "unknown")
    account_id = body.get("account_id")
    db = get_db()

    # For authorization_revoked, find the partner via account_id
    partner_id = None
    if account_id:
        sm = await db.submerchants.find_one({"razorpay_account_id": account_id}, {"_id": 0})
        if sm:
            partner_id = sm["partner_id"]
            if event == "account.app.authorization_revoked":
                await db.submerchants.update_one({"id": sm["id"]}, {"$set": {"status": "revoked"}})

    await db.webhook_events.insert_one({
        "id": str(uuid.uuid4()),
        "partner_id": partner_id,
        "event": event,
        "account_id": account_id,
        "contains": body.get("contains", []),
        "payload": body.get("payload", {}),
        "created_at": now_iso(),
    })
    return {"ok": True}


@router.get("/webhooks/events")
async def list_webhook_events(user: dict = Depends(get_current_user)):
    db = get_db()
    events = await db.webhook_events.find({"partner_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(200)
    return events


@router.get("/audit-logs")
async def list_audit_logs(user: dict = Depends(get_current_user)):
    db = get_db()
    logs = await db.audit_logs.find({"partner_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(500)
    return logs


@router.get("/dashboard/stats")
async def dashboard_stats(user: dict = Depends(get_current_user)):
    db = get_db()
    apps = await db.applications.count_documents({"partner_id": user["id"]})
    sms_total = await db.submerchants.count_documents({"partner_id": user["id"]})
    sms_active = await db.submerchants.count_documents({"partner_id": user["id"], "status": "active"})
    sms_revoked = await db.submerchants.count_documents({"partner_id": user["id"], "status": "revoked"})
    events = await db.webhook_events.count_documents({"partner_id": user["id"]})
    audit = await db.audit_logs.count_documents({"partner_id": user["id"]})
    return {
        "applications": apps,
        "submerchants_total": sms_total,
        "submerchants_active": sms_active,
        "submerchants_revoked": sms_revoked,
        "webhook_events": events,
        "audit_events": audit,
    }
