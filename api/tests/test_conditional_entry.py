from contextlib import contextmanager, nullcontext
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pybinbot import (
    FuturesBalance,
    BinbotErrors,
    BotModel,
    DealType,
    EntryMode,
    ExchangeId,
    HyperliquidErrors,
    HyperliquidOrderRejected,
    MarketType,
    OrderBase,
    OrderSide,
    OrderStatus,
    Position,
    Status,
)
from sqlmodel import Session, SQLModel, create_engine

from api.bots.routes import activate_bot
from api.databases.crud.autotrade_crud import AutotradeCrud
from api.databases.crud.bot_crud import BotTableCrud
from api.databases.tables.autotrade_table import AutotradeTable
from api.databases.tables.bot_table import BotTable
from api.databases.tables.deal_table import DealTable
from api.tools.utils import submission_guard
from api.deals.conditional_entry import (
    ConditionalEntry,
    ConditionalEntryClosed,
    ConditionalEntryExpired,
    EntryCapacityError,
)
from .test_kucoin_futures_contract_sizing import (
    exchange_order,
    live_position,
    make_sizing_deal,
)
from streaming.futures_position import FuturesPosition
from streaming.lifecycle import Lifecycle


@pytest.fixture
def conditional_deal(monkeypatch):
    execution = make_sizing_deal(fiat_order_size=100, multiplier=1)
    bot = execution.active_bot
    bot.market_type = MarketType.FUTURES
    bot.entry_mode = EntryMode.conditional_limit
    bot.entry_price = 10
    bot.entry_expires_at = 100_000
    bot.status = Status.pending
    execution.fiat = "USDT"
    execution.contract_spec.tick_size = 0.1
    execution.tick_size = 0.1
    execution.controller = SimpleNamespace(
        save=Mock(), delete=Mock(), update_logs=Mock()
    )
    execution.body_capped_entry_limit_price = Mock(
        side_effect=AssertionError("Explicit limit must be preserved")
    )
    execution.prepare_entry_limit_price = Mock(
        side_effect=AssertionError("Explicit limit must not be repriced")
    )
    execution.futures_api.place_futures_limit_order = Mock(
        return_value=OrderBase(
            order_id="entry",
            pair=bot.pair,
            order_type="limit",
            order_side="sell",
            qty=9,
            price=0,
            timestamp=2000,
            time_in_force="GTC",
            status=OrderStatus.NEW,
            deal_type=DealType.base_order,
        )
    )
    session = Mock()
    session.exec.return_value.one.return_value = 0
    monkeypatch.setattr(
        "api.deals.conditional_entry.submission_guard",
        lambda *_: nullcontext((bot, session)),
    )
    monkeypatch.setattr(
        "api.deals.futures.futures_deal.FuturesPositionDeal.settings_crud",
        staticmethod(
            lambda _session: SimpleNamespace(
                get_settings=lambda: SimpleNamespace(max_active_autotrade_bots=10),
                venue_mismatch=lambda _exchange: None,
            )
        ),
    )
    monkeypatch.setattr("api.deals.conditional_entry.timestamp", lambda: 2000)
    balance = Mock(
        return_value=FuturesBalance(currency="USDT", available=100, equity=100)
    )
    execution.futures_api.get_balance = balance
    return execution, balance


@pytest.mark.parametrize(
    "position, price, expected",
    [(Position.short, 10.01, 10.1), (Position.long, 10.29, 10.2)],
)
def test_activation_submits_limit_rounded_without_worsening_price(
    conditional_deal, position, price, expected
):
    execution, _ = conditional_deal
    execution.active_bot.position = position
    execution.active_bot.entry_price = price
    result = execution.open_deal()
    args = execution.futures_api.place_futures_limit_order.call_args.kwargs
    assert args["price"] == expected
    assert args["post_only"] is False
    assert args["client_oid"] == result.deal.entry_client_oid
    assert execution.required_margin_for_contracts(args["size"], args["price"]) <= 100
    assert result.status == Status.pending


def test_limit_is_placed_right_away_even_when_the_market_has_not_reached_it(
    conditional_deal,
):
    execution, balance = conditional_deal
    execution.active_bot.position = Position.short
    execution.active_bot.entry_price = 11
    result = execution.open_deal()
    args = execution.futures_api.place_futures_limit_order.call_args.kwargs
    assert args["price"] == pytest.approx(11)
    assert result.status == Status.pending
    assert result.deal.entry_client_oid == args["client_oid"]
    balance.assert_called_once()


def test_manual_activation_submits_the_limit_order_immediately(conditional_deal):
    execution, _ = conditional_deal
    execution.active_bot.status = Status.inactive
    result = execution.open_deal()
    execution.futures_api.place_futures_limit_order.assert_called_once()
    assert result.status == Status.pending
    assert result.deal.entry_client_oid is not None
    assert len(result.orders) == 1


