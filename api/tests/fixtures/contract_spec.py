from pybinbot import ContractSpec


def kucoin_contract(
    tick_size: float = 0.01,
    *,
    multiplier: float = 1,
    lot_size: float = 1,
    taker_fee_rate: float | None = None,
    symbol: str = "BEATUSDTM",
) -> ContractSpec:
    """A KuCoin contract: a fixed price tick and whole-contract lots."""
    return ContractSpec(
        symbol=symbol,
        settle_currency="USDT",
        multiplier=multiplier,
        lot_size=lot_size,
        min_size=lot_size,
        tick_size=tick_size,
        taker_fee_rate=taker_fee_rate,
    )
