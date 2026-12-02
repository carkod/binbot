#!/usr/bin/env python3
"""Read-only exit-parameter analysis for one KuCoin futures symbol.

Usage:
    uv run python -m ai_workflow.analysis SYMBOL [--position short|long] [--bot-id UUID]
                          [--notional USDT] [--json]

Reads only. It never writes to the binbot API or to KuCoin.

Credentials (never printed): BINBOT_TERMINAL_API_BASE_URL and
BINBOT_TERMINAL_API_TOKEN, or BINBOT_API_BASE and BINBOT_API_TOKEN.
Load ~/binquant/.env, ~/binquant/.env.local, then the binbot repository's .env.
BINBOT_ENV_FILE selects a single file instead. Environment variables win.
The KuCoin endpoints used here are public and need no credentials.

Output: one JSON object on stdout. Exit code 0 on success.
"""

import argparse
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_ENV_PATH = Path(__file__).resolve().parents[1] / ".env"
BINQUANT_ENV_PATHS = (
    Path.home() / "binquant" / ".env",
    Path.home() / "binquant" / ".env.local",
)
KUCOIN = "https://api-futures.kucoin.com"
BAR_MS = 15 * 60 * 1000
# KuCoin returns the OLDEST bars from `from`, capped at about 200 per request.
# Page in windows below the cap and join them.
PAGE_BARS = 190

# Sizing rules, as multiples of the median 15m range over the last 6 hours.
STOP_MULT, PROFIT_MULT, DEVIATION_MULT = 0.8, 1.0, 0.6
STOP_BOUNDS = (1.5, 6.5)  # 6.5 = Lifecycle.RECOVERY_STOP_CAP_PCT
PROFIT_BOUNDS = (2.0, 6.0)  # 6.0 = Lifecycle.RECOVERY_TRAILING_PROFIT_CAP_PCT
DEVIATION_FLOOR = 1.0
MIN_LOCKED_PROFIT = 1.0  # trailing_profit - trailing_deviation, in percent points
FIT_BAND = 0.25  # existing value within +-25% of the rule value = "fits"
MIN_CHANGE = 0.25  # smaller changes are not worth an exchange order replace
FLOW_THRESHOLD = 0.10  # taker buy/sell imbalance that counts as directional
FRACTAL_WING = 2  # same as LowerHighPattern.FRACTAL_WING
STRUCTURE_BARS = 40  # same as LowerHighPattern.LOOKBACK_BARS


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def load_credentials() -> tuple[str, str]:
    env_override = os.environ.get("BINBOT_ENV_FILE")
    paths = (
        (Path(env_override).expanduser(),)
        if env_override
        else (*BINQUANT_ENV_PATHS, DEFAULT_ENV_PATH)
    )
    sources = [load_env(path) for path in paths if path.is_file()]
    sources.append(dict(os.environ))
    base, token = "", ""
    for values in sources:
        base = (
            values.get("BINBOT_API_BASE")
            or values.get("BINBOT_TERMINAL_API_BASE_URL")
            or base
        )
        token = (
            values.get("BINBOT_API_TOKEN")
            or values.get("BINBOT_TERMINAL_API_TOKEN")
            or token
        )
    if not base or not token:
        sys.exit(
            "Missing API credentials. Set BINBOT_TERMINAL_API_BASE_URL and "
            "BINBOT_TERMINAL_API_TOKEN (or BINBOT_API_BASE and BINBOT_API_TOKEN) "
            "in the environment, binbot .env or binquant .env.local. "
            "BINBOT_ENV_FILE selects a different file."
        )
    return base.rstrip("/"), token


def http_get(url: str, headers: dict[str, str] | None = None) -> dict:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "curl/8",
            "accept": "application/json",
            **(headers or {}),
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def round_step(value: float, step: float = 0.5) -> float:
    return round(round(value / step) * step, 2)


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def fetch_klines(symbol: str, hours: int) -> list[list[float]]:
    now = int(time.time() * 1000)
    start = now - hours * 3_600_000
    rows: dict[int, list[float]] = {}
    cursor = start
    while cursor < now:
        end = min(now, cursor + PAGE_BARS * BAR_MS)
        query = urllib.parse.urlencode(
            {"symbol": symbol, "granularity": 15, "from": cursor, "to": end}
        )
        for raw in http_get(f"{KUCOIN}/api/v1/kline/query?{query}")["data"]:
            rows[int(raw[0])] = [int(raw[0])] + [float(x) for x in raw[1:5]]
        cursor = end
    # Drop the bar still forming.
    return [r for _, r in sorted(rows.items()) if r[0] + BAR_MS <= now]


