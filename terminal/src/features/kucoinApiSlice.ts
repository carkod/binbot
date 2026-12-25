import { createApi, fetchBaseQuery } from "@reduxjs/toolkit/query/react";
import { getApiErrorMessage, notifification } from "../utils/api";
import { kucoinFetch, kucoinPath } from "../utils/kucoinTransport";
import { BinanceKlineIntervals, KucoinKlineIntervals } from "../utils/enums";
import { floatSafe } from "../utils/math";
import {
  analyzeKucoinOrderBook,
  type KucoinOrderBook,
  type ObiSnapshot,
} from "./kucoinLiquidity";
import {
  hyperliquidLiquidity,
  hyperliquidRankings,
  mergeHyperliquidTrades,
  streamHyperliquidTrades,
} from "./hyperliquidMarket";
import type { KucoinMarketTrade } from "./kucoinTrades";

export interface KucoinFuturesTicker24 {
  sequence: number;
  symbol: string;
  side: "buy" | "sell";
  size: number;
  tradeId: string;
  price: string;
  bestBidPrice: string;
  bestBidSize: number;
  bestAskPrice: string;
  bestAskSize: number;
  ts: number;
}

export interface KucoinFuturesContract {
  symbol: string;
  multiplier: number;
}

type KucoinFuturesKline = [
  timestamp: number,
  open: number | string,
  high: number | string,
  low: number | string,
  close: number | string,
  volume: number | string,
  turnover: number | string,
];

type KucoinFuturesKlineResponse = {
  code: string;
  data: KucoinFuturesKline[];
};

export interface BtcCloseSeries {
  symbol: "XBTUSDTM" | "BTC-USDT";
  interval: BinanceKlineIntervals.FIFTEEN_MINUTES;
  timestamp: string[];
  high: number[];
  low: number[];
  close: number[];
}

const FIFTEEN_MINUTES_MS = 15 * 60 * 1000;

/** Seven days of 15-minute candles, the window of the gainers vs losers chart. */
export const BTC_WEEK_CANDLES = 672;

export const transformBtcCloseSeries = ({
  data,
}: KucoinFuturesKlineResponse): BtcCloseSeries => {
  const chronologicalCandles = [...data].sort(
    (left, right) => left[0] - right[0],
  );

  return {
    symbol: "XBTUSDTM",
    interval: BinanceKlineIntervals.FIFTEEN_MINUTES,
    timestamp: chronologicalCandles.map(([timestamp]) =>
      new Date(timestamp + FIFTEEN_MINUTES_MS).toISOString(),
    ),
    high: chronologicalCandles.map((candle) => Number(candle[2])),
    low: chronologicalCandles.map((candle) => Number(candle[3])),
    close: chronologicalCandles.map((candle) => Number(candle[4])),
  };
};

/** KuCoin spot candle: [open time (s), open, close, high, low, volume, turnover]. */
type KucoinSpotCandle = [
  timestamp: string,
  open: string,
  close: string,
  high: string,
  low: string,
  volume: string,
  turnover: string,
];

type KucoinSpotCandlesResponse = {
  code: string;
  msg?: string;
  data?: KucoinSpotCandle[];
};

/**
 * Latest week of BTC-USDT spot candles, timestamped at each candle's close.
 * Spot columns are ordered open, close, high, low, unlike futures.
 */
export const transformBtcSpotWeek = (
  candles: KucoinSpotCandle[],
): BtcCloseSeries => {
  const latest = candles
    .map((candle) => ({
      closeTime: Number(candle[0]) * 1000 + FIFTEEN_MINUTES_MS,
      close: Number(candle[2]),
      high: Number(candle[3]),
      low: Number(candle[4]),
    }))
    .sort((left, right) => left.closeTime - right.closeTime)
    .slice(-BTC_WEEK_CANDLES);

  return {
    symbol: "BTC-USDT",
    interval: BinanceKlineIntervals.FIFTEEN_MINUTES,
    timestamp: latest.map(({ closeTime }) => new Date(closeTime).toISOString()),
    high: latest.map(({ high }) => high),
    low: latest.map(({ low }) => low),
    close: latest.map(({ close }) => close),
  };
};

