import type { StandardResponse } from "../utils/api.types";
import { readApiResponse } from "../utils/api";
import type { BinanceKlineIntervals } from "../utils/enums";
import { userApiSlice } from "./userApiSlice";

export interface GainersLosersAggregatePoint {
  timestamp: string;
  gainer_magnitude: number;
  loser_magnitude: number;
  advancers: number;
  decliners: number;
}

export interface FastestMover {
  symbol: string;
  price_change_1h_percent: number;
  price_change_3h_percent: number | null;
  price_change_percent: number;
  last_price: number;
  turnover_24h: number;
}

export interface FastestMoversSnapshot {
  source: string;
  recorded_at: string | null;
  comparison_at: string | null;
  gainers: FastestMover[];
  losers: FastestMover[];
}

/** One contract at the latest stored 15m boundary. A metric is null when its
 * stored window has a gap. */
export interface FuturesMarketActivityEntry {
  symbol: string;
  candle_price_change: number | null;
  turnover_15m: number | null;
  turnover_baseline: number | null;
  relative_turnover: number | null;
  open_interest: number | null;
  oi_growth_15m: number | null;
  oi_acceleration_15m: number | null;
  oi_growth_1h: number | null;
  oi_acceleration_1h: number | null;
}

export interface FuturesMarketActivity {
  as_of: string | null;
  symbols: FuturesMarketActivityEntry[];
}

/**
 * Difference between balanceApiSlice and marketApiSlice
 * is one comes from market the other comes from binance account.
 * Everything that comes from market, doesn't require authentication/Signed URLs.
 *
 * Some other data such as benchmark, are a mix of both market and account data, those should be in the balanceApiSlice, because at least one requires authentication.
 */
export const marketApiSlice = userApiSlice.injectEndpoints({
  endpoints: (build) => ({
    cvdSymbol: build.query<CvdSymbol, string>({
      query: (symbol) => ({
        url: "/charts/cvd-symbol",
        params: { symbol, limit: 15 },
      }),
    }),
    btcChop: build.query<BtcChop, void>({
      query: () => ({ url: "/charts/btc-chop?limit=672" }),
    }),
    fastestMovers: build.query<FastestMoversSnapshot, void>({
      query: () => ({ url: "/charts/fastest_movers?limit=10" }),
      transformResponse: (response: StandardResponse) =>
        readApiResponse(response),
    }),
    futuresMarketActivity: build.query<FuturesMarketActivity, void>({
      query: () => ({ url: "/charts/futures-market-activity" }),
      transformResponse: (response: StandardResponse) =>
        readApiResponse(response),
    }),
    gainersLosersAggregate: build.query<GainersLosersAggregatePoint[], void>({
      query: () => ({
        url: "/charts/gainers-losers-aggregate?limit=672",
      }),
      transformResponse: (response: StandardResponse) =>
        readApiResponse(response),
    }),
  }),
});

export const {
  useFastestMoversQuery,
  useFuturesMarketActivityQuery,
  useGainersLosersAggregateQuery,
  useBtcChopQuery,
  useCvdSymbolQuery,
} = marketApiSlice;

export interface CvdPoint {
  timestamp: string;
  buy: number | null;
  sell: number | null;
  cvd: number | null;
  expected_symbols: number | null;
  covered_symbols: number;
  observed_minutes: number;
  complete: boolean;
  gap: boolean;
  current: boolean;
  universe_changed: boolean;
}

export interface CvdSymbol {
  source: string;
  symbol: string;
  data: CvdPoint[];
  reset_at: string;
  updated_at: string | null;
  stale: boolean;
  partial: boolean;
}

export interface BtcChopPoint {
  /** Candle close time. */
  timestamp: string;
  close: number;
  crossings: number;
  efficiency: number | null;
  atr_pct: number;
  atr_percentile: number;
  change_6h_pct: number;
  raw_chop: boolean;
  /** Raw chop on this bar and the previous one. */
  chop: boolean;
}

export interface BtcChopThresholds {
  window_bars: number;
  min_crossings: number;
  max_efficiency: number;
  min_atr_percentile: number;
  crossing_buffer_atr: number;
  percentile_bars: number;
  persistence_bars: number;
}

export interface BtcChop {
  symbol: string;
  interval: BinanceKlineIntervals;
  as_of: string;
  thresholds: BtcChopThresholds;
  data: BtcChopPoint[];
}
