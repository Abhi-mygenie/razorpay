"""myGenie Partners — Razorpay OAuth Partner Dashboard backend."""
from dotenv import load_dotenv
from pathlib import Path

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

import os
import logging
from fastapi import FastAPI
from starlette.middleware.cors import CORSMiddleware

from db import get_client, create_indexes
from auth import router as auth_router, seed_admin
from apps_router import router as apps_router
from oauth_router import router as oauth_router
from submerchants_router import router as submerchants_router
from webhooks_router import router as webhooks_router

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("mygenie")

app = FastAPI(title="myGenie Partners API", version="1.0.0")

# CORS: allow the frontend origin with credentials
frontend_url = os.environ.get("FRONTEND_URL", "http://localhost:3000")
cors_origins = [frontend_url, "http://localhost:3000"]
extra = os.environ.get("CORS_ORIGINS", "").split(",")
for o in extra:
    o = o.strip()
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
    return {"app": "myGenie Partners API", "status": "ok"}


@app.get("/api/health")
async def health():
    return {"status": "healthy"}


app.include_router(auth_router)
app.include_router(apps_router)
app.include_router(oauth_router)
app.include_router(submerchants_router)
app.include_router(webhooks_router)


@app.on_event("startup")
async def on_startup():
    await create_indexes()
    await seed_admin()
    logger.info("myGenie Partners backend started. Frontend origin: %s", frontend_url)


@app.on_event("shutdown")
async def on_shutdown():
    get_client().close()