async function queryHyperliquid<T>(read: () => Promise<T>) {
  try {
    return { data: await read() };
  } catch (error) {
    return {
      error: {
        status: "CUSTOM_ERROR" as const,
        error:
          error instanceof Error
            ? error.message
            : "Invalid Hyperliquid market data",
      },
    };
  }
}

/** KuCoin spot API, which returns up to 1,500 candles a request. */
const kucoinSpotBaseQuery = fetchBaseQuery({
  baseUrl: kucoinPath("spot", "/api/v1"),
  fetchFn: kucoinFetch,
});

/**
 * Kucoin Futures API slice
 *
 * Calling Kucoin Futures API directly to reduce weight of requests to Binbot API
 * backend already makes a lot of requests
 */
export const kucoinApiSlice = createApi({
  baseQuery: fetchBaseQuery({
    baseUrl: kucoinPath("futures", "/api/v1"),
    fetchFn: kucoinFetch,
  }),
  reducerPath: "kucoinApi",
  endpoints: (build) => ({
    futuresLiquidity: build.query<ObiSnapshot, string>({
      async queryFn(symbol, _api, _extraOptions, baseQuery) {
        const [bookResult, contractResult] = await Promise.all([
          baseQuery({ url: "/level2/depth100", params: { symbol } }),
          baseQuery({ url: `/contracts/${encodeURIComponent(symbol)}` }),
        ]);

        if (bookResult.error) return { error: bookResult.error };
        if (contractResult.error) return { error: contractResult.error };

        const book = bookResult.data as {
          code: string;
          data?: KucoinOrderBook;
        };

        const contract = contractResult.data as {
          code: string;
          data?: {
            symbol: string;
            multiplier: number | string;
            quoteCurrency: string;
            isInverse: boolean;
          };
        };

        try {
          if (book?.code !== "200000") {
            throw new Error(
              getApiErrorMessage(
                { data: book },
                "KuCoin order-book request failed",
              ),
            );
          }
          if (contract?.code !== "200000") {
            throw new Error(
              getApiErrorMessage(
                { data: contract },
                "KuCoin contract request failed",
              ),
            );
          }
          if (
            book.data?.symbol !== symbol ||
            contract.data?.symbol !== symbol ||
            contract.data.quoteCurrency !== "USDT" ||
            contract.data.isInverse !== false
          ) {
            throw new Error("KuCoin USDT futures liquidity is unavailable");
          }

          // KuCoin Futures depth timestamps are Unix nanoseconds.
          const timestamp = Number(book.data.ts) / 1_000_000;

          if (!Number.isFinite(timestamp) || timestamp <= 0) {
            throw new Error("Invalid KuCoin snapshot timestamp");
          }
          return {
            data: {
              ...analyzeKucoinOrderBook(
                book.data,
                Number(contract.data.multiplier),
              ),
              timestamp,
              multiplier: Number(contract.data.multiplier),
            },
          };
        } catch (error) {
          return {
            error: {
              status: "CUSTOM_ERROR",
              error:
                error instanceof Error
                  ? error.message
                  : "Invalid KuCoin liquidity data",
            },
          };
        }
      },
    }),
    btcCloseSeries: build.query<BtcCloseSeries, void>({
      query: () => ({
        url: import.meta.env.VITE_KUCOIN_BTC_KLINES || "/kline/query",
        params: {
          symbol: "XBTUSDTM",
          granularity: 15,
        },
      }),
      transformResponse: transformBtcCloseSeries,
    }),
    btcWeekCloseSeries: build.query<BtcCloseSeries, void>({
      async queryFn(_arg, api, extraOptions) {
        const endAt = Math.floor(Date.now() / 1000);

        const result = await kucoinSpotBaseQuery(
          {
            url: "/market/candles",
            params: {
              symbol: "BTC-USDT",
              type: KucoinKlineIntervals.FIFTEEN_MINUTES,
              startAt: endAt - (BTC_WEEK_CANDLES * FIFTEEN_MINUTES_MS) / 1000,
              endAt,
            },
          },
          api,
          extraOptions,
        );

        if (result.error) return { error: result.error };

        const response = result.data as KucoinSpotCandlesResponse;

        if (response?.code !== "200000" || !Array.isArray(response.data)) {
          return {
            error: {
              status: "CUSTOM_ERROR",
              error: getApiErrorMessage(
                { data: response },
                "KuCoin BTC candles request failed",
              ),
            },
          };
        }

        return { data: transformBtcSpotWeek(response.data) };
      },
    }),
    futuresRankings: build.query<any, void>({
      query: () => ({
        url: `${import.meta.env.VITE_KUCOIN_TICKER_24}`,
        providesTags: ["kucoin"],
      }),
      transformResponse: (data: any, meta) => {
        if (!meta.response.ok) {
          notifification("error", meta.response.statusText);
        }

        const allPercentageChanges = data.data
          .map((ticker: any) => ({
            symbol: ticker.symbol,
            priceChangePercent: String(
              floatSafe(ticker.priceChgPct ?? ticker.changeRate) * 100,
            ),
          }))
          .sort(
            (a: any, b: any) =>
              parseFloat(a.priceChangePercent) -
              parseFloat(b.priceChangePercent),
          )
          .reverse();

        return allPercentageChanges;
      },
    }),
    futuresTrades: build.query<KucoinMarketTrade[], string>({
      // KuCoin returns only the latest ~100 public trades, newest data first.
      query: (symbol) => ({ url: "/trade/history", params: { symbol } }),
      transformResponse: (response: {
        code: string;
        data?: {
          tradeId: string;
          side: "buy" | "sell";
          price: string;
          size: number;
          ts: number | string;
        }[];
      }) => {
        if (response.code !== "200000" || !response.data) {
          throw new Error("KuCoin trade history request failed");
        }

        return response.data.map((trade) => ({
          tradeId: trade.tradeId,
          side: trade.side,
          price: Number(trade.price),
          size: Number(trade.size),
          // KuCoin Futures trade timestamps are Unix nanoseconds.
          timestamp: Number(trade.ts) / 1_000_000,
        }));
      },
    }),
    hyperliquidLiquidity: build.query<ObiSnapshot, string>({
      queryFn: (name) => queryHyperliquid(() => hyperliquidLiquidity(name)),
    }),
    hyperliquidRankings: build.query<
      { symbol: string; priceChangePercent: string }[],
      void
    >({
      queryFn: () => queryHyperliquid(hyperliquidRankings),
    }),
    hyperliquidTrades: build.query<KucoinMarketTrade[], string>({
      // The stream fills this list; its first message has the latest trades.
      queryFn: () => ({ data: [] }),
      keepUnusedDataFor: 0,
      async onCacheEntryAdded(
        name,
        { updateCachedData, cacheDataLoaded, cacheEntryRemoved },
      ) {
        await cacheDataLoaded;

        const stop = streamHyperliquidTrades(name, (trades) =>
          updateCachedData((current) =>
            mergeHyperliquidTrades(current, trades, Date.now()),
          ),
        );

        await cacheEntryRemoved;
        stop();
      },
    }),
    futuresContract: build.query<KucoinFuturesContract, string>({
      query: (symbol) => ({
        url: `/contracts/${symbol}`,
      }),
      transformResponse: (data: any) => ({
        symbol: data.data.symbol,
        multiplier: floatSafe(data.data.multiplier) || 1,
      }),
    }),
  }),
});

export const {
  useFuturesLiquidityQuery,
  useBtcCloseSeriesQuery,
  useBtcWeekCloseSeriesQuery,
  useFuturesRankingsQuery,
  useFuturesContractQuery,
  useFuturesTradesQuery,
  useHyperliquidLiquidityQuery,
  useHyperliquidRankingsQuery,
  useHyperliquidTradesQuery,
} = kucoinApiSlice;
