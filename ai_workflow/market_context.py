"""Compact, timestamped evidence calculated exclusively from production reads."""

from math import isfinite, log
from statistics import median
from time import time
from typing import Any, cast

from pandas import DataFrame
from pandera.typing import DataFrame as TypedDataFrame
from pybinbot import BotModel, Indicators, KlineSchema, Position
from pybinbot.models.cvd import CvdAggregateResponse, CvdSymbolResponse
from kucoin_universal_sdk.generate.futures.positions.model_get_position_details_resp import (
    GetPositionDetailsResp,
)

from ai_workflow.analysis import recommend, structure
from ai_workflow.production import ProductionApi
from api.charts.models import FuturesMarketSnapshot


def finite_number(value: Any) -> float:
    number = float(value)
    if not isfinite(number):
        raise ValueError("Market data must contain finite numbers")
    return number


def regime_measures(closes: list[float]) -> dict[str, Any]:
    # Same 96-bar path-efficiency/oscillation calculation as binquant ContextEvaluator.
    if len(closes) < 96:
        return {"directional": None, "oscillation_intensity": None}
    values = [log(value) for value in closes[-96:]]
    gross = sum(abs(right - left) for left, right in zip(values, values[1:]))
    if gross == 0:
        return {"directional": "NONE", "oscillation_intensity": 0.0}
    net = values[-1] - values[0]
    efficiency = min(abs(net) / gross, 1.0)
    return {
        "directional": ("UP" if net > 0 else "DOWN") if efficiency >= 0.35 else "NONE",
        "oscillation_intensity": round(min(gross / 0.08, 1.0) * (1 - efficiency), 3),
    }


