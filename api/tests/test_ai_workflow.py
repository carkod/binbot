from copy import deepcopy
from pathlib import Path
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from pybinbot import BotModel, DealType, MarketType, OrderStatus
from telegram.error import TimedOut

from ai_workflow.config import WorkflowConfig, load_config
from ai_workflow.production import ProductionApi, validate_manual_bot
from ai_workflow.proposals import (
    ExitParameters,
    ExitProposal,
    ProposalStore,
    exit_parameters,
)
from ai_workflow.telegram import ApprovalHandler, send_proposal


@pytest.fixture
def config():
    return WorkflowConfig(
        api_base_url="https://production.example/api",
        api_token="private-api-token",
        terminal_url="https://production.example",
        telegram_token="private-telegram-token",
        chat_id=123,
        approver_id=123,
    )


@pytest.fixture
def bot():
    return BotModel(
        id=uuid4(),
        pair="XBTUSDTM",
        market_type=MarketType.FUTURES,
        name="terminal",
        status="active",
        dynamic_trailing=False,
        stop_loss=3,
        trailing_profit=4,
        trailing_deviation=2,
        fiat_order_size=20,
        futures_leverage=3,
        deal={"opening_price": 100, "trailing_stop_loss_price": 102},
        orders=[
            {
                "order_type": "market",
                "time_in_force": "GTC",
                "order_id": "entry-1",
                "order_side": "buy",
                "pair": "XBTUSDTM",
                "qty": 1,
                "price": 100,
                "deal_type": DealType.base_order,
                "status": OrderStatus.FILLED,
            }
        ],
    )


@pytest.fixture
def proposal(bot):
    return ExitProposal(
        bot_id=bot.id,
        symbol=bot.pair,
        before=exit_parameters(bot),
        after=ExitParameters(stop_loss=2.5, trailing_profit=4, trailing_deviation=1),
        expires_at=time() + 900,
    )


@pytest.fixture
def store(tmp_path):
    return ProposalStore(tmp_path / "state.sqlite3")


def callback(proposal, *, action="approve", user_id=123, chat_id=123, message_id=42):
    query = SimpleNamespace(
        data=f"exit:{proposal.id}:{action}",
        from_user=SimpleNamespace(id=user_id),
        message=SimpleNamespace(
            chat=SimpleNamespace(id=chat_id), message_id=message_id
        ),
        answer=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
    )
    return SimpleNamespace(callback_query=query)


def test_configuration_loads_production_credentials_with_shell_precedence(
    tmp_path, monkeypatch
):
    from ai_workflow import config as config_module

    workflow_dir = tmp_path / "binbot/ai_workflow"
    workflow_dir.mkdir(parents=True)
    binquant_dir = tmp_path / "binquant"
    binquant_dir.mkdir()
    (binquant_dir / ".env").write_text(
        "TELEGRAM_BOT_KEY=test-token\nTELEGRAM_USER_ID=123\n"
    )
    (binquant_dir / ".env.local").write_text(
        "BINBOT_TERMINAL_API_BASE_URL=https://production.example/api\n"
        "BINBOT_TERMINAL_API_TOKEN=from-file\n"
    )
    monkeypatch.setattr(config_module, "WORKFLOW_DIR", workflow_dir)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        config_module, "environ", {"BINBOT_TERMINAL_API_TOKEN": "shell-token"}
    )
    loaded = load_config()
    assert loaded.api_token == "shell-token"
    assert loaded.terminal_url == "https://production.example"
    assert loaded.approver_id == 123
    assert "shell-token" not in repr(loaded)
    assert "test-token" not in repr(loaded)


@pytest.mark.asyncio
async def test_telegram_proposal_contains_only_changes_link_and_approval_buttons(
    config, proposal, store
):
    telegram_bot = Mock(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=42))
    )
    await send_proposal(telegram_bot, config, store, proposal)
    kwargs = telegram_bot.send_message.await_args.kwargs
    assert kwargs["text"] == (
        "stop_loss: 3 → 2.5\ntrailing_deviation: 2 → 1\n\n"
        '<a href="https://production.example/bots/futures/new/XBTUSDTM">XBTUSDTM</a>'
    )
    buttons = kwargs["reply_markup"].inline_keyboard[0]
    assert [button.text for button in buttons] == ["Approve", "Deny"]
    assert buttons[0].callback_data == f"exit:{proposal.id}:approve"
    assert kwargs["link_preview_options"].is_disabled is True


@pytest.mark.asyncio
async def test_only_the_configured_user_can_approve(config, proposal, store):
    store.create(proposal, config.chat_id)
    store.attach_message(proposal, 42)
    api = Mock()
    handler = ApprovalHandler(config, store, api)
    update = callback(proposal, user_id=999)
    await handler.handle(update, Mock(bot=Mock()))
    api.apply.assert_not_called()
    update.callback_query.answer.assert_awaited_once_with(
        "Only the configured approver can decide.", show_alert=True
    )
    authorized_update = callback(proposal)
    await handler.handle(
        authorized_update,
        Mock(bot=Mock(send_message=AsyncMock())),
    )
    api.apply.assert_called_once_with(proposal)


@pytest.mark.parametrize("chat_id,message_id", [(999, 42), (123, 99)])
def test_approval_is_bound_to_its_original_telegram_message(
    config, proposal, store, chat_id, message_id
):
    store.create(proposal, config.chat_id)
    store.attach_message(proposal, 42)
    assert (
        store.decide(
            proposal.id,
            approve=True,
            chat_id=chat_id,
            message_id=message_id,
            user_id=123,
            now=time(),
        )
        is None
    )


