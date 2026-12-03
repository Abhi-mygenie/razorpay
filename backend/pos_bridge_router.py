"""Authenticated portal action; private merchant credentials never come from the browser."""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from audit import log_event
from auth import get_current_user
from db import get_db
from pos_bridge import connect_pos


class SafeBridgeRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handle(request):
            try:
                response = await original(request)
            except RequestValidationError:
                response = JSONResponse({"detail": "Invalid connection request. Check restaurant ID, POS token and handover confirmation."}, status_code=422)
            except HTTPException as error:
                response = JSONResponse({"detail": error.detail}, status_code=error.status_code)
            except Exception:
                # DB/HTTP exception strings can contain credentials, including with debug enabled.
                response = JSONResponse({"detail": "POS connection could not be completed. Check its status before retrying."}, status_code=503)
            response.headers["Cache-Control"] = "no-store"
            return response

        return handle


class ConnectPOSIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    restaurant_id: int = Field(gt=0, strict=True)
    pos_token: SecretStr
    handover_confirmed: bool = False


router = APIRouter(prefix="/api/submerchants", tags=["pos-v2"], route_class=SafeBridgeRoute)


@router.post("/{sm_id}/connect-pos-v2")
async def connect_pos_v2(sm_id: str, payload: ConnectPOSIn, user: dict = Depends(get_current_user)):
    if user.get("role") != "owner":
        raise HTTPException(403, "Only the merchant workspace owner can connect POS.")
    if payload.handover_confirmed is not True:
        raise HTTPException(422, "Confirm that POS will manage token refresh and disconnect before continuing.")
    source = await get_db().submerchants.find_one({"id": sm_id, "partner_id": user["id"]})
    if not source:
        raise HTTPException(404, "Sub-merchant not found.")
    result = await connect_pos(source, payload.restaurant_id, payload.pos_token.get_secret_value())
    await log_event(user["id"], "pos.connection.linked", "Merchant authorization connected to POS V2",
                    {"submerchant_id": sm_id, "restaurant_id": payload.restaurant_id, "action": result["action"]})
    return result
