"""Sequential assessments alongside a continuously responsive approval listener."""

import asyncio
import logging
from time import time

from pybinbot import BotModel
from telegram import Bot

from ai_workflow.advisor import AdvisorDecision, assess
from ai_workflow.config import WorkflowConfig
from ai_workflow.market_context import build_market_context, finite_number
from ai_workflow.production import ProductionApi, validate_manual_bot
from ai_workflow.proposals import (
    APPROVAL_TIMEOUT_SECONDS,
    ExitProposal,
    ProposalStore,
    exit_parameters,
)
from ai_workflow.telegram import expire_due_proposals, send_proposal
from api.charts.models import FuturesMarketSnapshot


logger = logging.getLogger(__name__)


def decision_proposal(
    bot: BotModel,
    decision: AdvisorDecision,
    captured_at: float,
    now: float,
    *,
    current_price: float | None = None,
) -> ExitProposal | None:
    validate_manual_bot(bot)
    before = exit_parameters(bot)
    if decision.action == "HOLD":
        return None
    if now - captured_at > 180 or captured_at > now + 10:
        raise ValueError("The market snapshot is too old for a new proposal")
    after = decision.parameters
    if all(
        abs(getattr(after, key) - getattr(before, key)) < 0.25
        for key in type(before).model_fields
    ):
        return None
    if any(round(value, 2) != value for value in after.model_dump().values()):
        raise ValueError("AI parameters must have at most two decimal places")
    armed = bot.deal.trailing_stop_loss_price != 0
    price = bot.deal.current_price if current_price is None else current_price
    losing = (
        price > bot.deal.opening_price
        if bot.position == "short"
        else price < bot.deal.opening_price
    )
    if (armed or losing) and after.stop_loss > before.stop_loss:
        raise ValueError("The proposal widens protection on an armed or losing bot")
    if armed and after.trailing_deviation > before.trailing_deviation:
        raise ValueError("The proposal loosens an armed trail")
    return ExitProposal(
        bot_id=bot.id,
        symbol=bot.pair,
        before=before,
        after=after,
        created_at=now,
        expires_at=now + APPROVAL_TIMEOUT_SECONDS,
    )


async def assessment_cycle(
    config: WorkflowConfig,
    api: ProductionApi,
    store: ProposalStore,
    telegram_bot: Bot | None,
    *,
    notify: bool,
    symbol: str | None = None,
) -> dict:
    if notify and telegram_bot is not None:
        await expire_due_proposals(telegram_bot, store, time())
    bots = await asyncio.to_thread(api.active_futures_bots)
    if symbol:
        bots = [bot for bot in bots if bot.pair == symbol.upper()]
    summary = {
        "bots": len(bots),
        "assessed": 0,
        "proposals": 0,
        "skipped": 0,
        "errors": 0,
    }
    markets: dict[str, FuturesMarketSnapshot] = {}
    for bot in bots:
        evidence: dict = {"symbol": bot.pair}
        if store.awaiting_response(bot.id, time()):
            summary["skipped"] += 1
            continue
        try:
            # Refresh each symbol close to its assessment; a long cycle never reuses stale data.
            market = await asyncio.to_thread(api.market_snapshot, bot.pair)
            markets[bot.pair] = market
            benchmark = markets.get("XBTUSDTM")
            if benchmark is None or time() - benchmark.captured_at > 180:
                try:
                    benchmark = await asyncio.to_thread(api.market_snapshot, "XBTUSDTM")
                    markets["XBTUSDTM"] = benchmark
                except Exception:
                    benchmark = None
            evidence = await asyncio.to_thread(
                build_market_context, api, bot, market, benchmark
            )
            if evidence["blockers"] or bot.deal.position_size_order is not None:
                store.supersede_pending(bot.id)
                store.record_assessment(
                    bot.id,
                    evidence,
                    {
                        "action": "HOLD",
                        "reason": evidence["blockers"] or ["Sizing order pending"],
                    },
                )
                summary["skipped"] += 1
                continue
            decision = await assess(config, evidence, store.previous_decision(bot.id))
            if decision.action == "HOLD" and decision.parameters != exit_parameters(
                bot
            ):
                raise ValueError("A HOLD decision must preserve the current parameters")
            summary["assessed"] += 1
            store.record_assessment(bot.id, evidence, decision.model_dump(mode="json"))
            if decision.action == "HOLD":
                store.supersede_pending(bot.id)
                continue
            # Other strategies are assessed and recorded but never silently taken over.
            if bot.name != "terminal" or bot.dynamic_trailing:
                continue
            current = await asyncio.to_thread(api.get_bot, bot.id)
            if exit_parameters(current) != exit_parameters(bot):
                store.supersede_pending(bot.id)
                continue
            proposal = decision_proposal(
                current,
                decision,
                market.captured_at,
                time(),
                current_price=finite_number(evidence["contract"]["lastTradePrice"]),
            )
            if proposal is not None and store.should_notify(proposal, time()):
                summary["proposals"] += 1
                if notify:
                    if telegram_bot is None:
                        raise RuntimeError(
                            "Telegram transport is required for notifications"
                        )
                    await send_proposal(telegram_bot, config, store, proposal)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            summary["errors"] += 1
            store.supersede_pending(bot.id)
            store.record_assessment(
                bot.id, evidence, {"action": "HOLD", "reason": type(error).__name__}
            )
            logger.error(
                "Assessment failed for %s (%s)", bot.pair, type(error).__name__
            )
    logger.info("Assessment cycle: %s", summary)
    return summary


async def run_assessments(
    config: WorkflowConfig, api: ProductionApi, store: ProposalStore, bot: Bot
) -> None:
    while True:
        try:
            await assessment_cycle(config, api, store, bot, notify=True)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.error("Assessment cycle failed (%s)", type(error).__name__)
        # UTC quarter-hours; skip missed slots rather than overlap or replay cycles.
        delay = config.interval_seconds - time() % config.interval_seconds
        await asyncio.sleep(delay)