@pytest.mark.asyncio
async def test_duplicate_approvals_apply_the_exact_proposal_once(
    config, proposal, store
):
    store.create(proposal, config.chat_id)
    store.attach_message(proposal, 42)
    # A listener restart reloads the original proposal from SQLite.
    reloaded_store = ProposalStore(store.path)
    api = Mock()
    handler = ApprovalHandler(config, reloaded_store, api)
    context = Mock(bot=Mock(send_message=AsyncMock()))
    await handler.handle(callback(proposal), context)
    await handler.handle(callback(proposal), context)
    api.apply.assert_called_once_with(proposal)
    context.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_denial_is_final_and_does_not_apply_an_update(config, proposal, store):
    store.create(proposal, config.chat_id)
    store.attach_message(proposal, 42)
    api = Mock()
    handler = ApprovalHandler(config, store, api)
    context = Mock(bot=Mock(send_message=AsyncMock()))
    await handler.handle(callback(proposal, action="deny"), context)
    await handler.handle(callback(proposal), context)
    api.apply.assert_not_called()


def test_new_proposal_supersedes_old_buttons_and_expired_proposals_cannot_apply(
    config, proposal, store
):
    store.create(proposal, config.chat_id)
    store.attach_message(proposal, 42)
    replacement = proposal.model_copy(update={"id": uuid4().hex})
    store.create(replacement, config.chat_id)
    store.attach_message(replacement, 43)
    for target, message_id, now in (
        (proposal, 42, time()),
        (replacement, 43, replacement.expires_at + 1),
    ):
        assert (
            store.decide(
                target.id,
                approve=True,
                chat_id=123,
                message_id=message_id,
                user_id=123,
                now=now,
            )
            is None
        )


@pytest.mark.asyncio
async def test_failed_production_write_is_not_retried_by_repeated_approval(
    config, proposal, store
):
    store.create(proposal, config.chat_id)
    store.attach_message(proposal, 42)
    api = Mock()
    api.apply.side_effect = TimeoutError("write outcome unknown")
    handler = ApprovalHandler(config, store, api)
    context = Mock(bot=Mock(send_message=AsyncMock()))
    await handler.handle(callback(proposal), context)
    await handler.handle(callback(proposal), context)
    api.apply.assert_called_once()
    assert (
        "could not be confirmed" in context.bot.send_message.await_args.kwargs["text"]
    )


@pytest.mark.asyncio
async def test_failed_telegram_delivery_cannot_be_approved(config, proposal, store):
    telegram_bot = Mock(send_message=AsyncMock(side_effect=TimedOut()))
    with pytest.raises(RuntimeError, match="Telegram delivery failed"):
        await send_proposal(telegram_bot, config, store, proposal)
    assert (
        store.decide(
            proposal.id,
            approve=True,
            chat_id=123,
            message_id=42,
            user_id=123,
            now=time(),
        )
        is None
    )


def test_approval_uses_terminal_save_then_update_deal_without_changing_sizing(
    config, bot, proposal, monkeypatch
):
    original = deepcopy(bot)
    saved = bot.model_copy(update=proposal.after.model_dump())
    api = ProductionApi(config)
    get_bot = Mock(side_effect=[bot, saved, saved])
    requests = Mock()
    monkeypatch.setattr(api, "get_bot", get_bot)
    monkeypatch.setattr(api, "request", requests)
    api.apply(proposal)
    assert [call.args for call in requests.call_args_list] == [
        ("PUT", f"/bot/{bot.id}"),
        ("POST", f"/bot/activate/{bot.id}"),
    ]
    body = requests.call_args_list[0].kwargs["json"]
    assert body["stop_loss"] == 2.5
    assert body["trailing_deviation"] == 1
    assert body["trailing_profit"] == 4
    assert body["fiat_order_size"] == original.fiat_order_size
    assert body["futures_leverage"] == original.futures_leverage
    assert bot == original


def test_changed_bot_parameters_require_a_new_proposal(
    config, bot, proposal, monkeypatch
):
    api = ProductionApi(config)
    monkeypatch.setattr(
        api, "get_bot", Mock(return_value=bot.model_copy(update={"stop_loss": 2}))
    )
    request = Mock()
    monkeypatch.setattr(api, "request", request)
    with pytest.raises(ValueError, match="parameters changed"):
        api.apply(proposal)
    request.assert_not_called()


def test_bot_that_closes_between_save_and_activation_is_not_reactivated(
    config, bot, proposal, monkeypatch
):
    api = ProductionApi(config)
    closed = bot.model_copy(update={"status": "completed"})
    monkeypatch.setattr(api, "get_bot", Mock(side_effect=[bot, closed]))
    request = Mock()
    monkeypatch.setattr(api, "request", request)
    with pytest.raises(ValueError, match="active futures"):
        api.apply(proposal)
    assert [call.args[0] for call in request.call_args_list] == ["PUT"]


@pytest.mark.parametrize(
    "changes",
    [{"name": "top_gainer_short"}, {"dynamic_trailing": True}, {"status": "completed"}],
)
def test_parameter_updates_require_an_active_manually_managed_bot(bot, changes):
    with pytest.raises(ValueError):
        validate_manual_bot(bot.model_copy(update=changes))


@pytest.mark.parametrize(
    "values",
    [
        {"stop_loss": float("nan"), "trailing_profit": 4, "trailing_deviation": 1},
        {"stop_loss": 2, "trailing_profit": 1, "trailing_deviation": 2},
        {"stop_loss": 0, "trailing_profit": 4, "trailing_deviation": 1},
    ],
)
def test_proposals_require_finite_parameters_and_a_valid_trailing_gap(proposal, values):
    payload = proposal.model_dump()
    payload["after"] = values
    with pytest.raises(ValueError):
        ExitProposal.model_validate(payload)