def candle_context(
    raw: list, minutes: int, now: float, position: str
) -> dict[str, Any]:
    interval_ms = minutes * 60_000
    candles = sorted(
        {
            int(row[0]): [int(row[0]), *(finite_number(value) for value in row[1:6])]
            for row in raw
            if len(row) >= 6 and int(row[0]) + interval_ms <= now * 1000
        }.values()
    )
    if not candles or any(min(row[1:5]) <= 0 or row[2] < row[3] for row in candles):
        raise ValueError("No valid completed candles")
    frame = cast(
        TypedDataFrame[KlineSchema],
        DataFrame(
            candles, columns=["open_time", "open", "high", "low", "close", "volume"]
        ),
    )
    for period in (7, 25, 100):
        frame = Indicators.moving_averages(frame, period)
    frame = Indicators.macd(frame)
    frame = Indicators.rsi(frame)
    frame = Indicators.trend_ema(frame)
    for period in (7, 14, 28):
        frame = Indicators.atr(frame, window=period, col_prefix=f"{period}_")
    frame = Indicators.bollinguer_spreads(frame)
    columns = [
        "ma_7",
        "ma_25",
        "ma_100",
        "macd",
        "macd_signal",
        "rsi",
        "ema_fast",
        "ema_slow",
        "7_ATR",
        "14_ATR",
        "28_ATR",
        "bb_upper",
        "bb_mid",
        "bb_lower",
    ]
    latest = {
        key: finite_number(frame[key].iloc[-1])
        if isfinite(frame[key].iloc[-1])
        else None
        for key in columns
    }
    ranges = [(row[2] - row[3]) / row[1] * 100 for row in candles]
    bars_6h = max(1, 360 // minutes)
    recent_range = median(ranges[-bars_6h:])
    baseline_range = median(ranges)
    recent = candles[-96:]
    coverage = len(recent) / ((recent[-1][0] - recent[0][0]) / interval_ms + 1)
    return {
        "bars": len(candles),
        "last_closed_at": (candles[-1][0] + interval_ms) / 1000,
        "recent_coverage": coverage,
        "indicators": latest,
        "atr_pct": {
            str(period): atr / candles[-1][4] * 100
            if (atr := latest[f"{period}_ATR"]) is not None
            else None
            for period in (7, 14, 28)
        },
        "range_median_6h_pct": recent_range,
        "range_median_history_pct": baseline_range,
        "regime_ratio_6h_vs_history": recent_range / baseline_range
        if baseline_range
        else None,
        "regime": regime_measures([row[4] for row in candles]),
        "structure": structure(candles, position),
        "recent_candles": candles[-(40 if minutes == 15 else 12) :],
        "volume_ratio_last_vs_20": candles[-1][5] / frame["volume"].tail(20).mean()
        if frame["volume"].tail(20).mean() > 0
        else None,
    }


def cvd_context(payload: dict, now: float, *, symbol: bool) -> dict[str, Any]:
    cvd = (
        CvdSymbolResponse.model_validate(payload)
        if symbol
        else CvdAggregateResponse.model_validate(payload)
    )
    step = 60 if symbol else 900
    end = int(now) // step * step
    windows = {}
    for minutes in (15, 60, 180, 720):
        selected = [
            row
            for row in cvd.data
            if end - minutes * 60 <= row.timestamp.timestamp() < end
        ]
        observed = [
            row for row in selected if row.buy is not None and row.sell is not None
        ]
        buy = sum(row.buy for row in observed if row.buy is not None)
        sell = sum(row.sell for row in observed if row.sell is not None)
        windows[str(minutes)] = {
            "buy_usdt": buy if observed else None,
            "sell_usdt": sell if observed else None,
            "delta_usdt": buy - sell if observed else None,
            "imbalance": (buy - sell) / (buy + sell) if buy + sell else None,
            "coverage": sum(
                min(row.covered_symbols / row.expected_symbols, 1.0)
                if row.expected_symbols
                else 0.0
                for row in observed
            )
            / (minutes * 60 / step),
            "complete_buckets": sum(row.complete for row in selected),
            "universe_changed": any(row.universe_changed for row in selected),
        }
    return {
        "source": cvd.source,
        "updated_at": cvd.updated_at.isoformat() if cvd.updated_at else None,
        "stale": cvd.stale
        or cvd.updated_at is None
        or not -10 <= now - cvd.updated_at.timestamp() <= 90,
        "partial": cvd.partial,
        "windows": windows,
        "recent": [row.model_dump(mode="json") for row in cvd.data[-5:]],
    }


def liquidity_context(
    book: dict, trades: list, multiplier: float, notional: float, position: str
) -> dict:
    bids = [(finite_number(price), finite_number(size)) for price, size in book["bids"]]
    asks = [(finite_number(price), finite_number(size)) for price, size in book["asks"]]
    if (
        not bids
        or not asks
        or min(price for price, _ in bids + asks) <= 0
        or any(size < 0 for _, size in bids + asks)
    ):
        raise ValueError("Order book is unavailable or invalid")
    bid, ask = max(price for price, _ in bids), min(price for price, _ in asks)
    if ask < bid:
        raise ValueError("Order book is crossed")
    mid = (bid + ask) / 2
    depth = {}
    for bps in (10, 25, 50):
        buy_depth = sum(
            price * size * multiplier
            for price, size in bids
            if price >= mid * (1 - bps / 10_000)
        )
        sell_depth = sum(
            price * size * multiplier
            for price, size in asks
            if price <= mid * (1 + bps / 10_000)
        )
        depth[str(bps)] = {
            "bid_usdt": buy_depth,
            "ask_usdt": sell_depth,
            "imbalance": (buy_depth - sell_depth) / (buy_depth + sell_depth)
            if buy_depth + sell_depth
            else None,
        }
    amounts = [
        (
            finite_number(trade["price"]) * finite_number(trade["size"]) * multiplier,
            trade["side"],
            finite_number(trade["ts"]) / 1e9,
        )
        for trade in trades
    ]
    if not amounts or any(
        amount <= 0 or side not in {"buy", "sell"} for amount, side, _ in amounts
    ):
        raise ValueError("Trade tape is unavailable or invalid")
    buy = sum(amount for amount, side, _ in amounts if side == "buy")
    sell = sum(amount for amount, side, _ in amounts if side == "sell")
    exit_depth = depth["25"]["ask_usdt" if position == "short" else "bid_usdt"]
    return {
        "book": {
            "bid": bid,
            "ask": ask,
            "mid": mid,
            "spread_bps": (ask - bid) / mid * 10_000,
            "depth": depth,
            "exchange_at": finite_number(book["ts"]) / 1e9,
            "position_vs_exit_depth_25bps": notional / exit_depth
            if exit_depth
            else None,
        },
        "tape": {
            "count": len(amounts),
            "buy_usdt": buy,
            "sell_usdt": sell,
            "imbalance": (buy - sell) / (buy + sell),
            "buy_share": buy / (buy + sell),
            "oldest_at": min(stamp for _, _, stamp in amounts),
            "newest_at": max(stamp for _, _, stamp in amounts),
            "largest_trade_usdt": max(amount for amount, _, _ in amounts),
        },
    }


def build_market_context(
    api: ProductionApi,
    bot: BotModel,
    market: FuturesMarketSnapshot,
    benchmark: FuturesMarketSnapshot | None,
) -> dict[str, Any]:
    now = time()
    warnings: list[str] = []
    blockers: list[str] = []
    evidence: dict[str, Any] = {
        "symbol": bot.pair,
        "captured_at": market.captured_at,
        "bot": bot.model_dump(mode="json", exclude={"logs", "orders"}),
        "source_times": {
            name: source.observed_at for name, source in market.sources.items()
        },
        "warnings": warnings,
        "blockers": blockers,
    }
    for name, source in market.sources.items():
        if source.error:
            warnings.append(f"{name} unavailable: {source.error}")
    if not -10 <= now - market.captured_at <= 180:
        blockers.append("Market snapshot is stale or future-dated")
    candles = {}
    for minutes in (5, 15, 60, 1440):
        try:
            source = market.sources[f"candles_{minutes}"]
            candles[str(minutes)] = candle_context(
                source.data, minutes, now, bot.position
            )
        except KeyError, TypeError, ValueError:
            warnings.append(f"{minutes}m candles unavailable")
    evidence["candles"] = candles
    primary = candles.get("15")
    if (
        not primary
        or primary["bars"] < 100
        or primary["recent_coverage"] < 0.9
        or now - primary["last_closed_at"] > 1020
    ):
        blockers.append("Recent, sufficiently complete 15m candles are required")
    else:
        evidence["baseline_parameters"] = recommend(primary["range_median_6h_pct"])
    if benchmark is not None:
        try:
            evidence["btc"] = candle_context(
                benchmark.sources["candles_15"].data, 15, now, bot.position
            )
        except KeyError, TypeError, ValueError:
            warnings.append("BTC context unavailable")
    for name, path, params in (
        ("symbol_cvd", "/charts/cvd-symbol", {"symbol": bot.pair, "limit": 720}),
        ("market_cvd", "/charts/cvd-aggregate", {"limit": 48}),
        ("breadth", "/charts/market-breadth", {"size": 14}),
        ("symbol_metadata", f"/symbol/{bot.pair}", {}),
        ("exchange_position", f"/order/kucoin/futures/position/{bot.pair}", {}),
    ):
        try:
            payload = api.request("GET", path, params=params)
            evidence[name] = (
                cvd_context(payload, now, symbol=name == "symbol_cvd")
                if name.endswith("cvd")
                else payload.get("data")
            )
        except Exception as error:
            evidence[name] = None
            warnings.append(f"{name} unavailable: {type(error).__name__}")
    flow = evidence.get("symbol_cvd")
    if not flow or flow["stale"] or flow["windows"]["60"]["coverage"] < 0.8:
        blockers.append(
            "Fresh symbol CVD with at least 80% one-hour coverage is required"
        )
    try:
        contract = market.sources["contract"].data
        multiplier = finite_number(contract["multiplier"])
        if multiplier <= 0 or contract.get("symbol") != bot.pair:
            raise ValueError("Invalid contract metadata")
        evidence["contract"] = contract
        price = finite_number(contract["lastTradePrice"])
        if price <= 0:
            raise ValueError("Invalid market price")
        direction = -1 if bot.position == Position.short else 1
        position = GetPositionDetailsResp.model_validate(evidence["exchange_position"])
        if position.current_qty is None or position.current_qty == 0:
            raise ValueError("No live exchange position")
        if (position.current_qty < 0) != (bot.position == Position.short):
            raise ValueError("Exchange position direction disagrees with the bot")
        quantity = abs(position.current_qty)
        notional = quantity * multiplier * price
        evidence["position_metrics"] = {
            "contracts": quantity,
            "bot_contracts": bot.deal.current_position_qty,
            "notional_usdt": notional,
            "initial_margin_usdt": bot.fiat_order_size,
            "directional_profit_pct": (price - bot.deal.opening_price)
            / bot.deal.opening_price
            * 100
            * direction
            if bot.deal.opening_price > 0
            else None,
            "loss_at_stop_usdt": quantity
            * multiplier
            * bot.deal.opening_price
            * bot.stop_loss
            / 100,
        }
        evidence["liquidity"] = liquidity_context(
            market.sources["book"].data,
            market.sources["trades"].data,
            multiplier,
            notional,
            bot.position,
        )
        book_time = evidence["liquidity"]["book"]["exchange_at"]
        tape_time = evidence["liquidity"]["tape"]["newest_at"]
        if not all(-10 <= now - stamp <= 180 for stamp in (book_time, tape_time)):
            blockers.append("Order book or trade tape is stale or future-dated")
    except KeyError, TypeError, ValueError:
        blockers.append("Live contract, liquidity and trade-pressure data are required")
    evidence["assembled_at"] = time()
    return evidence
