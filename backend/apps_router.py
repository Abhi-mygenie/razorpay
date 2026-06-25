"""Applications CRUD router."""
import uuid
from fastapi import APIRouter, Depends, HTTPException
from auth import get_current_user
from db import get_db
from config import get_settings
from crypto_utils import encrypt, decrypt
from models import Application, ApplicationCreate, gen_client_id, gen_client_secret, now_iso
from audit import log_event

router = APIRouter(prefix="/api/applications", tags=["applications"])


def _decrypt_client(c: dict) -> dict:
    c = dict(c)
    c.pop("_id", None)
    if c.get("client_secret"):
        try:
            c["client_secret"] = decrypt(c["client_secret"])
        except Exception:
            c["client_secret"] = "<decrypt-failed>"
    return c


@router.get("")
async def list_applications(user: dict = Depends(get_current_user)):
    db = get_db()
    apps = await db.applications.find({"partner_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(200)
    for a in apps:
        clients = await db.clients.find({"application_id": a["id"]}, {"_id": 0}).to_list(10)
        a["clients"] = [_decrypt_client(c) for c in clients]
    return apps


@router.post("")
async def create_application(payload: ApplicationCreate, user: dict = Depends(get_current_user)):
    # Option A (CR-002): in live mode, applications are seeded from .env, not created via UI
    if get_settings().razorpay_mode == "live":
        raise HTTPException(
            status_code=403,
            detail="Applications cannot be created via the UI in live mode. "
                   "Add RAZORPAY_CLIENT_ID_* values to /app/backend/.env and run "
                   "scripts/seed_razorpay_app.py.",
        )
    db = get_db()
    app_id = str(uuid.uuid4())
    app_doc = {
        "id": app_id,
        "partner_id": user["id"],
        "name": payload.name,
        "website": payload.website,
        "logo_url": payload.logo_url or "",
        "webhook_url": payload.webhook_url or "",
        "created_at": now_iso(),
    }
    await db.applications.insert_one(app_doc)

    # Auto-create dev + prod clients
    clients_to_make = [
        {"env": "development", "redirect_uris": payload.redirect_uris or []},
        {"env": "production", "redirect_uris": [u for u in (payload.redirect_uris or []) if u.startswith("https://")]},
    ]
    created_clients = []
    for c in clients_to_make:
        plain_secret = gen_client_secret()
        client_doc = {
            "id": str(uuid.uuid4()),
            "application_id": app_id,
            "env": c["env"],
            "client_id": gen_client_id(c["env"]),
            "client_secret": encrypt(plain_secret),
            "redirect_uris": c["redirect_uris"],
            "created_at": now_iso(),
        }
        await db.clients.insert_one(client_doc)
        client_doc.pop("_id", None)
        # Return plaintext secret in the response (one-time view)
        client_doc["client_secret"] = plain_secret
        created_clients.append(client_doc)

    await log_event(user["id"], "application.created", f"Application '{payload.name}' created", {"application_id": app_id})
    app_doc.pop("_id", None)
    app_doc["clients"] = created_clients
    return app_doc


@router.get("/{app_id}")
async def get_application(app_id: str, user: dict = Depends(get_current_user)):
    db = get_db()
    a = await db.applications.find_one({"id": app_id, "partner_id": user["id"]}, {"_id": 0})
    if not a:
        raise HTTPException(status_code=404, detail="Application not found")
    a["clients"] = [_decrypt_client(c) for c in await db.clients.find({"application_id": app_id}, {"_id": 0}).to_list(10)]
    return a


@router.put("/{app_id}/clients/{client_id}/redirect-uris")
async def update_redirect_uris(app_id: str, client_id: str, body: dict, user: dict = Depends(get_current_user)):
    db = get_db()
    a = await db.applications.find_one({"id": app_id, "partner_id": user["id"]}, {"_id": 0})
    if not a:
        raise HTTPException(status_code=404, detail="Application not found")
    uris = body.get("redirect_uris", [])
    if not isinstance(uris, list):
        raise HTTPException(status_code=400, detail="redirect_uris must be a list")
    client = await db.clients.find_one({"client_id": client_id, "application_id": app_id})
    if not client:
        raise HTTPException(status_code=404, detail="Client not found")
    if client["env"] == "production":
        for u in uris:
            if not u.startswith("https://"):
                raise HTTPException(status_code=400, detail="Production clients require HTTPS redirect URIs")
    await db.clients.update_one({"client_id": client_id}, {"$set": {"redirect_uris": uris}})
    await log_event(user["id"], "application.redirect_uri.updated",
                    f"Updated redirect URIs for client {client_id}",
                    {"application_id": app_id, "client_id": client_id})
    return {"client_id": client_id, "redirect_uris": uris}


@router.delete("/{app_id}")
async def delete_application(app_id: str, user: dict = Depends(get_current_user)):
    db = get_db()
    a = await db.applications.find_one({"id": app_id, "partner_id": user["id"]})
    if not a:
        raise HTTPException(status_code=404, detail="Application not found")
    await db.applications.delete_one({"id": app_id})
    await db.clients.delete_many({"application_id": app_id})
    await log_event(user["id"], "application.deleted", f"Application '{a['name']}' deleted",
                    {"application_id": app_id})
    return {"message": "Deleted"}
