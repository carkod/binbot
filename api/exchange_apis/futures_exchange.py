from pybinbot import ExchangeId, FuturesExchange, KucoinFutures

from api.exchange_apis.hyperliquid.account import hyperliquid_futures
from api.tools.config import Config


def same_client_oid(first: str | None, second: str | None) -> bool:
    """Two client order ids name the same order.

    Binbot saves the id it generated, a dashed UUID. Hyperliquid keeps only
    the 32 hex digits and reports them as 0x followed by the digits, so the
    saved and the reported id differ in form but not in value."""
    if first is None or second is None:
        return False

    def digits(value: str) -> str:
        return value.lower().removeprefix("0x").replace("-", "")

    return digits(first) == digits(second)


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