def range_pct(bar: list[float]) -> float:
    return (bar[2] - bar[3]) / bar[1] * 100


def fractal_indices(values: list[float], *, highs: bool) -> list[int]:
    picks = []
    for i in range(FRACTAL_WING, len(values) - FRACTAL_WING):
        window = values[i - FRACTAL_WING : i + FRACTAL_WING + 1]
        extreme = max(window) if highs else min(window)
        if values[i] == extreme and window.count(extreme) == 1:
            picks.append(i)
    return picks


def structure(bars: list[list[float]], position: str) -> dict:
    """Approximate LowerHighPattern / higher-low structure, relative to the position.

    Uses the same fractal rule and 40-bar window as binquant LowerHighPattern.
    It leaves out that class's 5% separation and slope gates, so it fires
    earlier and more often.
    """
    window = bars[-STRUCTURE_BARS:]
    high_idx = fractal_indices([b[2] for b in window], highs=True)
    low_idx = fractal_indices([b[3] for b in window], highs=False)
    lower_high = (
        len(high_idx) >= 2 and window[high_idx[-1]][2] < window[high_idx[-2]][2]
    )
    higher_low = len(low_idx) >= 2 and window[low_idx[-1]][3] > window[low_idx[-2]][3]
    higher_high = (
        len(high_idx) >= 2 and window[high_idx[-1]][2] > window[high_idx[-2]][2]
    )
    lower_low = len(low_idx) >= 2 and window[low_idx[-1]][3] < window[low_idx[-2]][3]
    if position == "short":
        favorable, adverse = lower_high or lower_low, higher_low or higher_high
        label = (
            "favorable"
            if favorable and not adverse
            else "adverse"
            if adverse and not favorable
            else "mixed"
            if favorable
            else "none"
        )
    else:
        favorable, adverse = higher_low or higher_high, lower_high or lower_low
        label = (
            "favorable"
            if favorable and not adverse
            else "adverse"
            if adverse and not favorable
            else "mixed"
            if favorable
            else "none"
        )
    return {
        "label": label,
        "lower_high": lower_high,
        "higher_low": higher_low,
        "lower_low": lower_low,
        "higher_high": higher_high,
        "fractal_highs": len(high_idx),
        "fractal_lows": len(low_idx),
    }


def cvd_summary(base: str, token: str, symbol: str) -> dict | None:
    try:
        payload = http_get(
            f"{base}/charts/cvd-symbol?symbol={symbol}&limit=720",
            {
                "Authorization": f"Bearer {token}",
                "Origin": "https://terminal.binbot.in",
            },
        )
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
        return {"error": str(error)}
    rows = [r for r in payload.get("data", []) if r.get("buy") is not None]
    windows = {}
    for minutes in (15, 60, 180, 720):
        chunk = rows[-minutes:]
        buy = sum(r["buy"] for r in chunk)
        sell = sum(r["sell"] for r in chunk)
        windows[minutes] = {
            "buy": round(buy),
            "sell": round(sell),
            "imbalance": round((buy - sell) / (buy + sell), 3) if buy + sell else 0.0,
        }
    return {
        "windows": windows,
        "stale": payload.get("stale"),
        "partial": payload.get("partial"),
        "minutes": len(rows),
    }


def book_summary(
    symbol: str, multiplier: float, notional: float, position: str
) -> dict:
    book = http_get(f"{KUCOIN}/api/v1/level2/depth100?symbol={symbol}")["data"]
    bids = [(float(p), float(q)) for p, q in book["bids"]]
    asks = [(float(p), float(q)) for p, q in book["asks"]]
    best_bid, best_ask = bids[0][0], asks[0][0]
    mid = (best_bid + best_ask) / 2
    depth = {}
    for band in (10, 25, 50):
        bid = sum(p * q * multiplier for p, q in bids if p >= mid * (1 - band / 1e4))
        ask = sum(p * q * multiplier for p, q in asks if p <= mid * (1 + band / 1e4))
        depth[band] = {"bid": round(bid), "ask": round(ask)}
    exit_side = "ask" if position == "short" else "bid"  # a short closes by buying
    return {
        "bid": best_bid,
        "ask": best_ask,
        "spread_bps": round((best_ask - best_bid) / mid * 1e4, 1),
        "depth_usdt": depth,
        "exit_side": exit_side,
        "notional_vs_25bps_exit_depth": round(notional / depth[25][exit_side], 3)
        if depth[25][exit_side]
        else None,
    }


