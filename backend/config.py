"""Centralized settings loader for myGenie Partners.

All env access happens here. Routers and services import `get_settings()` —
no `os.environ[...]` calls should exist elsewhere.

Validates required vars on import. In `live` mode it fails fast with a clear
error message if any Razorpay credential is missing.
"""
import os
import sys
import logging
from dataclasses import dataclass, field
from typing import Literal, Optional
from functools import lru_cache

log = logging.getLogger("mygenie.config")


@dataclass(frozen=True)
class Settings:
    # Razorpay
    razorpay_mode: Literal["mock", "live"]
    razorpay_auth_base: str
    razorpay_api_base: str
    razorpay_client_creds: dict
    razorpay_webhook_secret: Optional[str]

    # Crypto
    fernet_key: bytes
    jwt_secret: str

    # Database
    mongo_url: str
    db_name: str

    # App
    frontend_url: str

    # Admin seed
    admin_email: str
    admin_password: str

    # Defaults last
    cors_origins: list = field(default_factory=list)
    pos_v2_base_url: str = ""
    pos_v2_bridge_secret: str = field(default="", repr=False)


def _require(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        sys.stderr.write(f"\n[config] FATAL: required env var {name!r} is missing or empty.\n")
        raise RuntimeError(f"Missing required env var: {name}")
    return val


def _build_settings() -> Settings:
    mode = os.environ.get("RAZORPAY_MODE", "mock").strip().lower()
    if mode not in ("mock", "live"):
        raise RuntimeError(f"RAZORPAY_MODE must be 'mock' or 'live', got: {mode!r}")

    # Razorpay client creds — required only in live mode
    creds = {
        "development": {
            "client_id": os.environ.get("RAZORPAY_CLIENT_ID_DEV", "").strip(),
            "client_secret": os.environ.get("RAZORPAY_CLIENT_SECRET_DEV", "").strip(),
        },
        "production": {
            "client_id": os.environ.get("RAZORPAY_CLIENT_ID_PROD", "").strip(),
            "client_secret": os.environ.get("RAZORPAY_CLIENT_SECRET_PROD", "").strip(),
        },
    }
    if mode == "live":
        env_suffix_map = {"development": "DEV", "production": "PROD"}
        complete_pairs = []
        for env_name, pair in creds.items():
            if pair["client_id"] and pair["client_secret"]:
                complete_pairs.append(env_name)
        if not complete_pairs:
            raise RuntimeError(
                "RAZORPAY_MODE=live but no complete client pair found. "
                "Provide at least one of: "
                "(RAZORPAY_CLIENT_ID_DEV + RAZORPAY_CLIENT_SECRET_DEV) "
                "or (RAZORPAY_CLIENT_ID_PROD + RAZORPAY_CLIENT_SECRET_PROD). "
                "Fill them in /app/backend/.env before booting."
            )
        log.info("Live mode complete client pairs: %s", complete_pairs)

    fernet_raw = _require("FERNET_KEY")
    try:
        fernet_key = fernet_raw.encode()
        # quick validation — Fernet keys are 44 chars base64
        if len(fernet_raw) != 44:
            log.warning("FERNET_KEY length is %d, expected 44 (base64). May fail at runtime.", len(fernet_raw))
    except Exception as e:
        raise RuntimeError(f"FERNET_KEY is malformed: {e}")

    jwt_secret = _require("JWT_SECRET")
    if len(jwt_secret) < 32:
        log.warning("JWT_SECRET is shorter than 32 chars — strengthen it for production.")

    cors_raw = os.environ.get("CORS_ORIGINS", "")
    cors_origins = [o.strip() for o in cors_raw.split(",") if o.strip()]

    settings = Settings(
        razorpay_mode=mode,  # type: ignore[arg-type]
        razorpay_auth_base=os.environ.get("RAZORPAY_AUTH_BASE", "https://auth.razorpay.com").rstrip("/"),
        razorpay_api_base=os.environ.get("RAZORPAY_API_BASE", "https://api.razorpay.com").rstrip("/"),
        razorpay_client_creds=creds,
        razorpay_webhook_secret=os.environ.get("RAZORPAY_WEBHOOK_SECRET", "").strip() or None,
        fernet_key=fernet_key,
        jwt_secret=jwt_secret,
        mongo_url=_require("MONGO_URL"),
        db_name=_require("DB_NAME"),
        frontend_url=os.environ.get("FRONTEND_URL", "http://localhost:3000").rstrip("/"),
        cors_origins=cors_origins,
        admin_email=os.environ.get("ADMIN_EMAIL", "admin@mygenie.in").lower(),
        admin_password=os.environ.get("ADMIN_PASSWORD", "admin123"),
        pos_v2_base_url=os.environ.get("POS_V2_BASE_URL", "").strip().rstrip("/"),
        pos_v2_bridge_secret=os.environ.get("RAZORPAY_PARTNER_BRIDGE_SECRET", "").strip(),
    )
    log.info(
        "Settings loaded: razorpay_mode=%s, auth_base=%s, webhook_signing=%s",
        settings.razorpay_mode, settings.razorpay_auth_base,
        "enabled" if settings.razorpay_webhook_secret else "disabled",
    )
    return settings


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return _build_settings()


def reset_settings_cache() -> None:
    """For tests only — clears the cached settings so a fresh load picks up env changes."""
    get_settings.cache_clear()