def test_activation_without_a_free_slot_leaves_candidate_inactive(
    conditional_deal, monkeypatch
):
    execution, _ = conditional_deal
    execution.active_bot.status = Status.inactive

    def slots(limit):
        monkeypatch.setattr(
            "api.deals.futures.futures_deal.FuturesPositionDeal.settings_crud",
            staticmethod(
                lambda _session: SimpleNamespace(
                    get_settings=lambda: SimpleNamespace(
                        max_active_autotrade_bots=limit
                    ),
                    venue_mismatch=lambda _exchange: None,
                )
            ),
        )

    slots(0)
    with pytest.raises(BinbotErrors, match="Active bot limit reached"):
        execution.open_deal()
    assert execution.active_bot.status == Status.inactive
    execution.futures_api.place_futures_limit_order.assert_not_called()

    slots(10)
    result = execution.open_deal()
    execution.futures_api.place_futures_limit_order.assert_called_once()
    assert result.deal.entry_client_oid is not None


def test_closed_candidate_cannot_be_reactivated(conditional_deal):
    execution, balance = conditional_deal
    execution.active_bot.status = Status.closed
    result = execution.open_deal()
    assert result.status == Status.closed
    execution.controller.save.assert_not_called()
    execution.futures_api.place_futures_limit_order.assert_not_called()
    balance.assert_not_called()


def test_closed_candidate_is_not_processed_by_streaming(conditional_deal):
    execution, balance = conditional_deal
    execution.active_bot.status = Status.closed
    lifecycle = Lifecycle.__new__(Lifecycle)
    lifecycle.execution = execution
    assert lifecycle.process_tick() is execution.active_bot
    execution.controller.save.assert_not_called()
    balance.assert_not_called()


def test_insufficient_funds_archives_unsubmitted_candidate(conditional_deal):
    execution, balance = conditional_deal
    balance.return_value = FuturesBalance(currency="USDT", available=0, equity=0)
    with pytest.raises(ConditionalEntryClosed):
        execution.open_deal()
    execution.controller.delete.assert_not_called()
    execution.controller.save.assert_called_once_with(execution.active_bot)
    assert execution.active_bot.status == Status.closed
    assert execution.active_bot.deal.entry_client_oid is None
    execution.futures_api.place_futures_limit_order.assert_not_called()


@pytest.mark.parametrize("initial_status", [Status.inactive, Status.pending])
def test_expired_candidate_becomes_inactive_without_submission(
    conditional_deal, initial_status
):
    execution, balance = conditional_deal
    execution.active_bot.status = initial_status
    execution.active_bot.entry_expires_at = 2000
    with pytest.raises(ConditionalEntryExpired, match="expired before"):
        execution.open_deal()
    execution.controller.delete.assert_not_called()
    execution.controller.save.assert_called_once_with(execution.active_bot)
    assert execution.active_bot.status == Status.inactive
    balance.assert_not_called()
    execution.futures_api.place_futures_limit_order.assert_not_called()


def test_candidate_expiring_during_sizing_becomes_inactive(
    conditional_deal, monkeypatch
):
    execution, balance = conditional_deal
    times = iter([2000, 2000, 100_000])
    monkeypatch.setattr("api.deals.conditional_entry.timestamp", lambda: next(times))
    with pytest.raises(ConditionalEntryExpired, match="expired before submission"):
        execution.open_deal()
    balance.assert_called_once()
    execution.controller.delete.assert_not_called()
    execution.controller.save.assert_called_once_with(execution.active_bot)
    assert execution.active_bot.status == Status.inactive
    execution.futures_api.place_futures_limit_order.assert_not_called()


def test_lifecycle_returns_persisted_inactive_candidate_after_expiry(conditional_deal):
    execution, _ = conditional_deal
    execution.active_bot.entry_expires_at = 2000
    lifecycle = Lifecycle.__new__(Lifecycle)
    lifecycle.execution = execution
    result = lifecycle.process_tick()
    assert result.status == Status.inactive
    execution.controller.delete.assert_not_called()
    execution.controller.save.assert_called_once_with(result)


@pytest.mark.parametrize(
    "original_mode, persisted_mode",
    [
        (EntryMode.immediate, EntryMode.conditional_limit),
        (EntryMode.conditional_limit, EntryMode.immediate),
    ],
)
def test_mode_changed_after_dispatch_never_submits_using_the_stale_workflow(
    conditional_deal, monkeypatch, original_mode, persisted_mode
):
    execution, balance = conditional_deal
    execution.active_bot.entry_mode = original_mode
    persisted = execution.active_bot.model_copy(deep=True)
    persisted.entry_mode = persisted_mode
    monkeypatch.setattr(
        "api.deals.futures.futures_deal.submission_guard",
        lambda *_: nullcontext((persisted, None)),
    )
    monkeypatch.setattr(
        ConditionalEntry,
        "entry_submission",
        lambda self: nullcontext((persisted, None)),
    )

    result = execution.base_order()

    assert result is persisted
    balance.assert_not_called()
    execution.body_capped_entry_limit_price.assert_not_called()
    execution.futures_api.place_futures_limit_order.assert_not_called()