def trades_summary(symbol: str, multiplier: float) -> dict:
    trades = http_get(f"{KUCOIN}/api/v1/trade/history?symbol={symbol}")["data"]
    sizes = [float(t["size"]) * float(t["price"]) * multiplier for t in trades]
    buy = sum(s for s, t in zip(sizes, trades) if t["side"] == "buy")
    sell = sum(s for s, t in zip(sizes, trades) if t["side"] == "sell")
    stamps = [t["ts"] / 1e9 for t in trades]
    return {
        "count": len(trades),
        "window_seconds": round(max(stamps) - min(stamps)) if stamps else 0,
        "buy_usdt": round(buy),
        "sell_usdt": round(sell),
        "buy_share": round(buy / (buy + sell), 2) if buy + sell else None,
        "avg_trade_usdt": round(statistics.mean(sizes), 1) if sizes else None,
        "max_trade_usdt": round(max(sizes)) if sizes else None,
    }


def find_bot(base: str, token: str, symbol: str, bot_id: str | None) -> dict | None:
    headers = {
        "Authorization": f"Bearer {token}",
        "Origin": "https://terminal.binbot.in",
    }
    try:
        if bot_id:
            return http_get(f"{base}/bot/{bot_id}", headers).get("data")
        now = int(time.time() * 1000)
        query = urllib.parse.urlencode(
            {"status": "all", "start_date": now - 7 * 86_400_000, "end_date": now}
        )
        bots = [
            b
            for b in http_get(f"{base}/bot?{query}", headers).get("data", [])
            if b.get("pair") == symbol
        ]
    except urllib.error.URLError, TimeoutError, json.JSONDecodeError:
        return None
    return max(bots, key=lambda b: b.get("created_at", 0), default=None)


def recommend(median_6h: float) -> dict[str, float]:
    stop = round_step(clamp(STOP_MULT * median_6h, *STOP_BOUNDS))
    profit = round_step(clamp(PROFIT_MULT * median_6h, *PROFIT_BOUNDS))
    deviation = round_step(max(DEVIATION_FLOOR, DEVIATION_MULT * median_6h))
    deviation = min(deviation, profit - MIN_LOCKED_PROFIT)
    return {
        "stop_loss": stop,
        "trailing_profit": profit,
        "trailing_deviation": deviation,
    }


