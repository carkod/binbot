import re
from typing import Any, List, Sequence, cast
from uuid import UUID

from pybinbot import (
    AlgoRankingItem,
    BinbotErrors,
    BotBase,
    BotModel,
    BotUpdate,
    ExchangeId,
    MarketType,
    OrderModel,
    Position,
    RecoveryParams,
    SaveBotError,
    Status,
    timestamp,
    ts_to_humandate,
)
from sqlalchemy.orm import QueryableAttribute, selectinload
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import Session, asc, case, col, desc, func, select

from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.tables.bot_table import BotTable
from api.databases.tables.deal_table import DealTable
from api.databases.tables.order_table import ExchangeOrderTable
from api.databases.tables.recovery_bot_table import RecoveryBotTable
from api.databases.tables.symbol_table import SymbolTable
from api.databases.utils import detach_bot_graph, get_db_session

# Deal with SQLModel vs mypy issues
BOT_DEAL_REL = cast(QueryableAttribute[Any], BotTable.deal)
BOT_ORDERS_REL = cast(QueryableAttribute[Any], BotTable.orders)
BOT_RECOVERY_REL = cast(QueryableAttribute[Any], BotTable.recovery_params)
ACTIVE_BOT_STATUSES = (Status.active, Status.pending)


def streaming_bot_filter() -> ColumnElement[bool]:
    """Unsettled exits remain active until their native protection is retired."""
    return col(BotTable.status).in_(ACTIVE_BOT_STATUSES)


class BotEditRejected(ValueError):
    """A configuration edit the bot's current state does not allow."""


