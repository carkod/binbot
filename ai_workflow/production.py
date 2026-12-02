"""Use the production HTTP API, including the terminal's Update deal flow."""

from time import time
from typing import Any
from uuid import UUID

from pybinbot import BotBase, BotModel, MarketType, Status
from requests import RequestException, request

from ai_workflow.config import WorkflowConfig
from ai_workflow.proposals import ExitProposal, exit_parameters
from api.charts.models import FuturesMarketSnapshot


class ProductionApiError(RuntimeError):
    pass


def validate_manual_bot(bot: BotModel) -> None:
    if bot.status != Status.active or bot.market_type != MarketType.FUTURES:
        raise ValueError("Only active futures bots can be updated")
    if bot.name != "terminal" or bot.dynamic_trailing:
        raise ValueError("Updates require a terminal bot with dynamic_trailing=False")
    if bot.deal.position_size_order is not None:
        raise ValueError("Wait until the pending position sizing order settles")
    if bot.deal.opening_price <= 0 or not bot.orders:
        raise ValueError("The bot must have a filled position and existing orders")


class ProductionApi:
    def __init__(self, config: WorkflowConfig) -> None:
        self.config = config

    def request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = request(
                method,
                f"{self.config.api_base_url}{path}",
                headers={
                    "Authorization": f"Bearer {self.config.api_token}",
                    "Accept": "application/json",
                    "Origin": self.config.terminal_url,
                },
                timeout=kwargs.pop("timeout", (5, 30)),
                **kwargs,
            )
            response.raise_for_status()
            payload = response.json()
        except (RequestException, ValueError) as error:
            raise ProductionApiError(
                f"Production API request failed ({type(error).__name__})"
            ) from None
        if not isinstance(payload, dict) or payload.get("error"):
            raise ProductionApiError("Production API rejected the request")
        return payload

    def get_bot(self, bot_id: UUID) -> BotModel:
        payload = self.request("GET", f"/bot/{bot_id}")
        bot = BotModel.model_validate(payload["data"])
        if bot.id != bot_id:
            raise ProductionApiError("Production returned a different bot")
        return bot

    def active_futures_bots(self) -> list[BotModel]:
        bots: dict[UUID, BotModel] = {}
        offset = 0
        while True:
            payload = self.request(
                "GET",
                "/bot",
                params={"status": "active", "limit": 200, "offset": offset},
            )
            rows = payload["data"]
            for row in rows:
                bot = BotModel.model_validate(row)
                if (
                    bot.status == Status.active
                    and bot.market_type == MarketType.FUTURES
                    and bot.pair.endswith("USDTM")
                ):
                    bots[bot.id] = bot
            if len(rows) < 200:
                return list(bots.values())
            offset += len(rows)

    def market_snapshot(self, symbol: str) -> FuturesMarketSnapshot:
        snapshot = FuturesMarketSnapshot.model_validate(
            self.request(
                "GET",
                "/charts/futures-market",
                params={"symbol": symbol},
                timeout=(5, 90),
            )
        )
        if snapshot.symbol != symbol:
            raise ProductionApiError("Production returned a different market symbol")
        return snapshot

    def check_market_endpoint(self) -> None:
        schema = self.request("GET", "/openapi.json")
        if "/charts/futures-market" not in schema.get("paths", {}):
            raise ProductionApiError(
                "Deploy the /charts/futures-market API endpoint before starting this worker"
            )

    def apply(self, proposal: ExitProposal) -> None:
        bot = self.get_bot(proposal.bot_id)
        validate_manual_bot(bot)
        if proposal.expires_at <= time():
            raise ValueError("The proposal has expired")
        if bot.pair != proposal.symbol or exit_parameters(bot) != proposal.before:
            raise ValueError("Bot parameters changed after this proposal was created")
        payload = BotBase.model_validate(bot.model_dump()).model_dump(mode="json")
        payload.update(proposal.changes)
        self.request("PUT", f"/bot/{bot.id}", json=payload)

        # Match terminal's save-then-activate flow. Recheck between its two writes;
        # they are separate HTTP operations and are not an atomic transaction.
        saved_bot = self.get_bot(bot.id)
        validate_manual_bot(saved_bot)
        if exit_parameters(saved_bot) != proposal.after:
            raise ValueError("Bot parameters changed while saving this update")
        self.request("POST", f"/bot/activate/{bot.id}")
        updated_bot = self.get_bot(bot.id)
        validate_manual_bot(updated_bot)
        if exit_parameters(updated_bot) != proposal.after:
            raise ProductionApiError(
                "The updated bot parameters could not be confirmed"
            )