def test_conditional_pending_never_uses_immediate_exit_activation(conditional_deal):
    execution, _ = conditional_deal
    execution.awaiting_close_confirmation = lambda: False
    execution.open_deal = Mock()
    lifecycle = Lifecycle.__new__(Lifecycle)
    lifecycle.execution = execution
    lifecycle.exit(10)
    execution.open_deal.assert_not_called()


def test_expiry_uses_absolute_deadline_after_submission(conditional_deal):
    execution, _ = conditional_deal
    execution.open_deal()
    position = FuturesPosition.__new__(FuturesPosition)
    position.execution = execution
    order = execution.active_bot.orders[0]
    assert not position.is_pending_base_entry_expired(order, 99_999)
    assert position.is_pending_base_entry_expired(order, 100_000)
    execution.active_bot.status = Status.active
    assert not position.is_pending_base_entry_expired(order, 100_000)


def test_expiry_retains_bot_when_cancellation_finds_exposure(
    conditional_deal, monkeypatch
):
    execution, _ = conditional_deal
    execution.open_deal()
    position = FuturesPosition.__new__(FuturesPosition)
    position.execution = execution
    monkeypatch.setattr(
        position, "_cancel_pending_entry_and_confirm_unfilled", Mock(return_value=False)
    )
    position._expire_unfilled_base_order(
        execution.active_bot.orders[0], execution.exchange_symbol
    )
    assert execution.active_bot.status == Status.pending
    execution.controller.delete.assert_not_called()


@pytest.mark.parametrize(
    "exchange_status, filled_size, fill_price, position_qty, actual_fill, inactive",
    [
        (OrderStatus.CANCELED, 0, 0, 0, (0, 0), True),
        (OrderStatus.CANCELED, 2, 10, 2, (2, 10), False),
        (OrderStatus.CANCELED, 2, 0, 0, (0, 0), False),
        (OrderStatus.CANCELED, 0, 0, 0, (2, 0), False),
        (OrderStatus.CANCELED, 0, 0, 2, (0, 0), False),
        (OrderStatus.NEW, 0, 0, 0, (0, 0), False),
        (None, 0, 0, 0, (0, 0), False),
    ],
)
def test_submitted_expiry_inactivates_only_after_confirming_no_fills_or_position(
    conditional_deal,
    monkeypatch,
    exchange_status,
    filled_size,
    fill_price,
    position_qty,
    actual_fill,
    inactive,
):
    execution, _ = conditional_deal
    execution.open_deal()
    execution.controller.save.reset_mock()
    execution.controller.update_order = Mock()
    execution._actual_fill = Mock(return_value=actual_fill)
    position = FuturesPosition.__new__(FuturesPosition)
    position.execution = execution
    position.price_precision = 2
    position.qty_precision = 0
    api = Mock()
    monkeypatch.setattr(
        position,
        "base_streaming",
        SimpleNamespace(futures_api=api),
        raising=False,
    )
    order = execution.active_bot.orders[0]
    # get_order returns None when KuCoin does not know the order.
    api.get_order.return_value = (
        exchange_order(
            str(order.order_id),
            size=9,
            filled_size=filled_size,
            avg_price=fill_price,
            done=exchange_status == OrderStatus.CANCELED,
            side=OrderSide.sell,
        ).model_copy(update={"price": 10, "created_at": 2000})
        if exchange_status
        else None
    )
    # get_position returns None for a confirmed flat position.
    api.get_position.return_value = (
        live_position(-position_qty) if position_qty else None
    )
    activate = Mock()
    monkeypatch.setattr(position, "_activate_filled_base_order", activate)

    position._expire_unfilled_base_order(order, execution.exchange_symbol)

    api.cancel_order.assert_called_once_with(
        execution.exchange_symbol, str(order.order_id)
    )
    if inactive:
        execution.controller.delete.assert_not_called()
        execution.controller.save.assert_called_once_with(execution.active_bot)
        assert execution.active_bot.status == Status.inactive
        assert order.status == OrderStatus.EXPIRED
        assert order.qty == 0
        assert any("bot set to inactive" in log for log in execution.active_bot.logs)
    else:
        execution.controller.delete.assert_not_called()
    if (filled_size > 0 and fill_price <= 0) or (
        actual_fill[0] > 0 and actual_fill[1] <= 0
    ):
        assert any(
            "unresolved price; retaining bot" in log
            for log in execution.active_bot.logs
        )
        execution.controller.save.assert_called_once_with(execution.active_bot)
    if filled_size > 0 and fill_price > 0:
        activate.assert_called_once()
    else:
        activate.assert_not_called()