class BotTableCrud:
    """
    CRUD for BotTable.

    - If session is injected → it will be reused.
    - If not → a fresh session is created per operation.
    - Always returns ORM objects.
    - runtime_only restricts scalar saves to status/logs unless the caller
      explicitly names configuration_fields. Deal and order state still save.
    """

    def __init__(
        self,
        session: Session | None = None,
        *,
        commit: bool = True,
        runtime_only: bool = False,
    ):
        self._external_session = session
        self._commit = commit
        self._runtime_only = runtime_only

    @staticmethod
    def _order_field_names() -> list[str]:
        return [
            field_name
            for field_name in ExchangeOrderTable.model_fields.keys()
            if field_name not in {"id", "bot", "bot_id"}
        ]

    def _sync_order_fields(
        self, target: ExchangeOrderTable, source: OrderModel | ExchangeOrderTable
    ) -> None:
        for field_name in self._order_field_names():
            if hasattr(source, field_name):
                setattr(target, field_name, getattr(source, field_name))

    def _build_order_row(
        self, order: OrderModel | ExchangeOrderTable, bot_id: UUID | None = None
    ) -> ExchangeOrderTable:
        return ExchangeOrderTable(
            order_type=order.order_type,
            time_in_force=order.time_in_force,
            order_id=str(order.order_id),
            client_oid=order.client_oid,
            requested_qty=order.requested_qty,
            stop_price=order.stop_price,
            order_side=order.order_side,
            pair=order.pair,
            qty=order.qty,
            status=order.status,
            price=order.price,
            deal_type=order.deal_type,
            timestamp=order.timestamp,
            bot_id=bot_id,
        )

    def update_table(self, bot: BotModel | BotTable) -> BotTable:
        """
        Convert a BotModel to BotTable (or return BotTable as-is),
        fully populating deal and orders in a detached manner.
        Safe to attach to a session later for save/commit.
        """
        if isinstance(bot, BotTable):
            return bot

        # Step 1: Copy BotModel fields (except relationships)
        bot_table = BotTable(pair=bot.pair)
        for field_name in BotTable.model_fields.keys():
            if field_name in {
                "deal",
                "orders",
                "recovery_mode_id",
                "recovery_params",
            }:
                continue
            if hasattr(bot, field_name):
                setattr(bot_table, field_name, getattr(bot, field_name))

        # Step 2: Copy DealTable fields
        bot_table.deal = DealTable()
        if bot.deal:
            deal_payload = bot.deal.model_dump()
            for field_name in DealTable.model_fields.keys():
                if field_name in deal_payload:
                    setattr(bot_table.deal, field_name, deal_payload[field_name])

        # Step 3: Copy Orders
        bot_table.orders = []
        for order in getattr(bot, "orders", []):
            bot_table.orders.append(self._build_order_row(order))

        return bot_table

    def update_logs(
        self, log_message: str | list[str], bot: BotModel | BotTable
    ) -> BotTable:
        if not bot:
            raise BinbotErrors("Bot not found")

        ts = ts_to_humandate(ts=timestamp())

        with get_db_session(self._external_session) as s:
            # Get the managed bot instance from the session
            bot_row = s.get(BotTable, UUID(str(bot.id)))
            if not bot_row:
                raise BinbotErrors("Bot not found")

            if isinstance(log_message, list):
                new_logs = [f"[{ts}] {msg}" for msg in log_message]
                bot_row.logs = new_logs + (bot_row.logs or [])
            else:
                if bot_row.logs is None:
                    bot_row.logs = []
                bot_row.logs.append(f"[{ts}] {log_message}")

            flag_modified(bot_row, "logs")
            bot_row.updated_at = timestamp()

            s.add(bot_row)
            s.commit()
            s.refresh(bot_row)
            s.expunge(bot_row)

            return bot_row

    def get(
        self,
        status: Status | None = None,
        start_date: float | None = None,
        end_date: float | None = None,
        limit: int = 200,
        offset: int = 0,
        bot_name: str | None = None,
        include_closed: bool = False,
    ) -> Sequence[BotTable]:

        stmt = select(BotTable).options(
            selectinload(BOT_DEAL_REL),
            selectinload(BOT_ORDERS_REL),
            selectinload(BOT_RECOVERY_REL),
        )

        if status and status != Status.all:
            stmt = stmt.where(BotTable.status == status)
        elif not include_closed:
            stmt = stmt.where(BotTable.status != Status.closed)

        if start_date:
            stmt = stmt.where(BotTable.created_at >= int(start_date))

        if end_date:
            stmt = stmt.where(BotTable.created_at <= int(end_date))

        if bot_name:
            bot_name = re.sub(r"[^\w\s\-']", "", bot_name.strip())
            stmt = stmt.where(BotTable.name == bot_name)

        stmt = (
            stmt.order_by(
                case((BotTable.status == Status.active, 1), else_=2),
                desc(BotTable.created_at),
                asc(BotTable.pair),
            )
            .limit(limit)
            .offset(offset)
        )

        with get_db_session(self._external_session) as s:
            bots = s.exec(stmt).unique().all()
            for bot in bots:
                detach_bot_graph(s, bot)
            return bots

    def get_one(
        self,
        bot_id: str | None = None,
        symbol: str | None = None,
        status: Status | None = None,
        position: Position | None = None,
        include_closed: bool = False,
    ) -> BotTable:

        with get_db_session(self._external_session) as s:
            stmt = select(BotTable).options(
                selectinload(BOT_DEAL_REL),
                selectinload(BOT_ORDERS_REL),
                selectinload(BOT_RECOVERY_REL),
            )

            if bot_id:
                stmt = stmt.where(BotTable.id == UUID(bot_id))

            elif symbol:
                stmt = stmt.where(BotTable.pair == symbol)

                if position and (not status or status == Status.all):
                    stmt = stmt.where(BotTable.position == position)

            else:
                raise BinbotErrors("Invalid bot id or symbol")

            if status and status != Status.all:
                stmt = stmt.where(BotTable.status == status)
            elif not include_closed:
                stmt = stmt.where(BotTable.status != Status.closed)

            bot = s.exec(stmt).first()

            if not bot:
                raise BinbotErrors("Bot not found")

            detach_bot_graph(s, bot)
            return bot

    # --------------------------------------------------
    # Create / Save / Delete
    # --------------------------------------------------

    def create(self, data: BotBase) -> BotTable:
        new_bot = BotTable(
            **data.model_dump(exclude={"recovery_params"}),
            deal=DealTable(),
            orders=[],
        )
        if data.recovery_params is not None:
            new_bot.recovery_params = RecoveryBotTable(
                **data.recovery_params.model_dump()
            )

        with get_db_session(self._external_session) as s:
            # The settings, never the request, say where a bot trades.
            new_bot.exchange_id = AutotradeCrud(s).get_settings().exchange_id
            if data.market_type == MarketType.FUTURES:
                symbol = s.get(SymbolTable, data.pair)
                if symbol is not None:
                    if "futures_leverage" not in data.model_fields_set:
                        new_bot.futures_leverage = symbol.futures_leverage
                    self.cap_leverage_to_exchange(new_bot, symbol)
            s.add(new_bot)
            s.flush()
            if self._commit:
                s.commit()
            s.refresh(new_bot)
            detach_bot_graph(s, new_bot)

        return new_bot

    @staticmethod
    def cap_leverage_to_exchange(bot: BotTable, symbol: SymbolTable) -> None:
        """Lower the bot's leverage to the most its market allows.

        The market's limit comes from the symbol link of the bot's exchange
        (it is per market, for example 3x on Hyperliquid's GALA).
        A higher leverage would be refused when the leverage is set before
        the entry. Lowering it keeps margin per contract higher, so notional
        and the stop's risk budget only shrink. A link with no limit leaves
        the leverage as it is.
        """
        exchange_id = bot.exchange_id
        max_leverage = next(
            (
                link.max_leverage
                for link in symbol.exchange_values or []
                if link.exchange_id == exchange_id
            ),
            None,
        )
        if max_leverage is None or bot.futures_leverage <= max_leverage:
            return
        bot.logs = [
            *bot.logs,
            f"[{ts_to_humandate(timestamp())}] Leverage capped from "
            f"{bot.futures_leverage}x to {max_leverage}x: {symbol.id} allows at "
            f"most {max_leverage}x on {ExchangeId(exchange_id).value}",
        ]
        bot.futures_leverage = max_leverage

    def save(
        self,
        data: BotModel | BotTable,
        *,
        configuration_fields: set[str] | None = None,
        recovery_params_submitted: bool = False,
        recovery_params: RecoveryParams | None = None,
    ) -> BotTable:
        with get_db_session(self._external_session) as s:
            # Fetch the existing bot from DB (already attached to session)
            bot_row = s.get(BotTable, UUID(str(data.id)))
            if not bot_row:
                raise SaveBotError("Bot not found")

            if not bot_row.deal:
                raise SaveBotError("Bot must have associated deal")

            # Convert BotModel to BotTable if needed (detached)
            data_table = self.update_table(data)

            # Update scalar fields on the managed bot_row
            for field_name in BotTable.model_fields.keys():
                if field_name in {
                    "id",
                    "deal",
                    "orders",
                    "deal_id",
                    "recovery_mode_id",
                    "recovery_params",
                    "updated_at",
                }:
                    continue
                # Streaming snapshots can predate a terminal edit. Only an
                # intentional configuration change may write those fields.
                if (
                    self._runtime_only
                    and field_name not in {"status", "logs"}
                    and field_name not in (configuration_fields or ())
                ):
                    continue
                if hasattr(data_table, field_name):
                    setattr(bot_row, field_name, getattr(data_table, field_name))

            if recovery_params_submitted:
                self._apply_recovery_params(s, bot_row, recovery_params)

            # Update deal fields (preserve existing deal.id)
            for field_name in DealTable.model_fields.keys():
                if field_name in {"id", "bot"}:
                    continue
                if hasattr(data_table.deal, field_name):
                    setattr(
                        bot_row.deal, field_name, getattr(data_table.deal, field_name)
                    )

            # Check before the order queries below: their autoflush clears
            # the change history.
            changed = s.is_modified(bot_row) or s.is_modified(bot_row.deal)
            if bot_row.recovery_params is not None:
                changed = changed or s.is_modified(bot_row.recovery_params)

            # Sync orders
            for order_data in data_table.orders:
                existing = s.exec(
                    select(ExchangeOrderTable).where(
                        ExchangeOrderTable.order_id == str(order_data.order_id)
                    )
                ).first()

                if existing is None and order_data.client_oid is not None:
                    existing = s.exec(
                        select(ExchangeOrderTable).where(
                            ExchangeOrderTable.bot_id == bot_row.id,
                            ExchangeOrderTable.client_oid == order_data.client_oid,
                        )
                    ).first()
                    if (
                        existing is not None
                        and str(order_data.order_id)
                        == f"pending:{order_data.client_oid}"
                    ):
                        # A stale tick must not turn an acknowledged order back
                        # into its pre-submission placeholder or erase its fills.
                        continue

                if existing:
                    self._sync_order_fields(existing, order_data)
                    changed = changed or s.is_modified(existing)
                else:
                    new_order = self._build_order_row(order_data, bot_id=bot_row.id)
                    s.add(new_order)
                    changed = True

            if changed:
                bot_row.updated_at = timestamp()

            s.add(bot_row)
            s.flush()
            if self._commit:
                s.commit()
            s.refresh(bot_row)
            detach_bot_graph(s, bot_row)

            return bot_row

    @staticmethod
    def _apply_recovery_params(
        s: Session, bot_row: BotTable, recovery_params: RecoveryParams | None
    ) -> None:
        if recovery_params is None:
            recovery_row = bot_row.recovery_params
            bot_row.recovery_params = None
            bot_row.recovery_mode_id = None
            if recovery_row is not None:
                s.delete(recovery_row)
        elif bot_row.recovery_params is None:
            bot_row.recovery_params = RecoveryBotTable(**recovery_params.model_dump())
        else:
            for field_name in RecoveryParams.model_fields:
                setattr(
                    bot_row.recovery_params,
                    field_name,
                    getattr(recovery_params, field_name),
                )
            bot_row.recovery_params.updated_at = timestamp()

    def update_configuration(self, bot_id: str, update: BotUpdate) -> BotTable:
        """Write only the submitted configuration fields of a bot.

        `save` copies the whole bot, including its deal and orders, from a copy
        loaded earlier; a deal change committed in between (streaming recording
        an entry order's client id) would be overwritten. This reads the bot and
        writes the submitted columns in one transaction and never touches the
        deal or orders, so a concurrent deal write survives. The rules that
        span fields are checked on the merged bot, from this same read.
        """
        sent = set(update.model_fields_set)
        with get_db_session(self._external_session) as s:
            bot_row = s.exec(
                select(BotTable)
                .where(BotTable.id == UUID(bot_id))
                .options(
                    selectinload(BOT_DEAL_REL),
                    selectinload(BOT_ORDERS_REL),
                    selectinload(BOT_RECOVERY_REL),
                )
            ).first()
            if bot_row is None or bot_row.status == Status.closed:
                raise BinbotErrors("Bot not found")
            entry_fields = {"entry_mode", "entry_price", "entry_expires_at"}
            if bot_row.deal.entry_client_oid is not None or bot_row.orders:
                if any(
                    field in sent and getattr(update, field) != getattr(bot_row, field)
                    for field in entry_fields
                ):
                    raise BotEditRejected(
                        "Entry settings cannot change after order submission"
                    )
            saved = BotModel.dump_from_table(bot_row).model_dump()
            merged = BotBase.model_validate(
                {**saved, **update.model_dump(include=sent)}
            )
            # pybinbot's model can carry fields that no column stores, for
            # example signal_id, and clients send whole bots back.
            for field in sent & BotTable.model_fields.keys():
                setattr(bot_row, field, getattr(merged, field))
            if "recovery_params" in sent:
                self._apply_recovery_params(s, bot_row, merged.recovery_params)
            # A submitted order already set the position's leverage.
            unordered = bot_row.deal.entry_client_oid is None and not bot_row.orders
            if unordered and bot_row.market_type == MarketType.FUTURES:
                symbol = s.get(SymbolTable, bot_row.pair)
                if symbol is not None:
                    self.cap_leverage_to_exchange(bot_row, symbol)
            if s.is_modified(bot_row) or (
                bot_row.recovery_params is not None
                and s.is_modified(bot_row.recovery_params)
            ):
                bot_row.updated_at = timestamp()
            s.add(bot_row)
            s.flush()
            if self._commit:
                s.commit()
            s.refresh(bot_row)
            detach_bot_graph(s, bot_row)
            return bot_row

    def complete_with_recovery(self, source: BotModel, recovery: BotBase) -> BotTable:
        """Commit a confirmed source close and its one pending recovery together."""
        with get_db_session(self._external_session) as session:
            source_row = session.exec(
                select(BotTable)
                .where(BotTable.id == source.id)
                .with_for_update(of=BotTable)
            ).first()
            if source_row is None:
                raise SaveBotError("Recovery source bot not found")
            child_params = session.exec(
                select(RecoveryBotTable).where(
                    RecoveryBotTable.source_bot_id == source.id
                )
            ).first()
            if child_params is not None:
                child = (
                    session.exec(
                        select(BotTable).where(
                            BotTable.recovery_mode_id == child_params.id
                        )
                    )
                    .unique()
                    .one()
                )
                detach_bot_graph(session, child)
                return child
            if source_row.status == Status.completed:
                detach_bot_graph(session, source_row)
                return source_row
            if source.deal.closing_price <= 0 or source.deal.current_position_qty != 0:
                raise SaveBotError(
                    "Recovery requires a confirmed flat source with an execution price"
                )
            source.status = Status.completed
            transaction = BotTableCrud(
                session, commit=False, runtime_only=self._runtime_only
            )
            transaction.save(source)
            child = transaction.create(recovery)
            if self._commit:
                session.commit()
            return child

    def delete(self, bot_ids: List[str]) -> List[str]:
        with get_db_session(self._external_session) as s:
            for id_str in bot_ids:
                bot = s.get(BotTable, UUID(id_str))
                if bot:
                    s.delete(bot)
            s.commit()

        return bot_ids

    # --------------------------------------------------
    # Orders
    # --------------------------------------------------
    def get_order(self, order_id: str) -> ExchangeOrderTable:
        with get_db_session(self._external_session) as s:
            order = s.exec(
                select(ExchangeOrderTable).where(
                    ExchangeOrderTable.order_id == order_id
                )
            ).first()

            if not order:
                raise BinbotErrors("Order not found")

            s.expunge(order)
            return order

    def update_order(self, order: OrderModel) -> ExchangeOrderTable:
        with get_db_session(self._external_session) as s:
            existing = s.exec(
                select(ExchangeOrderTable).where(
                    ExchangeOrderTable.order_id == str(order.order_id)
                )
            ).first()

            if not existing:
                raise BinbotErrors("Order not found")

            self._sync_order_fields(existing, order)

            s.add(existing)
            s.commit()
            s.refresh(existing)
            s.expunge(existing)

            return existing

    def delete_order(self, order_id: str, bot_id: str | None = None) -> str:
        with get_db_session(self._external_session) as s:
            stmt = select(ExchangeOrderTable).where(
                ExchangeOrderTable.order_id == order_id
            )
            if bot_id:
                stmt = stmt.where(ExchangeOrderTable.bot_id == UUID(str(bot_id)))
            order = s.exec(stmt).first()

            if not order:
                raise BinbotErrors("Order not found")

            s.delete(order)
            s.commit()

        return str(order_id)

    # --------------------------------------------------
    # Utility
    # --------------------------------------------------

    def get_list_algo(self, include_closed: bool = False) -> list[AlgoRankingItem]:
        """
        Query all bots, group by name, and return a list of AlgoRankingItem
        with non-repeating bot names, their counts, and aggregated profit,
        ordered from highest bot_profit to lowest.
        """
        stmt = (
            select(
                BotTable.name,
                func.count(1).label("count"),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                DealTable.closing_price > 0,
                                (DealTable.closing_price - DealTable.opening_price)
                                / func.nullif(DealTable.opening_price, 0)
                                * case(
                                    (BotTable.position == Position.short, -1), else_=1
                                ),
                            ),
                            else_=0.0,
                        )
                    ),
                    0,
                ).label("bot_profit"),
            )
            .outerjoin(BOT_DEAL_REL)
            .group_by(BotTable.name)
            .order_by(desc("bot_profit"))
        )
        if not include_closed:
            stmt = stmt.where(BotTable.status != Status.closed)

        with get_db_session(self._external_session) as s:
            rows = s.exec(stmt).all()

        return [
            AlgoRankingItem(name=name, count=count, bot_profit=bot_profit)
            for name, count, bot_profit in rows
        ]

    def get_active_pairs(self) -> Sequence[str]:
        stmt = select(BotTable.pair).where(streaming_bot_filter())

        with get_db_session(self._external_session) as s:
            return s.exec(stmt).all()

    def get_active_for_symbol(
        self,
        symbol: str,
        market_type: Any | None = None,
    ) -> BotTable | None:
        stmt = (
            select(BotTable)
            .where(BotTable.pair == symbol)
            .where(streaming_bot_filter())
            .options(selectinload(BOT_DEAL_REL))
            .options(selectinload(BOT_ORDERS_REL))
            .options(selectinload(BOT_RECOVERY_REL))
        )
        if market_type is not None:
            stmt = stmt.where(BotTable.market_type == market_type)

        with get_db_session(self._external_session) as s:
            bot = s.exec(stmt).first()
            if bot is not None:
                detach_bot_graph(s, bot)
            return bot
