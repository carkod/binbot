import { createApi, fetchBaseQuery } from "@reduxjs/toolkit/query/react";
import type { FetchBaseQueryError } from "@reduxjs/toolkit/query/react";
import { getApiErrorMessage, notifification } from "../utils/api";
import { kucoinFetch, kucoinPath } from "../utils/kucoinTransport";
import { floatSafe } from "../utils/math";
import {
  analyzeKucoinOrderBook,
  type KucoinOrderBook,
  type ObiSnapshot,
} from "./kucoinLiquidity";
import type { KucoinMarketTrade } from "./kucoinTrades";
import {
  CANDIDATE_INTERVAL_MS,
  TURNOVER_BASELINE_BARS,
  eligibleCandidateContracts,
  openInterestAcceleration,
  readStoredScan,
  relativeTurnover,
  storeScan,
  withScanLock,
} from "./candidateRankings";
import type {
  CandidateCandle,
  CandidateContract,
  CandidateRankings,
  OpenInterestPoint,
} from "./candidateRankings";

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
  interval: "15m";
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
    interval: "15m",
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
    interval: "15m",
    timestamp: latest.map(({ closeTime }) => new Date(closeTime).toISOString()),
    high: latest.map(({ high }) => high),
    low: latest.map(({ low }) => low),
    close: latest.map(({ close }) => close),
  };
};

/** KuCoin spot API, which returns up to 1,500 candles a request. */
const kucoinSpotBaseQuery = fetchBaseQuery({
  baseUrl: kucoinPath("spot", "/api/v1"),
  fetchFn: kucoinFetch,
});

/** Calls that name their host in the path, for requests across both hosts. */
const kucoinPublicBaseQuery = fetchBaseQuery({
  baseUrl: "/",
  timeout: 10_000,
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
    candidateRankings: build.query<
      CandidateRankings,
      { symbols: string[]; asOf: number }
    >({
      // Keep a window's scan while the dashboard is closed and reopened.
      keepUnusedDataFor: CANDIDATE_INTERVAL_MS / 1000,
      async queryFn({ symbols, asOf }, api, extraOptions) {
        const stored = readStoredScan(asOf);

        if (stored) return { data: stored };

        const scan = async (): Promise<
          { data: CandidateRankings } | { error: FetchBaseQueryError }
        > => {
          // Another tab may have finished this window while this one waited.
          const finished = readStoredScan(asOf);

          if (finished) return { data: finished };

          const contractsResult = await kucoinPublicBaseQuery(
            kucoinPath("futures", "/api/v1/contracts/active"),
            api,
            extraOptions,
          );

          if (contractsResult.error) return { error: contractsResult.error };

          const contractsResponse = contractsResult.data as {
            code: string;
            data?: CandidateContract[];
          };

          if (
            contractsResponse?.code !== "200000" ||
            !Array.isArray(contractsResponse.data)
          ) {
            return {
              error: {
                status: "CUSTOM_ERROR",
                error: "KuCoin active contracts unavailable",
              },
            };
          }

          const contracts = eligibleCandidateContracts(
            contractsResponse.data,
            symbols,
          );

          const result: CandidateRankings = {
            asOf,
            eligible: contracts.length,
            turnover: [],
            openInterest: [],
            turnoverFailures: 0,
            openInterestFailures: 0,
            rateLimited: false,
          };

          for (const contract of contracts) {
            if (api.signal.aborted)
              return {
                error: { status: "CUSTOM_ERROR", error: "Scan cancelled" },
              };

            const [candles, interest] = await Promise.all([
              kucoinPublicBaseQuery(
                {
                  url: kucoinPath("futures", "/api/v1/kline/query"),
                  params: {
                    symbol: contract.symbol,
                    granularity: 15,
                    from:
                      asOf -
                      (TURNOVER_BASELINE_BARS + 1) * CANDIDATE_INTERVAL_MS,
                    to: asOf,
                  },
                },
                api,
                extraOptions,
              ),
              kucoinPublicBaseQuery(
                {
                  url: kucoinPath("spot", "/api/ua/v2/market/open-interest"),
                  params: {
                    symbol: contract.symbol,
                    interval: "15min",
                    pageSize: 10,
                    startAt: asOf - 9 * CANDIDATE_INTERVAL_MS,
                    endAt: asOf,
                  },
                },
                api,
                extraOptions,
              ),
            ]);

            const candleResponse = candles.data as
              { code: string; data?: CandidateCandle[] } | undefined;

            const interestResponse = interest.data as
              { code: string; data?: OpenInterestPoint[] } | undefined;

            if (
              candleResponse?.code === "200000" &&
              Array.isArray(candleResponse.data)
            ) {
              const ranking = relativeTurnover(
                contract.symbol,
                candleResponse.data,
                asOf,
              );

              if (ranking) result.turnover.push(ranking);
            } else {
              result.turnoverFailures += 1;
            }
            if (
              interestResponse?.code === "200000" &&
              Array.isArray(interestResponse.data)
            ) {
              const ranking = openInterestAcceleration(
                contract,
                interestResponse.data,
                asOf,
              );

              if (ranking) result.openInterest.push(ranking);
            } else {
              result.openInterestFailures += 1;
            }
            // Stop a rate-limited scan instead of repeatedly hitting the same pool.
            if (
              [candles, interest].some(
                (response) =>
                  response.error?.status === 429 ||
                  (response.data as { code?: string })?.code === "429000",
              )
            ) {
              result.rateLimited = true;
              break;
            }
            // One pair at a time; OI weight 10 + klines weight 3, at most 43/s.
            // Aborting a scan also clears its pending pacing timer.
            await new Promise<void>((resolve) => {
              const finish = () => {
                clearTimeout(timer);
                api.signal.removeEventListener("abort", finish);
                resolve();
              };

              const timer = setTimeout(finish, 300);

              api.signal.addEventListener("abort", finish, { once: true });
            });
          }
          return { data: result };
        };

        try {
          const scanned = await withScanLock(scan, api.signal);

          if ("data" in scanned) storeScan(scanned.data);
          return scanned;
        } catch {
          // The tab closed or navigated away while it waited for the lock.
          return { error: { status: "CUSTOM_ERROR", error: "Scan cancelled" } };
        }
      },
    }),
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
              type: "15min",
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
  useCandidateRankingsQuery,
  useFuturesLiquidityQuery,
  useBtcCloseSeriesQuery,
  useBtcWeekCloseSeriesQuery,
  useFuturesRankingsQuery,
  useFuturesContractQuery,
  useFuturesTradesQuery,
} = kucoinApiSlice;