def test_inactive_expired_order_cannot_be_reactivated(conditional_deal):
    execution, _ = conditional_deal
    execution.open_deal()
    bot = execution.active_bot
    bot.status = Status.inactive
    bot.orders[0].status = OrderStatus.EXPIRED
    execution.controller.save.reset_mock()
    execution.futures_api.place_futures_limit_order.reset_mock()

    with pytest.raises(BinbotErrors, match="conditional entry has expired"):
        execution.open_deal()

    assert bot.status == Status.inactive
    execution.controller.save.assert_not_called()
    execution.futures_api.place_futures_limit_order.assert_not_called()


def test_unresolved_entry_fill_is_saved_in_bot_logs(
    conditional_deal, monkeypatch, caplog
):
    execution, _ = conditional_deal
    execution.open_deal()
    execution.controller.save.reset_mock()
    execution._actual_fill = Mock(return_value=(2, 0))
    position = FuturesPosition.__new__(FuturesPosition)
    position.execution = execution
    api = Mock()
    api.get_order.return_value = exchange_order(
        "entry", size=9, done=True, side=OrderSide.sell
    )
    monkeypatch.setattr(
        position,
        "base_streaming",
        SimpleNamespace(
            exchange=ExchangeId.KUCOIN,
            interval=SimpleNamespace(get_ms=lambda: 900_000),
            futures_api=api,
        ),
        raising=False,
    )

    position.order_updates()

    assert any(
        "Entry order entry has fills with an unresolved price" in log
        for log in execution.active_bot.logs
    )
    execution.controller.save.assert_called_once_with(execution.active_bot)
    execution.controller.delete.assert_not_called()
    assert not any("unresolved price" in record.message for record in caplog.records)


@pytest.mark.parametrize("concurrent", [False, True])
def test_waiting_candidates_do_not_take_slots_but_submitted_entries_do(
    monkeypatch, tmp_path, concurrent
):
    engine = create_engine(f"sqlite:///{tmp_path / 'entries.db'}")
    SQLModel.metadata.create_all(engine)
    candidates = [
        BotTable(
            pair=f"COIN{i}USDTM",
            entry_mode="conditional_limit",
            entry_price=10,
            market_type=MarketType.FUTURES,
            status=Status.pending,
            deal=DealTable(),
        )
        for i in range(3)
    ]
    with Session(engine) as session:
        session.add_all(candidates)
        session.commit()
        ids = [bot.id for bot in candidates]

    @contextmanager
    def database_session():
        with Session(engine) as session:
            yield session

    monkeypatch.setattr("api.tools.utils.get_db_session", database_session)

    def two_slots(session):
        return SimpleNamespace(
            get_settings=lambda: SimpleNamespace(max_active_autotrade_bots=2)
        )

    barrier = Barrier(3) if concurrent else None

    def submit(bot_id):
        assert bot_id is not None
        if barrier is not None:
            barrier.wait(timeout=5)
        try:
            conditional_entry = ConditionalEntry(
                Mock(
                    active_bot=SimpleNamespace(id=bot_id),
                    crud_class=BotTableCrud,
                    settings_crud=two_slots,
                )
            )
            with conditional_entry.entry_submission() as (bot, _):
                with Session(engine) as session:
                    row = session.get(DealTable, candidates[ids.index(bot_id)].deal_id)
                    assert row is not None
                    row.entry_client_oid = str(bot.id)
                    session.add(row)
                    session.commit()
            return True
        except EntryCapacityError:
            return False

    if concurrent:
        with ThreadPoolExecutor(max_workers=3) as executor:
            results = list(executor.map(submit, ids))
    else:
        results = [submit(bot_id) for bot_id in ids]
    assert results.count(True) == 2
    assert results.count(False) == 1


def test_repeated_trigger_adopts_submitted_order_without_spending_twice(
    conditional_deal,
):
    execution, balance = conditional_deal
    execution.open_deal()
    execution.base_order()
    execution.futures_api.place_futures_limit_order.assert_called_once()
    balance.assert_called_once()


