from contextlib import nullcontext
from time import time
from fastapi import APIRouter, Depends, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlmodel import Session
from pybinbot import (
    BotBase,
    BotUpdate,
    Status,
    BinbotErrors,
    MarketType,
    EntryMode,
    ExchangeId,
)
from api.user.models.user import UserTokenData
from pybinbot import (
    BotResponse,
    BotListResponse,
    BotPairsList,
    BulkDeleteRequest,
    BotModel,
    ErrorsRequestBody,
)
from api.bots.handlers import (
    activate,
    deactivate,
    edit_configuration,
    inactive_symbol_message,
)
from api.databases.crud.bot_crud import (
    ACTIVE_BOT_STATUSES,
    BotTableCrud,
    LiveBotCapacityError,
    require_live_bot_slot,
)
from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.crud.grid_ladder_crud import GridLadderCrud
from api.databases.utils import get_session
from api.deals.gateway import DealGateway
from api.user.services.auth import get_current_user
from api.tools.utils import submission_lock
from uuid import UUID

bot_blueprint = APIRouter()


@bot_blueprint.get("/bot", response_model=BotListResponse, tags=["bots"])
def get_bots(
    status: Status = Status.all,
    include_closed: bool = False,
    start_date: int | None = None,
    end_date: int | None = None,
    limit: int = 200,
    offset: int = 0,
    bot_name: str | None = None,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    crud = BotTableCrud(session)
    try:
        bots = crud.get(
            status=status,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
            offset=offset,
            bot_name=bot_name,
            include_closed=include_closed,
        )
        data = [BotModel.dump_from_table(bot) for bot in bots]
        return BotListResponse(message="Successfully found bots!", data=data)
    except BinbotErrors as e:
        return BotResponse(message=e.message, error=1)


@bot_blueprint.get("/bot/active-pairs", response_model=BotPairsList, tags=["bots"])
def get_active_pairs(
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    crud = BotTableCrud(session)
    try:
        pairs = crud.get_active_pairs()
        return BotPairsList(
            message="Successfully found active pairs.", data=list(pairs)
        )
    except BinbotErrors as e:
        return BotResponse(message=e.message, error=1)


@bot_blueprint.get("/bot/algo-ranking", tags=["bots"])
def get_algo_ranking(
    include_closed: bool = False,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    crud = BotTableCrud(session)
    try:
        ranking = crud.get_list_algo(include_closed=include_closed)
        return JSONResponse(content={"detail": jsonable_encoder(ranking)})
    except BinbotErrors as e:
        raise HTTPException(status_code=400, detail=e.message)


@bot_blueprint.get("/bot/public", response_model=BotListResponse, tags=["bots"])
def get_public_bots(
    status: Status = Status.all,
    include_closed: bool = False,
    limit: int = 200,
    offset: int = 0,
    session: Session = Depends(get_session),
):
    """
    Public endpoint replica of get_bots
    No auth required
    """
    crud = BotTableCrud(session)
    end_date = time() * 1000
    start_date = end_date - 7 * 24 * 60 * 60 * 1000
    try:
        bots = crud.get(
            status=status,
            limit=limit,
            offset=offset,
            start_date=start_date,
            end_date=end_date,
            include_closed=include_closed,
        )
        bot_profit_list = []
        for bot in bots:
            opening = bot.deal.opening_price
            closing = (
                bot.deal.closing_price
                if bot.deal.closing_price
                else bot.deal.current_price
            )
            if opening and opening != 0:
                profit_pct = (closing - opening) / opening
            elif bot.status == Status.closed:
                profit_pct = 0
            else:
                continue

            bot_profit_list.append((bot, profit_pct))

        # Sort by profit percentage descending and take top 4
        top_bots = [
            bp[0]
            for bp in sorted(bot_profit_list, key=lambda x: x[1], reverse=True)[:4]
        ]

        data = []
        for bot in top_bots:
            bot_model = BotModel.dump_from_table(bot)
            # Clear confidential data
            bot_model.logs = []
            bot_model.orders = []
            bot_model.id = UUID(int=0)
            data.append(bot_model)

        return BotListResponse(message="Successfully found bots!", data=data)
    except BinbotErrors as e:
        return BotResponse(message=e.message, error=1)


@bot_blueprint.get("/bot/{bot_id}", response_model=BotResponse, tags=["bots"])
def get_one_by_id(
    bot_id: str,
    include_closed: bool = False,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    crud = BotTableCrud(session)
    try:
        bot_row = crud.get_one(bot_id=bot_id, include_closed=include_closed)
        bot_model = BotModel.dump_from_table(bot_row)
        return BotResponse(message="Successfully found one bot.", data=bot_model)
    except BinbotErrors as e:
        return BotResponse(message=e.message, error=1)


@bot_blueprint.get("/bot/symbol/{symbol}", response_model=BotResponse, tags=["bots"])
def get_one_by_symbol(
    symbol: str,
    include_closed: bool = False,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    crud = BotTableCrud(session)
    try:
        bot_row = crud.get_one(symbol=symbol, include_closed=include_closed)
        bot_model = BotModel.dump_from_table(bot_row)
        return BotResponse(message="Successfully found one bot.", data=bot_model)
    except BinbotErrors as e:
        return BotResponse(message=e.message, error=1)


@bot_blueprint.post("/bot", response_model=BotResponse, tags=["bots"])
def create_bot(
    bot_item: BotBase,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    if bot_item.entry_mode == EntryMode.conditional_limit and AutotradeCrud(
        session
    ).get_settings().exchange_id not in (ExchangeId.KUCOIN, ExchangeId.HYPERLIQUID):
        raise HTTPException(
            status_code=422,
            detail="Conditional entry requires KuCoin or Hyperliquid futures",
        )
    inactive_reason = inactive_symbol_message(session, bot_item.pair)
    if inactive_reason:
        raise HTTPException(status_code=400, detail=inactive_reason)
    crud = BotTableCrud(session)
    grid_ladder_crud = GridLadderCrud(session)
    active_ladder = grid_ladder_crud.get_active_for_symbol(bot_item.pair)
    if active_ladder is not None and MarketType(
        active_ladder.market_type
    ) == MarketType(bot_item.market_type):
        grid_ladder_crud.update_logs(
            active_ladder.id,
            (
                f"Rejected bot create for {bot_item.pair} ({bot_item.name}): "
                "active grid ladder already owns symbol."
            ),
        )
        raise HTTPException(
            status_code=400,
            detail="An active grid ladder already exists for this symbol",
        )

    takes_slot = bot_item.status in ACTIVE_BOT_STATUSES
    try:
        with submission_lock(session) if takes_slot else nullcontext():
            if takes_slot:
                settings = AutotradeCrud(session).get_settings()
                require_live_bot_slot(session, settings.max_active_autotrade_bots)
            bot_row = crud.create(bot_item)
    except LiveBotCapacityError as error:
        return BotResponse(message=str(error), error=1)
    bot_model = BotModel.dump_from_table(bot_row)
    return BotResponse(message="Successfully created one bot.", data=bot_model)


@bot_blueprint.put("/bot/{bot_id}", response_model=BotResponse, tags=["bots"])
def edit_bot(
    bot_id: str,
    bot_item: BotUpdate,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    """Change the fields in the body and keep every other field as saved.

    The terminal sends a whole bot, so it still replaces everything it sends; a
    caller that sends only some fields no longer resets the rest to defaults.
    """
    return edit_configuration(bot_id, bot_item, BotTableCrud(session))


@bot_blueprint.delete("/bot", response_model=BotResponse, tags=["bots"])
def delete_bots(
    payload: BulkDeleteRequest,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    crud = BotTableCrud(session)
    crud.delete(bot_ids=payload.ids)
    return BotResponse(message="Successfully deleted bots.")


@bot_blueprint.post("/bot/activate/{bot_id}", response_model=BotResponse, tags=["bots"])
def activate_bot(
    bot_id: str,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    return activate(
        bot_id,
        crud=BotTableCrud(session),
        gateway_class=DealGateway,
        session=session,
    )


@bot_blueprint.post(
    "/bot/deactivate/{bot_id}", response_model=BotResponse, tags=["bots"]
)
def deactivate_bot(
    bot_id: str,
    algorithmic_close: bool = False,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    """
    Deactivation means closing all deals and selling to fiat (USDT at the time of writing)
    to realize profits or losses.

    This could be done for several reasons:
        - Panic close. We need to cut loses, this is the drastic measure that will stop everything and deposses the asset
        - Algorithmic close. A Binquant strategy has decided to close due to market conditions or rules
    """
    return deactivate(
        bot_id,
        algorithmic_close=algorithmic_close,
        crud=BotTableCrud(session),
        gateway_class=DealGateway,
    )


@bot_blueprint.post("/bot/errors/{bot_id}", response_model=BotResponse, tags=["bots"])
def post_bot_errors(
    bot_id: str,
    bot_errors: ErrorsRequestBody,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    crud = BotTableCrud(session)
    bot_row = crud.get_one(bot_id=bot_id)
    errors_list = bot_errors.errors if hasattr(bot_errors, "errors") else []
    updated_bot = crud.update_logs(errors_list, bot_row)
    bot_model = BotModel.dump_from_table(updated_bot)
    return BotResponse(message="Errors posted successfully.", data=bot_model, error=0)
