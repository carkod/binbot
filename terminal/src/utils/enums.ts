// Backend API types
// mostly copied from from api/tools/enum_definitions.py
// strings have to match exactly those in the back-end

export enum BotStatus {
  ALL = "all",
  INACTIVE = "inactive",
  ACTIVE = "active",
  PENDING = "pending",
  COMPLETED = "completed",
  CLOSED = "closed",
  ERROR = "error",
}

export enum EntryMode {
  IMMEDIATE = "immediate",
  CONDITIONAL_LIMIT = "conditional_limit",
}

export enum BotPosition {
  LONG = "long",
  SHORT = "short",
}

export enum DealType {
  CONVERSION = "conversion",
  BASE_ORDER = "base_order",
  TAKE_PROFIT = "take_profit",
  STOP_LOSS = "stop_loss",
  SHORT_SELL = "short_sell",
  SHORT_BUY = "short_buy",
  MARGIN_SHORT = "margin_short",
  PANIC_CLOSE = "panic_close",
  TRAILING_PROFIT = "trailing_profit",
  TRAILING_STOP_LOSS = "trailing_stop_loss",
  ALGORITHMIC_CLOSE = "algorithmic_close",
}

export enum TabsKeys {
  MAIN = "main",
  STOPLOSS = "stop-loss",
  TAKEPROFIT = "take-profit",
}

export enum CloseConditions {
  TIMESTAMP = "timestamp",
  MARKET_REVERSAL = "market_reversal",
}

export enum QuoteAsset {
  USDT = "USDT",
  USDC = "USDC",
  BTC = "BTC",
  ETH = "ETH",
  TRY = "TRY",
}

export enum ExchangeId {
  KUCOIN = "kucoin",
  BINANCE = "binance",
  HYPERLIQUID = "hyperliquid",
}

/**
 * Kline intervals, as pybinbot's shared/enums.py defines them.
 * KucoinKlineIntervals is KuCoin's request format. BinanceKlineIntervals is
 * Binance's request format, and also the format of binbot's own interval
 * fields, such as bot.candlestick_interval and the charts API labels.
 */
export enum KucoinKlineIntervals {
  ONE_MINUTE = "1min",
  THREE_MINUTES = "3min",
  FIVE_MINUTES = "5min",
  FIFTEEN_MINUTES = "15min",
  THIRTY_MINUTES = "30min",
  ONE_HOUR = "1hour",
  TWO_HOURS = "2hour",
  FOUR_HOURS = "4hour",
  SIX_HOURS = "6hour",
  EIGHT_HOURS = "8hour",
  TWELVE_HOURS = "12hour",
  ONE_DAY = "1day",
  ONE_WEEK = "1week",
}

export enum BinanceKlineIntervals {
  ONE_MINUTE = "1m",
  THREE_MINUTES = "3m",
  FIVE_MINUTES = "5m",
  FIFTEEN_MINUTES = "15m",
  THIRTY_MINUTES = "30m",
  ONE_HOUR = "1h",
  TWO_HOURS = "2h",
  FOUR_HOURS = "4h",
  SIX_HOURS = "6h",
  EIGHT_HOURS = "8h",
  TWELVE_HOURS = "12h",
  ONE_DAY = "1d",
  THREE_DAYS = "3d",
  ONE_WEEK = "1w",
  ONE_MONTH = "1M",
}

export enum MarketType {
  SPOT = "SPOT",
  MARGIN = "MARGIN",
  FUTURES = "FUTURES",
}
