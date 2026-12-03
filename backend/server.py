"""myGenie Partners — Razorpay OAuth Partner Dashboard backend."""
from dotenv import load_dotenv
from pathlib import Path

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

import logging
from fastapi import FastAPI
from starlette.middleware.cors import CORSMiddleware

from config import get_settings
from db import get_client, create_indexes
from auth import router as auth_router, seed_admin
from apps_router import router as apps_router
from oauth_router import router as oauth_router
from submerchants_router import router as submerchants_router
from webhooks_router import router as webhooks_router
from pos_bridge_router import router as pos_bridge_router
from pos_bridge import bridge_available

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("mygenie")

# Initialise settings early so config validation runs at import time
settings = get_settings()

app = FastAPI(title="myGenie Partners API", version="1.1.0")

# CORS — explicit frontend origin + extras from .env
cors_origins = [settings.frontend_url, "http://localhost:3000"]
for o in settings.cors_origins:
    if o and o != "*" and o not in cors_origins:
        cors_origins.append(o)

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/")
async def root():
    return {"app": "myGenie Partners API", "status": "ok", "version": "1.1.0"}


@app.get("/api/health")
async def health():
    return {"status": "healthy"}


@app.get("/api/config")
async def public_config():
    """Safe-to-share config for the frontend. NEVER returns secrets."""
    s = get_settings()
    return {
        "razorpay_mode": s.razorpay_mode,
        "razorpay_auth_base": s.razorpay_auth_base,
        "frontend_url": s.frontend_url,
        "features": {
            "mock_consent_screen": s.razorpay_mode == "mock",
            "webhook_signature_required": bool(s.razorpay_webhook_secret),
            "pos_v2_bridge_available": bridge_available(),
        },
    }


app.include_router(auth_router)
app.include_router(apps_router)
app.include_router(oauth_router)
app.include_router(submerchants_router)
app.include_router(webhooks_router)
app.include_router(pos_bridge_router)


@app.on_event("startup")
async def on_startup():
    await create_indexes()
    await seed_admin()
    logger.info(
        "myGenie Partners backend started. Mode=%s, Frontend=%s",
        settings.razorpay_mode, settings.frontend_url,
    )


@app.on_event("shutdown")
async def on_shutdown():
    get_client().close()
