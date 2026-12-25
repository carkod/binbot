from dataclasses import dataclass
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.encoders import jsonable_encoder
from sqlmodel import Session

from api.databases.crud.autotrade_crud import AutotradeCrud
from api.tools.utils import submission_lock
from api.account.controller import ConsolidatedAccounts
from api.databases.crud.bot_crud import BotTableCrud
from api.databases.crud.grid_ladder_crud import GridLadderCrud
from api.databases.crud.symbols_crud import SymbolsCrud
from api.databases.tables.grid_ladder_table import GridLadderTable
from api.databases.tables.symbol_table import SymbolTable
from api.databases.utils import get_session
from pybinbot import (
    ExchangeId,
    GridCalculation,
    GridCalculationResponse,
    GridLadderStatus,
    GridLevelCalculation,
    KucoinFutures,
    MarketType,
    GridLadderCloseRequest,
    GridLadderListResponse,
    GridLadderRecord,
    GridLadderResponse,
)
from api.grid_ladders.calculations import calculate_grid_levels
from api.grid_ladders.capital import GridCapitalSettings
from api.grid_ladders.models import GridLadderCreate
from api.grid_ladders.sizing import KucoinGridMarginRules
from api.tools.config import Config
from api.tools.handle_error import kucoin_rate_limit_detail
from api.user.models.user import UserTokenData
from api.user.services.auth import get_current_user

grid_ladder_blueprint = APIRouter(prefix="/grid-ladders", tags=["grid-ladders"])


def _grid_ladder_record(ladder: GridLadderTable) -> GridLadderRecord:
    data = ladder.model_dump()
    data["levels"] = [level.model_dump() for level in ladder.levels]
    data["orders"] = [
        {
            "id": order.id,
            "ladder_id": order.ladder_id,
            "level_id": order.level_id,
            "exchange_order_id": order.exchange_order_id,
            "client_oid": order.client_oid,
            "order_role": order.order_role,
            "status": order.status,
            "side": order.side,
            "price": order.price,
            "contracts": order.contracts,
            "filled_qty": order.filled_qty,
            "filled_price": order.filled_price,
            "created_at": order.created_at,
            "updated_at": order.updated_at,
        }
        for order in ladder.orders
    ]
    return GridLadderRecord.model_validate(jsonable_encoder(data))


@dataclass(frozen=True)
class GridContractMeta:
    multiplier: float
    lot_size: float
    qty_precision: int
    taker_fee_rate: float
    min_notional: float


def _fetch_kucoin_futures_contract_meta(symbol_row: SymbolTable) -> GridContractMeta:
    """
    Pull real contract metadata for a KuCoin futures symbol so the grid
    sizer doesn't fall back to placeholder values. Lives in its own function
    so tests can monkeypatch it without booting the KuCoin SDK.
    """
    config = Config()
    futures_api = KucoinFutures(
        key=config.kucoin_key,
        secret=config.kucoin_secret,
        passphrase=config.kucoin_passphrase,
    )
    contract = futures_api.get_contract_spec(symbol_row.get_futures_symbol())
    return GridContractMeta(
        multiplier=contract.multiplier,
        lot_size=contract.lot_size,
        qty_precision=0,
        taker_fee_rate=contract.taker_fee_rate or 0,
        min_notional=0.0,
    )


def _build_margin_sizer(
    session: Session,
    symbol: str,
    exchange: ExchangeId | str,
    market_type: MarketType | str,
) -> KucoinGridMarginRules:
    symbol_row = session.get(SymbolTable, symbol)
    if symbol_row is None:
        raise HTTPException(status_code=404, detail="Symbol not found")

    exchange_value = exchange.value if isinstance(exchange, ExchangeId) else exchange
    market_type_value = (
        market_type.value if isinstance(market_type, MarketType) else market_type
    )

    if exchange_value != ExchangeId.KUCOIN.value:
        raise HTTPException(
            status_code=400,
            detail=f"Grid ladders only support KuCoin, got {exchange_value}",
        )
    if market_type_value != MarketType.FUTURES.value:
        raise HTTPException(
            status_code=400,
            detail=(
                "Grid ladders only support FUTURES market_type, "
                f"got {market_type_value}"
            ),
        )

    contract_meta = _fetch_kucoin_futures_contract_meta(symbol_row)
    min_notional = next(
        (
            row.min_notional
            for row in symbol_row.exchange_values
            if row.exchange_id == ExchangeId.KUCOIN and row.min_notional
        ),
        0.0,
    )
    return KucoinGridMarginRules(
        futures_leverage=symbol_row.futures_leverage,
        qty_precision=contract_meta.qty_precision,
        multiplier=contract_meta.multiplier,
        lot_size=contract_meta.lot_size,
        taker_fee_rate=contract_meta.taker_fee_rate,
        min_notional=min_notional or contract_meta.min_notional,
        price_precision=SymbolsCrud.get_price_precision(
            symbol_row,
            ExchangeId.KUCOIN,
        ),
    )


