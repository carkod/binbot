from typing import Annotated

from sqlmodel import Session
from api.user.services.auth import get_current_user
from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.utils import get_session
from pybinbot import (
    AutotradeSettingsResponse,
    AutotradeSettingsSchema,
    BinbotErrors,
)
from fastapi import APIRouter, Depends, HTTPException
from pydantic import ValidationError
from api.tools.handle_error import json_response, json_response_error

autotrade_settings_blueprint = APIRouter()
SessionDep = Annotated[Session, Depends(get_session)]


@autotrade_settings_blueprint.put("/bots", tags=["autotrade settings"])
def edit_settings(
    item: AutotradeSettingsSchema,
    session: Session = Depends(get_session),
    _: dict = Depends(get_current_user),
):
    """
    Autotrade settings for bots
    these use real money and real Binance transactions
    """
    try:
        result = AutotradeCrud(session=session).edit_settings(item)
        if not result:
            raise HTTPException(status_code=404, detail="Autotrade settings not found")
        return json_response({"message": "Successfully updated settings"})
    except BinbotErrors as error:
        return json_response_error(error.message)
    except ValidationError as error:
        msg = ""
        for field, desc in error.args[0].items():
            msg += field + desc[0]
        resp = json_response_error(f"{msg}")
        return resp


@autotrade_settings_blueprint.get(
    "/bots", tags=["autotrade settings"], response_model=AutotradeSettingsResponse
)
def get_settings(session: Session = Depends(get_session)):
    try:
        deserialized_data = AutotradeCrud(session=session).get_settings()
        return {
            "message": "Successfully retrieved settings",
            "data": deserialized_data.model_dump(),
        }
    except Exception as error:
        return json_response_error(f"Error getting settings: {error}")