def test_stale_worker_does_not_revive_a_candidate_deactivated_meanwhile(
    conditional_deal, monkeypatch
):
    execution, balance = conditional_deal
    # Streaming still holds the bot as pending, but the database says inactive.
    deactivated = execution.active_bot.model_copy(deep=True)
    deactivated.status = Status.inactive
    monkeypatch.setattr(
        "api.deals.conditional_entry.submission_guard",
        lambda *_: nullcontext((deactivated, Mock())),
    )
    result = execution.open_deal()
    assert result.status == Status.inactive
    balance.assert_not_called()
    execution.futures_api.place_futures_limit_order.assert_not_called()


@pytest.mark.parametrize("entry_started", [False, True])
def test_deactivation_uses_fresh_entry_state_before_reporting_success(
    conditional_deal, monkeypatch, entry_started
):
    execution, balance = conditional_deal
    fresh = execution.active_bot.model_copy(deep=True)
    if entry_started:
        fresh.deal.entry_client_oid = "submission-in-progress"
    monkeypatch.setattr(
        "api.deals.futures.order_execution.submission_guard",
        lambda *_: nullcontext((fresh, None)),
    )
    if entry_started:
        with pytest.raises(BinbotErrors, match="deactivation is not confirmed"):
            execution.close_all()
        assert fresh.status == Status.pending
        execution.controller.save.assert_not_called()
    else:
        result = execution.close_all()
        assert result is fresh
        assert result.status == Status.closed
        assert "deactivated before submission" in result.logs[-1]
        execution.controller.save.assert_called_once_with(fresh)
    balance.assert_not_called()
    execution.futures_api.place_futures_limit_order.assert_not_called()


def test_expired_bot_deactivation_leaves_replacement_position_open(
    conditional_deal, monkeypatch
):
    execution, _ = conditional_deal
    execution.open_deal()
    expired = execution.active_bot.model_copy(deep=True)
    expired.status = Status.inactive
    expired.orders[0].status = OrderStatus.CANCELED
    monkeypatch.setattr(
        "api.deals.futures.order_execution.submission_guard",
        lambda *_: nullcontext((expired, None)),
    )
    api = execution.futures_api
    api.get_position = Mock(return_value=live_position(-5))
    api.place_futures_market_order = Mock()
    api.place_futures_limit_order.reset_mock()

    assert execution.close_all() is expired

    api.get_position.assert_not_called()
    api.place_futures_limit_order.assert_not_called()
    api.place_futures_market_order.assert_not_called()


@pytest.mark.parametrize("stop_first", [False, True])
def test_deactivation_and_submission_serialize_before_claiming_a_candidate_stopped(
    conditional_deal, monkeypatch, tmp_path, stop_first
):
    execution, _ = conditional_deal
    engine = create_engine(f"sqlite:///{tmp_path / 'stop-race.db'}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        row = BotTable(
            id=execution.active_bot.id,
            pair=execution.active_bot.pair,
            entry_mode=EntryMode.conditional_limit,
            entry_price=10,
            status=Status.pending,
            market_type=MarketType.FUTURES,
            deal=DealTable(),
        )
        session.add(row)
        session.commit()
    monkeypatch.setattr(
        "api.databases.utils.independent_session", lambda: Session(engine)
    )
    execution.controller = BotTableCrud()
    first_locked = Event()
    second_attempting = Event()
    release_first = Event()

    @contextmanager
    def stop_guard(bot_id, crud_class):
        if not stop_first:
            second_attempting.set()
        with submission_guard(bot_id, crud_class) as guarded:
            if stop_first:
                first_locked.set()
                assert release_first.wait(5)
            yield guarded

    monkeypatch.setattr(
        "api.deals.futures.order_execution.submission_guard", stop_guard
    )

    def submit():
        if stop_first:
            second_attempting.set()
        try:
            with submission_guard(execution.active_bot.id, BotTableCrud) as (
                bot,
                _session,
            ):
                if not stop_first:
                    first_locked.set()
                    assert release_first.wait(5)
                # Submission writes its identity while holding this same guard.
                bot.deal.entry_client_oid = "submitted-before-stop"
                BotTableCrud().save(bot)
            return True
        except BinbotErrors:
            return False

    def stop():
        try:
            return execution.close_all().status == Status.closed
        except BinbotErrors:
            return False

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(stop if stop_first else submit)
        try:
            assert first_locked.wait(5)
            second = executor.submit(submit if stop_first else stop)
            assert second_attempting.wait(5)
        finally:
            release_first.set()
        assert first.result(timeout=5)
        assert not second.result(timeout=5)

    saved = BotTableCrud().get_one(
        bot_id=str(execution.active_bot.id), include_closed=True
    )
    assert saved.status == (Status.closed if stop_first else Status.pending)
    assert saved.deal.entry_client_oid == (
        None if stop_first else "submitted-before-stop"
    )
    engine.dispose()


