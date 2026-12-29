from typing import Annotated

from sqlmodel import Session
from api.user.services.auth import get_current_user
from api.databases.crud.autotrade_crud import AutotradeCrud, PaperAutotradeCrud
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


def save_settings(
    item: AutotradeSettingsSchema, crud: AutotradeCrud | PaperAutotradeCrud
):
    try:
        result = crud.edit_settings(item)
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


def read_settings(crud: AutotradeCrud | PaperAutotradeCrud):
    try:
        deserialized_data = crud.get_settings()
        return {
            "message": "Successfully retrieved settings",
            "data": deserialized_data.model_dump(),
        }
    except Exception as error:
        return json_response_error(f"Error getting settings: {error}")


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
    return save_settings(item, AutotradeCrud(session=session))


@autotrade_settings_blueprint.get(
    "/bots", tags=["autotrade settings"], response_model=AutotradeSettingsResponse
)
def get_settings(session: Session = Depends(get_session)):
    return read_settings(AutotradeCrud(session=session))


@autotrade_settings_blueprint.put("/paper-trading", tags=["autotrade settings"])
def edit_paper_settings(
    item: AutotradeSettingsSchema,
    session: Session = Depends(get_session),
    _: dict = Depends(get_current_user),
):
    """Autotrade settings of paper trading bots."""
    return save_settings(item, PaperAutotradeCrud(session=session))


@autotrade_settings_blueprint.get(
    "/paper-trading",
    tags=["autotrade settings"],
    response_model=AutotradeSettingsResponse,
)
def get_paper_settings(
    session: Session = Depends(get_session),
    _: dict = Depends(get_current_user),
):
    return read_settings(PaperAutotradeCrud(session=session))
