"""Hyperliquid credentials: client setup, the account check and the API wallet
expiry alert.

Hyperliquid has no API key. Reads use the main account address; orders are
signed by an API (agent) wallet that the main wallet approved in the
Hyperliquid app. That approval expires (180 days at most) and only the owner
can renew it, with MetaMask, so binbot warns on Telegram before it expires.
"""

import logging
from time import time

from pybinbot import ExchangeId, HyperliquidFutures
from pybinbot.shared.telegram_delivery import TelegramDelivery

from api.tools.config import Config, ConfigurationError

DAY_MS = 24 * 60 * 60 * 1000
# Warn once two weeks ahead, then every day from three days ahead.
EARLY_WARNING_DAYS = 14
DAILY_WARNING_DAYS = 3
# Ledger records that move funds from one address to another.
TRANSFER_TYPES = frozenset(
    {"send", "spotTransfer", "internalTransfer", "subAccountTransfer"}
)


def hyperliquid_futures(config: Config) -> HyperliquidFutures:
    """The Hyperliquid client for binbot's account. Creating it sends no
    request; the SDK loads on first use."""
    return HyperliquidFutures(
        account_address=config.hyperliquid_account_address,
        api_private_key=config.hyperliquid_api_private_key,
    )


def usdc_ledger_flow(delta: dict, account: str) -> float:
    """The USDC that one ledger record adds to the account (positive) or
    takes from it (negative). Trading results and moves between the account's
    own balances give 0."""
    match delta["type"]:
        case "deposit" | "vaultDistribution":
            return float(delta["usdc"])
        case "withdraw" | "vaultDeposit" | "vaultCreate":
            return -float(delta["usdc"])
        case "vaultWithdraw":
            return float(delta["netWithdrawnUsd"])
        case kind if kind in TRANSFER_TYPES:
            # send and spotTransfer name the token; the others are USDC only.
            if delta.get("token", "USDC") != "USDC":
                return 0.0
            received = delta["destination"].lower() == account.lower()
            sent = delta["user"].lower() == account.lower()
            amount = float(delta["usdc"] if "usdc" in delta else delta["amount"])
            return amount * (received - sent)
        case _:
            return 0.0


def net_usdc_deposits(client: HyperliquidFutures) -> float:
    """All the USDC added to the account, less all the USDC taken out.

    The ledger answers in time order and limits the length of one response,
    so read from the last record's time until no new record comes back."""
    records: dict[tuple, dict] = {}
    start_time = 0
    while True:
        page = client.call(
            client.info.user_non_funding_ledger_updates, client.account, start_time
        )
        new_records = {
            (row["time"], row["hash"], str(row["delta"])): row for row in page
        }
        if new_records.keys() <= records.keys():
            break
        records.update(new_records)
        start_time = page[-1]["time"]

    return sum(
        usdc_ledger_flow(row["delta"], client.account) for row in records.values()
    )


def check_exchange_credentials(exchange_id: ExchangeId | str) -> None:
    """Fail when the exchange cannot trade with the configured credentials.

    Only Hyperliquid has an account check: the key must be an approved API
    wallet of the account (not the main wallet's own key), and the account
    must use unified mode. It raises HyperliquidAccountErrors, or
    ConfigurationError when a value is missing. KuCoin keys are checked by
    the startup environment list, so other exchanges pass here.
    """
    if ExchangeId(exchange_id) == ExchangeId.HYPERLIQUID:
        hyperliquid_futures(Config()).verify_account()


def api_wallet_expiry_message(valid_until: int | None, now_ms: int) -> str | None:
    """The Telegram warning for this day, or None when no warning is due.

    `valid_until` is the API wallet's expiry in milliseconds, or None when the
    account does not list the wallet (never approved, or removed).
    """
    renew = (
        "Renew it in the Hyperliquid app (More > API: Generate, then Authorize "
        "in MetaMask) and update HYPERLIQUID_API_PRIVATE_KEY."
    )
    if valid_until is None:
        return (
            "Hyperliquid API wallet is not approved for the account; binbot "
            f"cannot trade on Hyperliquid. {renew}"
        )
    days_left = (valid_until - now_ms) // DAY_MS
    if valid_until <= now_ms:
        return f"Hyperliquid API wallet has expired; binbot cannot trade. {renew}"
    if days_left == EARLY_WARNING_DAYS or days_left <= DAILY_WARNING_DAYS:
        return f"Hyperliquid API wallet expires in {days_left} days. {renew}"
    return None


def alert_api_wallet_expiry() -> None:
    """Daily cron job: warn on Telegram before the API wallet expires.

    Runs whatever the autotrade exchange is, so the key is renewed before
    Hyperliquid is switched on. Does nothing when the Hyperliquid credentials
    are not configured.
    """
    config = Config()
    try:
        configured = bool(
            config.hyperliquid_account_address and config.hyperliquid_api_private_key
        )
    except ConfigurationError:
        configured = False
    if not configured:
        return
    message = api_wallet_expiry_message(
        hyperliquid_futures(config).api_wallet_valid_until(), int(time() * 1000)
    )
    if message is None:
        return
    logging.warning(message)
    TelegramDelivery().send_once(message)