@pytest.mark.parametrize(
    "failure, expected",
    [
        ("price", "Conditional entry requires an entry price"),
        ("size", "Fiat order size must be set."),
        ("capacity", "Waiting for an available bot slot"),
        ("margin", "Insufficient margin including fees"),
    ],
)
def test_submission_failures_are_timestamped_persisted_and_still_abort(
    conditional_deal, monkeypatch, failure, expected
):
    execution, _ = conditional_deal
    if failure == "price":
        execution.active_bot.entry_price = None
    elif failure == "size":
        execution.active_bot.fiat_order_size = 0
    elif failure == "capacity":
        monkeypatch.setattr(
            "api.deals.futures.futures_deal.FuturesPositionDeal.settings_crud",
            staticmethod(
                lambda _session: SimpleNamespace(
                    get_settings=lambda: SimpleNamespace(max_active_autotrade_bots=0)
                )
            ),
        )
    else:
        execution.validate_entry_margin = Mock(side_effect=BinbotErrors(expected))

    with pytest.raises(BinbotErrors, match=expected):
        execution.open_deal()

    bot = execution.active_bot
    message = f"Conditional entry deferred: {expected}"
    assert bot.logs[-1].startswith("[")
    assert bot.logs[-1].partition("] ")[2] == message
    execution.controller.update_logs.assert_called_once_with(
        log_message=message, bot=bot
    )
    execution.controller.save.assert_not_called()
    execution.futures_api.place_futures_limit_order.assert_not_called()


def test_repeated_streaming_failure_returns_refreshed_bot_without_repeating_log(
    conditional_deal,
):
    execution, _ = conditional_deal
    persisted_bot = execution.active_bot
    execution.active_bot = persisted_bot.model_copy(deep=True)
    persisted_bot.fiat_order_size = 0
    lifecycle = Lifecycle.__new__(Lifecycle)
    lifecycle.execution = execution

    first = lifecycle.process_tick()
    second = lifecycle.process_tick()

    assert first is persisted_bot
    assert second is persisted_bot
    assert first.status == Status.pending
    assert sum("Conditional entry deferred:" in log for log in second.logs) == 1
    execution.controller.update_logs.assert_called_once()
    execution.futures_api.place_futures_limit_order.assert_not_called()


@pytest.mark.parametrize("initial_status", [Status.inactive, Status.pending])
def test_expired_candidate_persists_timestamped_reason_once(
    conditional_deal, initial_status
):
    execution, _ = conditional_deal
    execution.active_bot.status = initial_status
    execution.active_bot.entry_expires_at = 2000
    with pytest.raises(ConditionalEntryExpired):
        execution.open_deal()
    assert execution.active_bot.logs[-1].startswith("[")
    assert "Conditional entry expired before" in execution.active_bot.logs[-1]
    assert "bot set to inactive" in execution.active_bot.logs[-1]
    execution.controller.update_logs.assert_not_called()
    execution.controller.save.assert_called_once_with(execution.active_bot)


def test_log_persistence_failure_does_not_hide_submission_failure(conditional_deal):
    execution, _ = conditional_deal
    execution.active_bot.fiat_order_size = 0
    execution.controller.update_logs.side_effect = RuntimeError("Database unavailable")
    with pytest.raises(BinbotErrors, match="Fiat order size"):
        execution.open_deal()
    assert "Fiat order size" in execution.active_bot.logs[-1]


def test_failure_log_survives_exception_without_overwriting_bot_state(
    conditional_deal, monkeypatch
):
    execution, _ = conditional_deal
    bot = execution.active_bot
    bot.fiat_order_size = 0
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            BotTable(
                id=bot.id,
                pair=bot.pair,
                market_type=MarketType.FUTURES,
                status=Status.inactive,
                entry_price=99,
                deal=DealTable(),
                logs=["Existing message"],
            )
        )
        session.commit()
    monkeypatch.setattr(
        "api.databases.crud.bot_crud.get_db_session",
        lambda _session=None: Session(engine),
    )
    execution.controller = BotTableCrud()

    with pytest.raises(BinbotErrors, match="Fiat order size"):
        execution.open_deal()

    with Session(engine) as session:
        row = session.get(BotTable, bot.id)
        assert row is not None
        assert row.status == Status.inactive
        assert row.entry_price == 99
        assert len(row.logs) == 2
        assert row.logs[0] == "Existing message"
        assert row.logs[1].partition("] ")[2] == (
            "Conditional entry deferred: Fiat order size must be set."
        )
    engine.dispose()