def decide(
    rec: dict[str, float],
    bot: dict | None,
    position: str,
    structure_label: str,
    flow_label: str,
) -> dict:
    reasons: list[str] = []
    if bot is None:
        return {
            "verdict": "NEW",
            "values": rec,
            "reasons": ["No bot found. Use the rule values."],
        }
    existing = {k: float(bot[k]) for k in rec}
    deal = bot.get("deal") or {}
    if deal.get("position_size_order") is not None:
        return {
            "verdict": "FREEZE",
            "values": existing,
            "reasons": [
                "A dynamic-sizing order is pending. Do not change parameters until it settles."
            ],
        }
    if bot.get("status") != "active":
        return {
            "verdict": "PRE-ENTRY",
            "values": rec,
            "reasons": [
                f"Bot status is {bot.get('status')}. No live position, so the rule values apply."
            ],
        }
    ratios = {k: existing[k] / rec[k] for k in rec}
    fits = all(1 - FIT_BAND <= r <= 1 + FIT_BAND for r in ratios.values())
    adverse = structure_label == "adverse" or flow_label == "adverse"
    armed = float(deal.get("trailing_stop_loss_price") or 0) != 0
    if adverse:
        values = {k: min(existing[k], rec[k]) for k in rec}
        reasons.append(
            "Structure or flow is against the position. Ratchet tighter only."
        )
        verdict = "TIGHTEN"
    elif fits:
        values, verdict = existing, "HOLD"
        reasons.append("All three values are within 25% of the rule values.")
        if structure_label == "favorable" or flow_label == "favorable":
            reasons.append("Structure or flow confirms the position.")
    else:
        values = {k: min(existing[k], rec[k]) for k in rec} if armed else rec
        verdict = "RESIZE"
        reasons.append("Volatility moved. Existing values no longer fit the market.")
        if armed:
            reasons.append("Trailing is armed, so the stop may only tighten.")
    changed = {k: v for k, v in values.items() if abs(v - existing[k]) >= MIN_CHANGE}
    if verdict in {"TIGHTEN", "RESIZE"} and not changed:
        verdict, values = "HOLD", existing
        reasons.append(
            "Every change is below 0.25 points. Skip it to avoid order churn."
        )
    return {
        "verdict": verdict,
        "values": values,
        "reasons": reasons,
        "ratios": {k: round(v, 2) for k, v in ratios.items()},
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only exit-parameter analysis for one KuCoin futures symbol."
    )
    parser.add_argument("symbol")
    parser.add_argument("--position", choices=["short", "long"])
    parser.add_argument("--bot-id")
    parser.add_argument("--notional", type=float)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    symbol = args.symbol.upper()

    base, token = load_credentials()

    contract = next(
        c
        for c in http_get(f"{KUCOIN}/api/v1/contracts/active")["data"]
        if c["symbol"] == symbol
    )
    multiplier = float(contract["multiplier"])
    bot = find_bot(base, token, symbol, args.bot_id)
    position = args.position or (bot or {}).get("position") or "short"
    notional = args.notional or (
        float(bot["fiat_order_size"]) * float(bot.get("futures_leverage") or 1)
        if bot
        else 20.0
    )

    bars = fetch_klines(symbol, 24 * 7)
    ranges = [range_pct(b) for b in bars]
    median_6h = statistics.median(ranges[-24:])
    stats = {
        "last_price": float(contract["lastTradePrice"]),
        "tick_size": float(contract["tickSize"]),
        "multiplier": multiplier,
        "taker_fee_rate": contract.get("takerFeeRate"),
        "bars": len(bars),
        "range_median_2h": round(statistics.median(ranges[-8:]), 2),
        "range_median_6h": round(median_6h, 2),
        "range_median_24h": round(statistics.median(ranges[-96:]), 2),
        "range_median_7d": round(statistics.median(ranges), 2),
        "high_24h": max(b[2] for b in bars[-96:]),
        "low_24h": min(b[3] for b in bars[-96:]),
    }
    stats["regime_ratio_6h_vs_7d"] = round(
        stats["range_median_6h"] / stats["range_median_7d"], 2
    )

    rec = recommend(median_6h)
    structure_info = structure(bars, position)
    cvd = cvd_summary(base, token, symbol)
    book = book_summary(symbol, multiplier, notional, position)
    trades = trades_summary(symbol, multiplier)

    flow_label = "unknown"
    if cvd and "windows" in cvd:
        imbalance = cvd["windows"][60]["imbalance"]
        toward = (
            -imbalance if position == "short" else imbalance
        )  # positive = with the position
        flow_label = (
            "favorable"
            if toward > FLOW_THRESHOLD
            else "adverse"
            if toward < -FLOW_THRESHOLD
            else "neutral"
        )

    decision = decide(rec, bot, position, structure_info["label"], flow_label)
    warnings = []
    if book["spread_bps"] > 15:
        warnings.append(f"Spread is wide: {book['spread_bps']} bps.")
    ratio = book["notional_vs_25bps_exit_depth"]
    if ratio is not None and ratio > 0.05:
        warnings.append(
            f"Position is {ratio:.0%} of the exit-side depth within 25 bps. Expect slippage."
        )
    if (
        trades["max_trade_usdt"]
        and trades["max_trade_usdt"] > book["depth_usdt"][25][book["exit_side"]]
    ):
        warnings.append(
            "One recent trade is larger than the exit-side depth within 25 bps. Wicks are likely; do not set a stop below the rule value."
        )
    if cvd and (cvd.get("stale") or "error" in cvd):
        warnings.append("CVD data is stale or missing. Do not use it as a gate.")
    if stats["regime_ratio_6h_vs_7d"] > 2 or stats["regime_ratio_6h_vs_7d"] < 0.5:
        warnings.append(
            "The 6h range is far from the 7-day range. The regime is unusual; the rule values may not last."
        )
    stop_usdt = notional * decision["values"]["stop_loss"] / 100
    report = {
        "symbol": symbol,
        "position": position,
        "notional_usdt": round(notional, 2),
        "market": stats,
        "rule_values": rec,
        "structure": structure_info,
        "flow": {"label": flow_label, "cvd": cvd},
        "book": book,
        "trades": trades,
        "bot": None
        if bot is None
        else {
            k: bot.get(k)
            for k in (
                "id",
                "status",
                "position",
                "stop_loss",
                "trailing_profit",
                "trailing_deviation",
                "entry_price",
                "entry_mode",
                "dynamic_position_sizing",
                "dynamic_trailing",
                "fiat_order_size",
                "futures_leverage",
            )
        },
        "decision": decision,
        "max_loss_at_stop_usdt": round(stop_usdt, 2),
        "warnings": warnings,
    }
    print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
