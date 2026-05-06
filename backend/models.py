"""Pydantic models + helper functions."""
import uuid
import secrets
from datetime import datetime, timezone
from typing import Optional, List
from pydantic import BaseModel, Field, ConfigDict


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def gen_client_id(env: str) -> str:
    # Razorpay-like 14-char alphanumeric
    return secrets.token_urlsafe(11)[:14]


def gen_client_secret() -> str:
    return secrets.token_urlsafe(24)


def gen_account_id() -> str:
    return "acc_" + secrets.token_urlsafe(11)[:14]


def gen_payment_id() -> str:
    return "pay_" + secrets.token_urlsafe(11)[:14]


def gen_order_id() -> str:
    return "order_" + secrets.token_urlsafe(11)[:14]


def gen_event_id() -> str:
    return str(uuid.uuid4())


# ---------- App & Client ----------
class ApplicationCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    website: str = Field(min_length=1)
    logo_url: Optional[str] = None
    redirect_uris: List[str] = Field(default_factory=list)
    webhook_url: Optional[str] = None


class Application(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    partner_id: str
    name: str
    website: str
    logo_url: Optional[str] = None
    webhook_url: Optional[str] = None
    created_at: str


class Client(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    application_id: str
    env: str  # "development" | "production"
    client_id: str
    client_secret: str
    redirect_uris: List[str]
    created_at: str


# ---------- OAuth ----------
class TokenExchangeIn(BaseModel):
    client_id: str
    client_secret: str
    grant_type: str  # authorization_code | refresh_token
    redirect_uri: Optional[str] = None
    code: Optional[str] = None
    refresh_token: Optional[str] = None
    mode: Optional[str] = "test"


class RevokeIn(BaseModel):
    client_id: str
    client_secret: str
    token_type_hint: str  # access_token | refresh_token
    token: str


class ApproveIn(BaseModel):
    client_id: str
    redirect_uri: str
    state: str
    scope: str
    submerchant_email: str
    submerchant_business: str
    mode: Optional[str] = "test"


class DenyIn(BaseModel):
    client_id: str
    redirect_uri: str
    state: str


# ---------- Sub-merchant ----------
class SubMerchant(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    partner_id: str
    application_id: str
    client_id: str
    razorpay_account_id: str
    business_name: str
    email: str
    scopes: List[str]
    mode: str  # test | live
    access_token: str
    refresh_token: str
    public_token: str
    expires_at: str
    refresh_expires_at: str
    status: str  # active | revoked | expired
    created_at: str


# ---------- Order ----------
class CreateOrderIn(BaseModel):
    amount: int = Field(ge=100)  # paise
    currency: str = "INR"
    receipt: Optional[str] = None
    notes: Optional[dict] = None