def test_activation_returns_current_conditional_failure_logs_without_double_logging(
    conditional_deal, monkeypatch
):
    execution, _ = conditional_deal
    execution.active_bot.fiat_order_size = 0
    loaded_bot = execution.active_bot.model_copy(deep=True)
    monkeypatch.setattr(
        "api.bots.routes.BotTableCrud",
        lambda _session: SimpleNamespace(
            get_one=lambda **kwargs: loaded_bot,
            settings_crud=lambda _session: SimpleNamespace(
                venue_mismatch=lambda _exchange: None
            ),
        ),
    )
    monkeypatch.setattr(BotModel, "dump_from_table", staticmethod(lambda row: row))
    gateway = SimpleNamespace(
        deal=execution,
        open_deal=execution.open_deal,
        update_logs=Mock(),
    )
    monkeypatch.setattr("api.bots.routes.DealGateway", lambda *args, **kwargs: gateway)

    with Session() as session:
        response = activate_bot(str(loaded_bot.id), session=session)

    assert response.error == 1
    assert response.data is execution.active_bot
    assert "Fiat order size" in response.data.logs[-1]
    execution.controller.update_logs.assert_called_once()
    gateway.update_logs.assert_not_called()


@pytest.mark.parametrize(
    "position, expected",
    [(Position.short, 10.013), (Position.long, 10.012)],
)
def test_limit_is_rounded_on_the_hyperliquid_price_grid(
    conditional_deal, position, expected
):
    execution, _ = conditional_deal
    execution.contract_spec.tick_size = 0.00001
    execution.tick_size = 0.00001
    execution.contract_spec.price_significant_figures = 5
    execution.active_bot.position = position
    execution.active_bot.entry_price = 10.01234

    execution.open_deal()

    args = execution.futures_api.place_futures_limit_order.call_args.kwargs
    assert args["price"] == pytest.approx(expected)


def test_a_hyperliquid_refusal_defers_the_entry_for_a_retry(conditional_deal):
    execution, _ = conditional_deal
    execution.active_bot.position = Position.short
    execution.futures_api.place_futures_limit_order.side_effect = (
        HyperliquidOrderRejected("Insufficient margin", "order", refused=True)
    )
    lifecycle = Lifecycle.__new__(Lifecycle)
    lifecycle.execution = execution

    result = lifecycle.process_tick()

    assert result.status == Status.pending
    assert (
        "Insufficient margin"
        in execution.controller.update_logs.call_args.kwargs["log_message"]
    )


@pytest.mark.parametrize(
    "refused, kept", [(True, False), (False, True)], ids=["refused", "unknown"]
)
def test_only_an_unknown_outcome_keeps_the_order_identity(
    conditional_deal, refused, kept
):
    """A refusal placed nothing, so the next sweep must send a new order."""
    execution, _ = conditional_deal
    error = (
        HyperliquidOrderRejected("Insufficient margin", "order", refused=True)
        if refused
        else HyperliquidErrors("timed out", "order")
    )
    execution.futures_api.place_futures_limit_order.side_effect = error

    with pytest.raises(HyperliquidErrors):
        execution.open_deal()

    bot = execution.active_bot
    assert (bot.deal.entry_client_oid is not None) is kept
    assert bot.status == Status.pending

    execution.futures_api.place_futures_limit_order.side_effect = None
    execution.futures_api.get_order = Mock(return_value=None)
    execution.open_deal()

    sent = execution.futures_api.place_futures_limit_order.call_count
    assert sent == (1 if kept else 2)


def test_a_bot_of_another_exchange_is_never_submitted(conditional_deal, monkeypatch):
    execution, _ = conditional_deal
    monkeypatch.setattr(
        "api.deals.futures.futures_deal.FuturesPositionDeal.settings_crud",
        staticmethod(
            lambda _session: SimpleNamespace(
                get_settings=lambda: SimpleNamespace(max_active_autotrade_bots=10),
                venue_mismatch=lambda _exchange: "created for KuCoin",
            )
        ),
    )

    with pytest.raises(BinbotErrors, match="created for KuCoin"):
        execution.open_deal()

    execution.futures_api.place_futures_limit_order.assert_not_called()
    assert execution.active_bot.deal.entry_client_oid is None


