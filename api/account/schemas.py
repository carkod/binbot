from pydantic import BaseModel, Field
from pybinbot import ExchangeId, StandardResponse, round_numbers
from typing import Dict


class BaseBalance(BaseModel):
    """
    Common balance fields shared across balance models.
    """

    estimated_total_fiat: float = Field(
        default=0,
        description="Estimated total in fiat currency e.g. USD or tether token",
    )
    fiat_available: float = Field(
        default=0, description="Amount of fiat currency left unallocated"
    )
    fiat_currency: str = Field(
        default="USDT",
        description="Fiat currency use for trading, this should match autotrade.settings.fiat",
    )


class KucoinBalance(BaseBalance):
    """
    Same as BalanceSchema but with nested account type
    specific to Kucoin exchange
    """

    balances: Dict[str, Dict[str, float]]


class ExchangeBalance(BaseBalance):
    """The funds on one exchange, in that exchange's own fiat currency."""

    exchange_id: ExchangeId
    balances: Dict[str, float] = Field(
        default={}, description="Dictionary of asset balances 'USDC': 120.5"
    )


class BalanceSchema(BaseBalance):
    """
    Blueprint of the bots payload
    All validation and database fields new or old handled here
    """

    balances: Dict[str, float] = Field(
        default={}, description="Dictionary of asset balances 'BTC': 0.5, 'ETH': 0.01"
    )
    total_deposit: float = Field(
        default=0,
        description="Total deposits to the configured exchange, from its ledger",
    )
    exchanges: list[ExchangeBalance] = Field(
        default=[],
        description=(
            "Funds on each exchange with credentials, the configured exchange "
            "first. The fields above describe the configured exchange only, "
            "so that the net balance series covers one exchange."
        ),
    )

    def net_of_deposits(self) -> float:
        """The value that the balance series records: the funds less the
        deposits, so that a deposit is not counted as a gain."""
        return round_numbers(self.estimated_total_fiat - self.total_deposit, 4)


class KucoinBalanceResponse(StandardResponse):
    data: KucoinBalance


class BalanceResponse(StandardResponse):
    data: BalanceSchema


class Binance24Ticker(BaseModel):
    symbol: str
    priceChange: str
    priceChangePercent: str
    weightedAvgPrice: str
    prevClosePrice: str
    lastPrice: str
    lastQty: str
    bidPrice: str
    bidQty: str
    askPrice: str
    askQty: str
    openPrice: str
    highPrice: str
    lowPrice: str
    volume: str
    quoteVolume: str
    openTime: int
    closeTime: int
    firstId: int
    lastId: int
    count: int


class GainersLosersResponse(StandardResponse):
    data: list[Binance24Ticker]
