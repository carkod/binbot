import re
from abc import ABC, abstractmethod
from contextlib import nullcontext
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

from api.databases.crud.autotrade_crud import AutotradeCrud, PaperAutotradeCrud
from api.databases.tables.bot_table import BotTable, BotTableBase
from api.databases.tables.deal_table import DealBase, DealTable
from api.databases.tables.order_table import (
    ExchangeOrderTable,
    OrderTableBase,
)
from api.databases.tables.recovery_bot_table import RecoveryBotTable
from api.databases.tables.symbol_table import SymbolTable
from api.databases.utils import detach_bot_graph, get_db_session
from api.tools.utils import submission_lock

# Deal with SQLModel vs mypy issues
BOT_DEAL_REL = cast(QueryableAttribute[Any], BotTable.deal)
BOT_ORDERS_REL = cast(QueryableAttribute[Any], BotTable.orders)
BOT_RECOVERY_REL = cast(QueryableAttribute[Any], BotTable.recovery_params)
ACTIVE_BOT_STATUSES = (Status.active, Status.pending)


def streaming_bot_filter(bot_table: type[BotTableBase]) -> ColumnElement[bool]:
    """Unsettled exits remain active until their native protection is retired."""
    return col(bot_table.status).in_(ACTIVE_BOT_STATUSES)


class LiveBotCapacityError(BinbotErrors):
    """A new live bot would exceed the configured active and pending limit."""


def require_live_bot_slot(session: Session, limit: int) -> None:
    """Check the live slot count while holding the submission lock."""
    occupied = session.exec(
        select(func.count()).select_from(BotTable).where(streaming_bot_filter(BotTable))
    ).one()
    if occupied >= limit:
        raise LiveBotCapacityError(f"Active bot limit reached ({occupied}/{limit})")


class BotEditRejected(ValueError):
    """A configuration edit the bot's current state does not allow."""


