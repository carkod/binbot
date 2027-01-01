"""Paper trading bots: the /bot routes on the paper tables and the simulated
exchange. Nothing here reads or writes live bots.
"""

from fastapi import APIRouter, Depends, HTTPException
from pybinbot import (
    BinbotErrors,
    BotBase,
    BotModel,
    BotPairsList,
    BotResponse,
    BotUpdate,
    BulkDeleteRequest,
    ExchangeId,
    Status,
)
from sqlmodel import Session, select

from api.bots.handlers import (
    activate,
    deactivate,
    edit_configuration,
    inactive_symbol_message,
)
from api.databases.crud.paper_bot_crud import PaperBotCrud
from api.databases.tables.symbol_exchange_table import SymbolExchangeTable
from api.databases.utils import get_session
from api.deals.gateway import PaperDealGateway, deal_class
from api.paper_trading.models import (
    PaperBotListResponse,
    PaperBotModel,
    PaperBotResponse,
)
from api.user.models.user import UserTokenData
from api.user.services.auth import get_current_user

paper_trading_blueprint = APIRouter(prefix="/paper-trading", tags=["paper trading"])


def require_paper_market(session: Session, bot: BotBase, fields: set[str]) -> None:
    """Refuse a pair or market that the simulated exchange cannot trade. Only
    the `fields` given are checked."""
    if "market_type" in fields:
        try:
            deal_class(ExchangeId.HYPERLIQUID, bot)
        except NotImplementedError as error:
            raise HTTPException(
                status_code=422, detail=f"Paper trading: {error}"
            ) from None
    if "pair" in fields:
        link = session.exec(
            select(SymbolExchangeTable.id).where(
                SymbolExchangeTable.symbol_id == bot.pair,
                SymbolExchangeTable.exchange_id == ExchangeId.HYPERLIQUID,
            )
        ).first()
        if link is None:
            raise HTTPException(
                status_code=400, detail=f"{bot.pair} is not listed on Hyperliquid"
            )


@paper_trading_blueprint.get("", response_model=PaperBotListResponse)
def get_paper_bots(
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
    bots = PaperBotCrud(session).get(
        status=status,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
        offset=offset,
        bot_name=bot_name,
        include_closed=include_closed,
    )
    return PaperBotListResponse(
        message="Successfully found paper bots!",
        data=[PaperBotModel.dump_from_table(bot) for bot in bots],
    )


@paper_trading_blueprint.get("/active-pairs", response_model=BotPairsList)
def get_paper_active_pairs(
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    return BotPairsList(
        message="Successfully found active pairs.",
        data=list(PaperBotCrud(session).get_active_pairs()),
    )


@paper_trading_blueprint.get("/{bot_id}", response_model=PaperBotResponse)
def get_paper_bot(
    bot_id: str,
    include_closed: bool = False,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    try:
        bot = PaperBotCrud(session).get_one(
            bot_id=bot_id, include_closed=include_closed
        )
    except BinbotErrors as e:
        return PaperBotResponse(message=e.message, error=1)
    return PaperBotResponse(
        message="Successfully found one paper bot.",
        data=PaperBotModel.dump_from_table(bot),
    )


@paper_trading_blueprint.post("", response_model=BotResponse)
def create_paper_bot(
    bot_item: BotBase,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    # Paper bots trade Hyperliquid futures only. Live settings, live bots and
    # grid ladders have no say: none of them share the paper position.
    # market_type is checked even when left to its default, which is spot.
    require_paper_market(session, bot_item, {"pair", "market_type"})
    inactive_reason = inactive_symbol_message(session, bot_item.pair)
    if inactive_reason:
        raise HTTPException(status_code=400, detail=inactive_reason)
    # A new bot has no trade yet, whatever a copied bot says.
    bot_item.status = Status.inactive
    # The simulated exchange settles in USDC.
    bot_item.fiat = "USDC"
    bot_row = PaperBotCrud(session).create(bot_item)
    return BotResponse(
        message="Successfully created one paper bot.",
        data=BotModel.dump_from_table(bot_row),
    )


@paper_trading_blueprint.put("/{bot_id}", response_model=BotResponse)
def edit_paper_bot(
    bot_id: str,
    bot_item: BotUpdate,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    """Change the fields in the body and keep every other field as saved."""
    crud = PaperBotCrud(session)
    market_fields = bot_item.model_fields_set & {"pair", "market_type"}
    if market_fields:
        bot = crud.get_one(bot_id=bot_id)
        changed = {
            field
            for field in market_fields
            if getattr(bot_item, field) != getattr(bot, field)
        }
        require_paper_market(session, bot_item, changed)
    return edit_configuration(bot_id, bot_item, crud)


@paper_trading_blueprint.delete("", response_model=BotResponse)
def delete_paper_bots(
    payload: BulkDeleteRequest,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    """Delete closed or never opened bots. The simulated exchange keeps a
    position per pair, so deleting a bot that holds one would leave it open."""
    crud = PaperBotCrud(session)
    for bot_id in payload.ids:
        bot = crud.get_one(bot_id=bot_id)
        holds_trade = bot.status in (Status.active, Status.pending) or (
            bot.status == Status.error and bot.deal.opening_qty > bot.deal.closing_qty
        )
        if holds_trade:
            raise HTTPException(
                status_code=400,
                detail=f"Deactivate the {bot.pair} paper bot before deleting it",
            )
    crud.delete(bot_ids=payload.ids)
    return BotResponse(message="Successfully deleted paper bots.")


@paper_trading_blueprint.post("/activate/{bot_id}", response_model=BotResponse)
def activate_paper_bot(
    bot_id: str,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    return activate(
        bot_id,
        crud=PaperBotCrud(session),
        gateway_class=PaperDealGateway,
        session=session,
    )


@paper_trading_blueprint.post("/deactivate/{bot_id}", response_model=BotResponse)
def deactivate_paper_bot(
    bot_id: str,
    algorithmic_close: bool = False,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    return deactivate(
        bot_id,
        algorithmic_close=algorithmic_close,
        crud=PaperBotCrud(session),
        gateway_class=PaperDealGateway,
    )
