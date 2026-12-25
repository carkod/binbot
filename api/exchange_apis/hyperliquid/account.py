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


def hyperliquid_futures(config: Config) -> HyperliquidFutures:
    """The Hyperliquid client for binbot's account. Creating it sends no
    request; the SDK loads on first use."""
    return HyperliquidFutures(
        account_address=config.hyperliquid_account_address,
        api_private_key=config.hyperliquid_api_private_key,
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