def _calculate_grid_plan(payload: GridLadderCreate, session: Session):
    try:
        sizer = _build_margin_sizer(
            session,
            payload.symbol,
            payload.exchange,
            payload.market_type,
        )
        grid_options = payload.context.get("grid_ladder", {})
        if not isinstance(grid_options, dict):
            grid_options = {}
        disable_upper_band_short_entries = bool(
            payload.context.get("disable_upper_band_short_entries")
            or grid_options.get("disable_upper_band_short_entries")
        )
        min_entry_contracts = _positive_context_integer(
            payload.context,
            grid_options,
            "min_entry_contracts",
            default=1,
        )
        calculated = calculate_grid_levels(
            range_low=payload.range_low,
            range_high=payload.range_high,
            level_count=payload.level_count,
            total_margin=payload.total_margin,
            sizer=sizer,
            allowed_entry_sides=({"buy"} if disable_upper_band_short_entries else None),
            min_entry_contracts=min_entry_contracts,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except Exception as error:
        rate_limit_detail = kucoin_rate_limit_detail(error)
        if rate_limit_detail is not None:
            raise HTTPException(status_code=429, detail=rate_limit_detail) from error
        raise

    return calculated


def _positive_context_integer(
    context: dict,
    grid_options: dict,
    option_name: str,
    *,
    default: int,
) -> int:
    if option_name in context:
        raw_value = context[option_name]
    elif option_name in grid_options:
        raw_value = grid_options[option_name]
    else:
        return default

    if isinstance(raw_value, bool):
        raise ValueError(f"{option_name} must be a positive integer")
    if isinstance(raw_value, int):
        value = raw_value
    elif isinstance(raw_value, str):
        stripped = raw_value.strip()
        if not stripped:
            raise ValueError(f"{option_name} must be a positive integer")
        try:
            value = int(stripped)
        except ValueError as error:
            raise ValueError(f"{option_name} must be a positive integer") from error
    else:
        raise ValueError(f"{option_name} must be a positive integer")

    if value < 1:
        raise ValueError(f"{option_name} must be a positive integer")
    return value


def _grid_calculation_response(calculated) -> GridCalculation:
    return GridCalculation(
        grid_step=calculated.grid_step,
        levels=[
            GridLevelCalculation(
                level_index=level.level_index,
                price=level.price,
                side=level.side,
                contracts=level.contracts,
                margin_required=level.margin_required,
                take_profit_price=level.take_profit_price,
            )
            for level in calculated.levels
        ],
    )


@grid_ladder_blueprint.post("/calculate", response_model=GridCalculationResponse)
def calculate_grid_ladder(
    payload: GridLadderCreate,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    calculated = _calculate_grid_plan(payload, session)
    return GridCalculationResponse(detail=_grid_calculation_response(calculated))


@grid_ladder_blueprint.post("", response_model=GridLadderResponse)
def post_grid_ladder(
    payload: GridLadderCreate,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    grid_ladder_crud = GridLadderCrud(session)
    bot_crud = BotTableCrud(session)
    if MarketType(payload.market_type) == MarketType.FUTURES:
        active_bot = bot_crud.get_active_for_symbol(payload.symbol, payload.market_type)
        if active_bot is not None:
            bot_crud.update_logs(
                (
                    f"Rejected grid ladder create for {payload.symbol} "
                    f"({payload.algorithm_name}): active or pending bot already owns symbol."
                ),
                active_bot,
            )
            raise HTTPException(
                status_code=400,
                detail="An active or pending bot already exists for this symbol",
            )

    active_ladder = grid_ladder_crud.get_active_for_symbol(payload.symbol)
    if active_ladder is not None:
        grid_ladder_crud.update_logs(
            active_ladder.id,
            (
                f"Rejected grid ladder create for {payload.symbol} "
                f"({payload.algorithm_name}): active grid ladder already owns symbol."
            ),
        )
        raise HTTPException(
            status_code=400,
            detail="An active grid ladder already exists for this symbol",
        )

    active_ladders = grid_ladder_crud.get_active()

    try:
        balance = ConsolidatedAccounts(session=session).get_balance()
        available_fiat_balance = balance.fiat_available
        GridCapitalSettings(session).evaluate_grid_capital(
            active_ladders,
            available_fiat_balance,
            payload.total_margin,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except Exception as error:
        rate_limit_detail = kucoin_rate_limit_detail(error)
        if rate_limit_detail is not None:
            raise HTTPException(status_code=429, detail=rate_limit_detail) from error
        raise

    calculated = _calculate_grid_plan(payload, session)

    reserved_margin = sum(level.margin_required for level in calculated.levels)
    # A pending ladder blocks an exchange change, so create it under the lock
    # that the change takes, and only for the configured exchange.
    with submission_lock(session):
        mismatch = AutotradeCrud(session).venue_mismatch(payload.exchange)
        if mismatch:
            raise HTTPException(status_code=400, detail=mismatch)
        ladder = grid_ladder_crud.create(
            signal_id=payload.signal_id,
            symbol=payload.symbol,
            fiat=payload.fiat,
            exchange=payload.exchange,
            market_type=payload.market_type,
            algorithm_name=payload.algorithm_name,
            range_low=payload.range_low,
            range_high=payload.range_high,
            grid_step=calculated.grid_step,
            level_count=payload.level_count,
            total_margin=payload.total_margin,
            reserved_margin=reserved_margin,
            breakout_low=payload.breakout_low,
            breakout_high=payload.breakout_high,
            context=payload.context,
        )
    grid_ladder_crud.create_levels(
        ladder.id,
        [
            {
                "level_index": level.level_index,
                "price": level.price,
                "side": level.side,
                "contracts": level.contracts,
                "margin_required": level.margin_required,
                "take_profit_price": level.take_profit_price,
            }
            for level in calculated.levels
        ],
    )
    if calculated.logs:
        grid_ladder_crud.update_logs(ladder.id, calculated.logs)
    created_ladder = grid_ladder_crud.get(ladder.id)
    if created_ladder is None:
        raise HTTPException(status_code=500, detail="Grid ladder was not created")

    return GridLadderResponse(
        detail=_grid_ladder_record(created_ladder),
    )


@grid_ladder_blueprint.get("", response_model=GridLadderListResponse)
def list_grid_ladders(
    limit: int = 100,
    offset: int = 0,
    start_date: float | None = None,
    end_date: float | None = None,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    grid_ladder_crud = GridLadderCrud(session)
    ladders = grid_ladder_crud.get_all(
        limit=limit,
        offset=offset,
        start_date=start_date,
        end_date=end_date,
    )
    return GridLadderListResponse(
        detail=[_grid_ladder_record(ladder) for ladder in ladders],
    )


@grid_ladder_blueprint.get("/active", response_model=GridLadderListResponse)
def list_active_grid_ladders(
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    grid_ladder_crud = GridLadderCrud(session)
    ladders = grid_ladder_crud.get_active()
    return GridLadderListResponse(
        detail=[_grid_ladder_record(ladder) for ladder in ladders],
    )


@grid_ladder_blueprint.get("/{ladder_id}", response_model=GridLadderResponse)
def get_grid_ladder_by_id(
    ladder_id: UUID,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    grid_ladder_crud = GridLadderCrud(session)
    ladder = grid_ladder_crud.get(ladder_id)
    if ladder is None:
        raise HTTPException(status_code=404, detail="Grid ladder not found")

    return GridLadderResponse(
        detail=_grid_ladder_record(ladder),
    )


@grid_ladder_blueprint.delete("/{ladder_id}", status_code=204)
def delete_grid_ladder_by_id(
    ladder_id: UUID,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    deleted = GridLadderCrud(session).delete(ladder_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Grid ladder not found")
    return Response(status_code=204)


@grid_ladder_blueprint.post("/{ladder_id}/close", response_model=GridLadderResponse)
def close_grid_ladder_by_id(
    ladder_id: UUID,
    payload: GridLadderCloseRequest,
    session: Session = Depends(get_session),
    _: UserTokenData = Depends(get_current_user),
):
    grid_ladder_crud = GridLadderCrud(session)
    ladder = grid_ladder_crud.update_status_with_context(
        ladder_id,
        GridLadderStatus.closing,
        context_updates={
            "close_reason": payload.reason,
            "cancel_open_orders": payload.cancel_open_orders,
            "close_positions": payload.close_positions,
            "reduce_only": payload.reduce_only,
            **payload.context,
        },
    )
    if ladder is None:
        raise HTTPException(status_code=404, detail="Grid ladder not found")

    return GridLadderResponse(
        detail=_grid_ladder_record(ladder),
    )
