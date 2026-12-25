from pybinbot import ExchangeId, FuturesExchange, KucoinFutures

from api.exchange_apis.hyperliquid.account import hyperliquid_futures
from api.tools.config import Config


def futures_exchange(exchange_id: ExchangeId, config: Config) -> FuturesExchange:
    """The futures client of the configured exchange. Deal code calls only
    the FuturesExchange methods, so every exchange runs the same deals."""
    match exchange_id:
        case ExchangeId.KUCOIN:
            return KucoinFutures(
                key=config.kucoin_key,
                secret=config.kucoin_secret,
                passphrase=config.kucoin_passphrase,
            )
        case ExchangeId.HYPERLIQUID:
            return hyperliquid_futures(config)
        case _:
            raise NotImplementedError(
                f"Futures trading is not implemented for {exchange_id.value}"
            )