@pytest.mark.parametrize("runtime_only", [True, False])
def test_a_refused_saved_entry_is_sent_again_on_the_next_sweep(
    conditional_deal, monkeypatch, tmp_path, runtime_only
):
    """Streaming (runtime) and API saves must both clear the refused identity."""
    execution, _ = conditional_deal
    engine = create_engine(f"sqlite:///{tmp_path / 'refused.db'}")
    SQLModel.metadata.create_all(engine)
    row = BotTable(
        pair="SIRENUSDTM",
        position=Position.short,
        entry_mode="conditional_limit",
        entry_price=10,
        entry_expires_at=100_000,
        fiat_order_size=100,
        market_type=MarketType.FUTURES,
        status=Status.pending,
        deal=DealTable(),
    )
    with Session(engine) as session:
        session.add(row)
        session.commit()
        bot_id = row.id

    @contextmanager
    def database_session(session=None):
        with session or Session(engine) as opened:
            yield opened

    monkeypatch.setattr("api.tools.utils.get_db_session", database_session)
    monkeypatch.setattr("api.databases.crud.bot_crud.get_db_session", database_session)
    monkeypatch.setattr(
        "api.deals.conditional_entry.submission_guard", submission_guard
    )
    with Session(engine) as session:
        execution.active_bot = BotModel.dump_from_table(session.get(BotTable, bot_id))
    execution.controller = BotTableCrud(runtime_only=runtime_only)
    place = execution.futures_api.place_futures_limit_order
    acknowledged = place.return_value
    place.side_effect = [
        HyperliquidOrderRejected("Insufficient margin", "order", refused=True),
        acknowledged,
    ]

    with pytest.raises(HyperliquidOrderRejected):
        execution.open_deal()

    with Session(engine) as session:
        saved = session.get(BotTable, bot_id)
        assert saved is not None
        assert saved.status == Status.pending
        assert saved.deal.entry_client_oid is None

    execution.open_deal()

    assert place.call_count == 2
    first, second = (call.kwargs["client_oid"] for call in place.call_args_list)
    assert first != second


def test_a_refused_immediate_entry_returns_to_its_earlier_status(conditional_deal):
    execution, _ = conditional_deal
    execution.active_bot.entry_mode = EntryMode.immediate
    execution.active_bot.status = Status.inactive
    execution.futures_api.place_futures_limit_order.side_effect = (
        HyperliquidOrderRejected("Insufficient margin", "order", refused=True)
    )

    with pytest.raises(HyperliquidOrderRejected):
        execution.submit_entry_order(9, 10, post_only=False)

    assert execution.active_bot.status == Status.inactive
    assert execution.active_bot.deal.entry_client_oid is None


def test_an_exchange_switch_before_arming_leaves_the_bot_inactive(
    conditional_deal, monkeypatch, tmp_path
):
    """The route checked the exchange, then a switch committed before arm()."""
    execution, _ = conditional_deal
    engine = create_engine(f"sqlite:///{tmp_path / 'switched.db'}")
    SQLModel.metadata.create_all(engine)
    row = BotTable(
        pair="SIRENUSDTM",
        entry_mode="conditional_limit",
        entry_price=10,
        entry_expires_at=100_000,
        market_type=MarketType.FUTURES,
        status=Status.inactive,
        exchange_id=ExchangeId.KUCOIN,
        deal=DealTable(),
    )
    with Session(engine) as session:
        session.add(row)
        session.add(
            AutotradeTable(id="autotrade_settings", exchange_id=ExchangeId.HYPERLIQUID)
        )
        session.commit()
        bot_id = row.id

    @contextmanager
    def database_session():
        with Session(engine) as opened:
            yield opened

    monkeypatch.setattr("api.tools.utils.get_db_session", database_session)
    monkeypatch.setattr(
        "api.deals.conditional_entry.submission_guard", submission_guard
    )
    monkeypatch.setattr(
        "api.deals.futures.futures_deal.FuturesPositionDeal.settings_crud",
        AutotradeCrud,
    )
    with Session(engine) as session:
        execution.active_bot = BotModel.dump_from_table(session.get(BotTable, bot_id))

    with pytest.raises(BinbotErrors, match="created for KuCoin"):
        ConditionalEntry(execution).arm()

    execution.controller.save.assert_not_called()
    execution.futures_api.place_futures_limit_order.assert_not_called()
    with Session(engine) as session:
        saved = session.get(BotTable, bot_id)
        assert saved is not None
        assert saved.status == Status.inactive


def test_cancelled_entry_saves_its_final_order_status(conditional_deal, monkeypatch):
    execution, _ = conditional_deal
    execution.open_deal()
    execution.active_bot.entry_mode = EntryMode.immediate
    execution.controller.update_order = Mock()
    execution._actual_fill = Mock(return_value=(0, 0))
    order = execution.active_bot.orders[0]
    api = Mock()
    api.get_order.return_value = exchange_order(
        str(order.order_id), size=9, done=True, side=OrderSide.sell
    )
    api.get_position.return_value = None
    position = FuturesPosition.__new__(FuturesPosition)
    position.execution = execution
    position.price_precision = 2
    position.qty_precision = 0
    monkeypatch.setattr(
        position,
        "base_streaming",
        SimpleNamespace(
            futures_api=api,
            exchange=ExchangeId.KUCOIN,
            interval=SimpleNamespace(get_ms=lambda: 900_000),
        ),
        raising=False,
    )

    position.order_updates()

    assert execution.active_bot.status == Status.error
    assert order.status == OrderStatus.CANCELED
    execution.controller.update_order.assert_called_once_with(order)