class BotCrudBase[
    BotRow: BotTableBase,
    DealRow: DealBase,
    OrderRow: OrderTableBase,
](ABC):
    """
    CRUD for one set of bot tables: a bot table with its deal and order
    tables. BotTableCrud works on the live tables, PaperBotCrud (paper_bot_crud.py)
    on the paper trading tables; the queries are the same, so the two cannot drift apart.

    - If session is injected → it will be reused.
    - If not → a fresh session is created per operation.
    - Always returns ORM objects.
    - runtime_only restricts scalar saves to status/logs unless the caller
      explicitly names configuration_fields. Deal and order state still save.
    """

    bot_table: type[BotRow]
    deal_table: type[DealRow]
    order_table: type[OrderRow]
    # Settings that say where a new bot trades.
    settings_crud: type[AutotradeCrud] | type[PaperAutotradeCrud]
    # Relationships loaded with every bot.
    eager_loads: tuple[QueryableAttribute[Any], ...]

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

    def _order_field_names(self) -> list[str]:
        return [
            field_name
            for field_name in self.order_table.model_fields.keys()
            if field_name not in {"id", "bot", "bot_id"}
        ]

    def _sync_order_fields(
        self, target: OrderTableBase, source: OrderModel | OrderTableBase
    ) -> None:
        for field_name in self._order_field_names():
            if hasattr(source, field_name):
                setattr(target, field_name, getattr(source, field_name))

    def _build_order_row(
        self, order: OrderModel | OrderTableBase, bot_id: UUID | None = None
    ) -> OrderRow:
        return self.order_table(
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

    def update_table(self, bot: BotModel | BotRow) -> BotRow:
        """
        Convert a BotModel to a row of this bot table (or return such a row
        as-is), fully populating deal and orders in a detached manner.
        Safe to attach to a session later for save/commit.
        """
        if isinstance(bot, self.bot_table):
            return bot

        # Step 1: Copy BotModel fields (except relationships)
        bot_table = self.bot_table(pair=bot.pair)
        for field_name in self.bot_table.model_fields.keys():
            if field_name in {
                "deal",
                "orders",
                "recovery_mode_id",
                "recovery_params",
            }:
                continue
            if hasattr(bot, field_name):
                setattr(bot_table, field_name, getattr(bot, field_name))

        # Step 2: Copy deal fields
        bot_table.deal = self.deal_table()
        if bot.deal:
            deal_payload = bot.deal.model_dump()
            for field_name in self.deal_table.model_fields.keys():
                if field_name in deal_payload:
                    setattr(bot_table.deal, field_name, deal_payload[field_name])

        # Step 3: Copy Orders
        bot_table.orders = [
            self._build_order_row(order) for order in getattr(bot, "orders", [])
        ]

        return bot_table

    def update_logs(
        self, log_message: str | list[str], bot: BotModel | BotRow
    ) -> BotRow:
        if not bot:
            raise BinbotErrors("Bot not found")

        ts = ts_to_humandate(ts=timestamp())

        with get_db_session(self._external_session) as s:
            # Get the managed bot instance from the session
            bot_row = s.get(self.bot_table, UUID(str(bot.id)))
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
    ) -> Sequence[BotRow]:

        stmt = select(self.bot_table).options(
            *(selectinload(relationship) for relationship in self.eager_loads)
        )

        if status and status != Status.all:
            stmt = stmt.where(self.bot_table.status == status)
        elif not include_closed:
            stmt = stmt.where(self.bot_table.status != Status.closed)

        if start_date:
            stmt = stmt.where(self.bot_table.created_at >= int(start_date))

        if end_date:
            stmt = stmt.where(self.bot_table.created_at <= int(end_date))

        if bot_name:
            bot_name = re.sub(r"[^\w\s\-']", "", bot_name.strip())
            stmt = stmt.where(self.bot_table.name == bot_name)

        stmt = (
            stmt.order_by(
                case((self.bot_table.status == Status.active, 1), else_=2),
                desc(self.bot_table.created_at),
                asc(self.bot_table.pair),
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
    ) -> BotRow:

        with get_db_session(self._external_session) as s:
            stmt = select(self.bot_table).options(
                *(selectinload(relationship) for relationship in self.eager_loads)
            )

            if bot_id:
                stmt = stmt.where(self.bot_table.id == UUID(bot_id))

            elif symbol:
                stmt = stmt.where(self.bot_table.pair == symbol)

                if position and (not status or status == Status.all):
                    stmt = stmt.where(self.bot_table.position == position)

            else:
                raise BinbotErrors("Invalid bot id or symbol")

            if status and status != Status.all:
                stmt = stmt.where(self.bot_table.status == status)
            elif not include_closed:
                stmt = stmt.where(self.bot_table.status != Status.closed)

            bot = s.exec(stmt).first()

            if not bot:
                raise BinbotErrors("Bot not found")

            detach_bot_graph(s, bot)
            return bot

    # --------------------------------------------------
    # Create / Save / Delete
    # --------------------------------------------------

    def create(self, data: BotBase) -> BotRow:
        new_bot = self.bot_table(
            **data.model_dump(exclude={"recovery_params"}),
            deal=self.deal_table(),
            orders=[],
        )

        with get_db_session(self._external_session) as s:
            self.apply_recovery_params(s, new_bot, data.recovery_params)
            # The settings, never the request, say where a bot trades.
            new_bot.exchange_id = self.settings_crud(s).get_settings().exchange_id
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
    def cap_leverage_to_exchange(bot: BotTableBase, symbol: SymbolTable) -> None:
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
        data: BotModel | BotRow,
        *,
        configuration_fields: set[str] | None = None,
        recovery_params_submitted: bool = False,
        recovery_params: RecoveryParams | None = None,
    ) -> BotRow:
        with get_db_session(self._external_session) as s:
            # Fetch the existing bot from DB (already attached to session)
            bot_row = s.get(self.bot_table, UUID(str(data.id)))
            if not bot_row:
                raise SaveBotError("Bot not found")

            if not bot_row.deal:
                raise SaveBotError("Bot must have associated deal")

            # Convert BotModel to BotTable if needed (detached)
            data_table = self.update_table(data)

            # Update scalar fields on the managed bot_row
            for field_name in self.bot_table.model_fields.keys():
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

            recovery_changed = recovery_params_submitted and self.apply_recovery_params(
                s, bot_row, recovery_params
            )

            # Update deal fields (preserve existing deal.id)
            for field_name in self.deal_table.model_fields.keys():
                # total_funding is not part of BotModel: record_funding writes it.
                if field_name in {"id", "bot", "total_funding"}:
                    continue
                if hasattr(data_table.deal, field_name):
                    setattr(
                        bot_row.deal, field_name, getattr(data_table.deal, field_name)
                    )

            # Check before the order queries below: their autoflush clears
            # the change history.
            changed = (
                s.is_modified(bot_row)
                or s.is_modified(bot_row.deal)
                or recovery_changed
            )

            # Sync orders
            for order_data in data_table.orders:
                existing = s.exec(
                    select(self.order_table).where(
                        self.order_table.order_id == str(order_data.order_id)
                    )
                ).first()

                if existing is None and order_data.client_oid is not None:
                    existing = s.exec(
                        select(self.order_table).where(
                            self.order_table.bot_id == bot_row.id,
                            self.order_table.client_oid == order_data.client_oid,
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

    @abstractmethod
    def apply_recovery_params(
        self,
        s: Session,
        bot_row: BotRow,
        recovery_params: RecoveryParams | None,
    ) -> bool:
        """Store the recovery link a bot was given, or remove it.

        Returns whether a recovery row changed, so the bot's updated_at moves.
        """

    def update_configuration(self, bot_id: str, update: BotUpdate) -> BotRow:
        """Write only the submitted configuration fields of a bot.

        `save` copies the whole bot, including its deal and orders, from a copy
        loaded earlier; a deal change committed in between (streaming recording
        an entry order's client id) would be overwritten. This reads the bot and
        writes the submitted columns in one transaction and never touches the
        deal or orders, so a concurrent deal write survives. The rules that
        span fields are checked on the merged bot, from this same read.
        """
        sent = set(update.model_fields_set)
        checks_capacity = (
            self.bot_table is BotTable
            and "status" in sent
            and update.status in ACTIVE_BOT_STATUSES
        )
        with (
            get_db_session(self._external_session) as s,
            submission_lock(s) if checks_capacity else nullcontext(),
        ):
            statement = (
                select(self.bot_table)
                .where(self.bot_table.id == UUID(bot_id))
                .options(
                    *(selectinload(relationship) for relationship in self.eager_loads)
                )
            )
            if checks_capacity:
                statement = statement.with_for_update(of=self.bot_table)
            bot_row = s.exec(statement).first()
            if bot_row is None or bot_row.status == Status.closed:
                raise BinbotErrors("Bot not found")
            if checks_capacity and bot_row.status not in ACTIVE_BOT_STATUSES:
                try:
                    require_live_bot_slot(
                        s,
                        self.settings_crud(s).get_settings().max_active_autotrade_bots,
                    )
                except LiveBotCapacityError as error:
                    raise BotEditRejected(str(error)) from error
            changed = {
                field
                for field in sent & self.bot_table.model_fields.keys()
                if getattr(update, field) != getattr(bot_row, field)
            }
            ordered = bot_row.deal.entry_client_oid is not None or bool(bot_row.orders)
            if ordered and changed & {"entry_mode", "entry_price", "entry_expires_at"}:
                raise BotEditRejected(
                    "Entry settings cannot change after order submission"
                )
            # The orders and position stay on the market they were opened on, so
            # a bot that moved away would leave them unmanaged.
            # A pending bot counts as open before it sends an order: a pair
            # change could give one pair two open bots.
            if (ordered or bot_row.status in ACTIVE_BOT_STATUSES) and changed & {
                "pair",
                "market_type",
                "position",
            }:
                raise BotEditRejected(
                    "The pair, market and position cannot change after the trade starts"
                )
            saved = BotModel.dump_from_table(bot_row).model_dump()
            merged = BotBase.model_validate(
                {**saved, **update.model_dump(include=sent)}
            )
            # pybinbot's model can carry fields that no column stores, for
            # example signal_id, and clients send whole bots back.
            for field in sent & self.bot_table.model_fields.keys():
                setattr(bot_row, field, getattr(merged, field))
            recovery_changed = "recovery_params" in sent and self.apply_recovery_params(
                s, bot_row, merged.recovery_params
            )
            # A submitted order already set the position's leverage.
            unordered = bot_row.deal.entry_client_oid is None and not bot_row.orders
            if unordered and bot_row.market_type == MarketType.FUTURES:
                symbol = s.get(SymbolTable, bot_row.pair)
                if symbol is not None:
                    self.cap_leverage_to_exchange(bot_row, symbol)
            if s.is_modified(bot_row) or recovery_changed:
                bot_row.updated_at = timestamp()
            s.add(bot_row)
            s.flush()
            if self._commit:
                s.commit()
            s.refresh(bot_row)
            detach_bot_graph(s, bot_row)
            return bot_row

    @abstractmethod
    def complete_with_recovery(self, source: BotModel, recovery: BotBase) -> BotRow:
        """Complete a source bot whose close is confirmed.

        Returns the bot that carries on: the recovery bot, or the completed
        source when no recovery bot opens.
        """

    def delete(self, bot_ids: List[str]) -> List[str]:
        with get_db_session(self._external_session) as s:
            for id_str in bot_ids:
                bot = s.get(self.bot_table, UUID(id_str))
                if bot:
                    s.delete(bot)
            s.commit()

        return bot_ids

    # --------------------------------------------------
    # Orders
    # --------------------------------------------------
    def get_order(self, order_id: str) -> OrderRow:
        with get_db_session(self._external_session) as s:
            order = s.exec(
                select(self.order_table).where(self.order_table.order_id == order_id)
            ).first()

            if not order:
                raise BinbotErrors("Order not found")

            s.expunge(order)
            return order

    def update_order(self, order: OrderModel) -> OrderRow:
        with get_db_session(self._external_session) as s:
            existing = s.exec(
                select(self.order_table).where(
                    self.order_table.order_id == str(order.order_id)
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
            stmt = select(self.order_table).where(self.order_table.order_id == order_id)
            if bot_id:
                stmt = stmt.where(self.order_table.bot_id == UUID(str(bot_id)))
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
        bot = self.bot_table
        deal = self.deal_table
        stmt = (
            select(
                bot.name,
                func.count(1).label("count"),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                deal.closing_price > 0,
                                (deal.closing_price - deal.opening_price)
                                / func.nullif(deal.opening_price, 0)
                                * case((bot.position == Position.short, -1), else_=1),
                            ),
                            else_=0.0,
                        )
                    ),
                    0,
                ).label("bot_profit"),
            )
            .outerjoin(cast(QueryableAttribute[Any], bot.deal))
            .group_by(bot.name)
            .order_by(desc("bot_profit"))
        )
        if not include_closed:
            stmt = stmt.where(bot.status != Status.closed)

        with get_db_session(self._external_session) as s:
            rows = s.exec(stmt).all()

        return [
            AlgoRankingItem(name=name, count=count, bot_profit=bot_profit)
            for name, count, bot_profit in rows
        ]

    def get_active_pairs(self) -> Sequence[str]:
        stmt = select(self.bot_table.pair).where(streaming_bot_filter(self.bot_table))

        with get_db_session(self._external_session) as s:
            return s.exec(stmt).all()

    def get_active_for_symbol(
        self,
        symbol: str,
        market_type: Any | None = None,
    ) -> BotRow | None:
        stmt = (
            select(self.bot_table)
            .where(self.bot_table.pair == symbol)
            .where(streaming_bot_filter(self.bot_table))
            .options(*(selectinload(relationship) for relationship in self.eager_loads))
        )
        if market_type is not None:
            stmt = stmt.where(self.bot_table.market_type == market_type)

        with get_db_session(self._external_session) as s:
            bot = s.exec(stmt).first()
            if bot is not None:
                detach_bot_graph(s, bot)
            return bot


class BotTableCrud(BotCrudBase[BotTable, DealTable, ExchangeOrderTable]):
    """
    CRUD for live bots: the bot, deal and exchange_order tables.

    Live bots can open a recovery bot when their stop fills.
    """

    bot_table = BotTable
    deal_table = DealTable
    order_table = ExchangeOrderTable
    settings_crud = AutotradeCrud
    eager_loads = (BOT_DEAL_REL, BOT_ORDERS_REL, BOT_RECOVERY_REL)

    def apply_recovery_params(
        self,
        s: Session,
        bot_row: BotTable,
        recovery_params: RecoveryParams | None,
    ) -> bool:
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
        return bot_row.recovery_params is not None and s.is_modified(
            bot_row.recovery_params
        )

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
