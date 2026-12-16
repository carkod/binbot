import {
  describe as describeBlock,
  expect as expectValue,
  it as testCase,
} from "vitest";
import { vi } from "vitest";
import { configureStore } from "@reduxjs/toolkit";
import {
  CANDIDATE_SCAN_LOCK,
  readStoredScan,
  storeScan,
} from "./candidateRankings";
import { kucoinApiSlice, transformBtcCloseSeries } from "./kucoinApiSlice";
import { setKucoinTransport } from "../utils/kucoinTransport";

describeBlock("transformBtcCloseSeries", () => {
  testCase(
    "timestamps KuCoin closes at the end of each 15-minute candle",
    () => {
      const result = transformBtcCloseSeries({
        code: "200000",
        data: [
          [1710000900000, 101, 103, 100, 102.5, 10, 1025],
          [1710000000000, "100", "102", "99", "101.5", "12", "1218"],
        ],
      });

      expectValue(result).toEqual({
        symbol: "XBTUSDTM",
        interval: "15m",
        timestamp: [
          new Date(1710000900000).toISOString(),
          new Date(1710001800000).toISOString(),
        ],
        high: [102, 103],
        low: [99, 100],
        close: [101.5, 102.5],
      });
    },
  );
});

class MockRequest {
  url: string;

  constructor(input: RequestInfo | URL) {
    this.url = String(input);
  }

  clone() {
    return this;
  }
}

describeBlock("futuresLiquidity query", () => {
  const bookResponse = {
    code: "200000",
    data: {
      symbol: "KGENUSDTM",
      ts: 1_790_000_000_000_000_000,
      bids: [[99.96, 200]],
      asks: [[100.04, 200]],
    },
  };

  const contractResponse = {
    code: "200000",
    data: {
      symbol: "KGENUSDTM",
      multiplier: 0.001,
      quoteCurrency: "USDT",
      isInverse: false,
    },
  };

  afterEach(() => vi.unstubAllGlobals());

  const runQuery = async (
    book: unknown = bookResponse,
    contract: unknown = contractResponse,
    bookStatus = 200,
  ) => {
    vi.stubGlobal("Request", MockRequest);

    const fetchMock = vi.fn(async (request: MockRequest) => {
      const isBook = request.url.includes("/level2/depth100");

      return new Response(JSON.stringify(isBook ? book : contract), {
        status: isBook ? bookStatus : 200,
        headers: { "content-type": "application/json" },
      });
    });

    vi.stubGlobal("fetch", fetchMock);

    const store = configureStore({
      reducer: { [kucoinApiSlice.reducerPath]: kucoinApiSlice.reducer },
      middleware: (getDefaultMiddleware) =>
        getDefaultMiddleware().concat(kucoinApiSlice.middleware),
    });

    const result = await store.dispatch(
      kucoinApiSlice.endpoints.futuresLiquidity.initiate("KGENUSDTM"),
    );

    store.dispatch(kucoinApiSlice.util.resetApiState());
    return { result, fetchMock };
  };

  testCase(
    "uses the existing proxy and exchange multiplier to value the book",
    async () => {
      const { result, fetchMock } = await runQuery();

      expectValue(result.data).toMatchObject({
        liquidity: "Low liquidity",
        obi: expectValue.any(Number),
        timestamp: 1_790_000_000_000,
      });
      expectValue(result.data?.spreadRatio).toBeCloseTo(0.0008);
      expectValue(result.data?.bidDepth).toBeCloseTo(19.992);
      expectValue(result.data?.askDepth).toBeCloseTo(20.008);
      expectValue(fetchMock.mock.calls.map(([request]) => request.url)).toEqual(
        [
          "/kucoin-futures/api/v1/level2/depth100?symbol=KGENUSDTM",
          "/kucoin-futures/api/v1/contracts/KGENUSDTM",
        ],
      );
    },
  );

  testCase(
    "sends every request through the KuCoin transport, not the global fetch",
    async () => {
      vi.stubGlobal("Request", MockRequest);

      const globalFetch = vi.fn();

      vi.stubGlobal("fetch", globalFetch);

      const transport = vi.fn(async (request: MockRequest) => {
        const isBook = request.url.includes("/level2/depth100");

        return new Response(
          JSON.stringify(isBook ? bookResponse : contractResponse),
          { headers: { "content-type": "application/json" } },
        );
      });

      setKucoinTransport(transport as unknown as typeof fetch);

      const store = configureStore({
        reducer: { [kucoinApiSlice.reducerPath]: kucoinApiSlice.reducer },
        middleware: (getDefaultMiddleware) =>
          getDefaultMiddleware().concat(kucoinApiSlice.middleware),
      });

      try {
        await store.dispatch(
          kucoinApiSlice.endpoints.futuresLiquidity.initiate("KGENUSDTM"),
        );
      } finally {
        setKucoinTransport(null);
        store.dispatch(kucoinApiSlice.util.resetApiState());
      }

      expectValue(transport.mock.calls.map(([request]) => request.url)).toEqual(
        [
          "/kucoin-futures/api/v1/level2/depth100?symbol=KGENUSDTM",
          "/kucoin-futures/api/v1/contracts/KGENUSDTM",
        ],
      );
      expectValue(globalFetch).not.toHaveBeenCalled();
    },
  );

  testCase(
    "rejects KuCoin application errors returned with HTTP success",
    async () => {
      const { result } = await runQuery({
        code: "400100",
        msg: "Symbol not found",
      });

      expectValue(result.error).toMatchObject({ status: "CUSTOM_ERROR" });
      expectValue(result.error).toMatchObject({ error: "Symbol not found" });
      expectValue(result.data).toBeUndefined();
    },
  );

  testCase(
    "preserves the HTTP 40X status and exchange message for the UI",
    async () => {
      const { result } = await runQuery(
        { code: "400100", msg: "Symbol not found" },
        contractResponse,
        400,
      );

      expectValue(result.error).toMatchObject({
        status: 400,
        data: { msg: "Symbol not found" },
      });
    },
  );

  testCase(
    "preserves HTTP failures instead of labeling liquidity",
    async () => {
      const { result } = await runQuery(
        { message: "Rate limited" },
        contractResponse,
        429,
      );

      expectValue(result.error).toMatchObject({ status: 429 });
      expectValue(result.data).toBeUndefined();
    },
  );

  testCase.each([
    { ...contractResponse, data: { ...contractResponse.data, multiplier: 0 } },
    {
      ...contractResponse,
      data: { ...contractResponse.data, isInverse: true },
    },
    {
      ...contractResponse,
      data: { ...contractResponse.data, symbol: "XBTUSDTM" },
    },
    {
      ...contractResponse,
      data: { ...contractResponse.data, quoteCurrency: "BTC" },
    },
  ])("rejects invalid or mismatched contract metadata", async (contract) => {
    const { result } = await runQuery(bookResponse, contract);

    expectValue(result.error).toMatchObject({ status: "CUSTOM_ERROR" });
    expectValue(result.data).toBeUndefined();
  });
});

describeBlock("btcWeekCloseSeries query", () => {
  const CANDLE_S = 15 * 60;

  const NOW_S = 1_800_000_000 - (1_800_000_000 % CANDLE_S);

  // KuCoin spot rows, newest first: [open time (s), open, close, high, low, ...].
  const spotCandles = (count: number) =>
    Array.from({ length: count }, (_, index) => {
      const open = NOW_S - index * CANDLE_S;

      return [String(open), "100", String(open), "200", "50", "1", "100"];
    });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  const runQuery = async (response: unknown) => {
    vi.spyOn(Date, "now").mockReturnValue(NOW_S * 1000 + 30_000);
    vi.stubGlobal("Request", MockRequest);

    const fetchMock = vi.fn(
      async () =>
        new Response(JSON.stringify(response), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
    );

    vi.stubGlobal("fetch", fetchMock);

    const store = configureStore({
      reducer: { [kucoinApiSlice.reducerPath]: kucoinApiSlice.reducer },
      middleware: (getDefaultMiddleware) =>
        getDefaultMiddleware().concat(kucoinApiSlice.middleware),
    });

    const result = await store.dispatch(
      kucoinApiSlice.endpoints.btcWeekCloseSeries.initiate(),
    );

    store.dispatch(kucoinApiSlice.util.resetApiState());
    return { result, fetchMock };
  };

  testCase(
    "loads the 7 days of the gainers vs losers chart from BTC spot in one request",
    async () => {
      const { result, fetchMock } = await runQuery({
        code: "200000",
        data: spotCandles(673),
      });

      expectValue(fetchMock).toHaveBeenCalledTimes(1);

      const url = new URL(
        (fetchMock.mock.calls[0] as unknown as [MockRequest])[0].url,
        "http://localhost",
      );

      expectValue(url.pathname).toBe("/kucoin/api/v1/market/candles");
      expectValue(Object.fromEntries(url.searchParams)).toEqual({
        symbol: "BTC-USDT",
        type: "15min",
        startAt: String(NOW_S + 30 - 672 * CANDLE_S),
        endAt: String(NOW_S + 30),
      });

      const timestamps = result.data?.timestamp ?? [];

      expectValue(result.data?.symbol).toBe("BTC-USDT");
      expectValue(timestamps).toHaveLength(672);
      expectValue(timestamps.at(-1)).toBe(
        new Date((NOW_S + CANDLE_S) * 1000).toISOString(),
      );
      expectValue(timestamps[0]).toBe(
        new Date((NOW_S - 670 * CANDLE_S) * 1000).toISOString(),
      );
    },
  );

  testCase(
    "reads spot columns as open, close, high, low, unlike futures",
    async () => {
      const { result } = await runQuery({
        code: "200000",
        data: [[String(NOW_S), "1", "2", "3", "0.5", "9", "18"]],
      });

      expectValue(result.data).toMatchObject({
        close: [2],
        high: [3],
        low: [0.5],
      });
    },
  );

  testCase("fails on a KuCoin application error", async () => {
    const { result } = await runQuery({
      code: "400100",
      msg: "Too many requests",
    });

    expectValue(result.error).toMatchObject({
      status: "CUSTOM_ERROR",
      error: "Too many requests",
    });
    expectValue(result.data).toBeUndefined();
  });
});

describeBlock("candidateRankings query", () => {
  const asOf = 1_800_000_000_000;

  const interval = 900_000;

  const contract = {
    symbol: "XBTUSDTM",
    status: "Open",
    quoteCurrency: "USDT",
    settleCurrency: "USDT",
    isInverse: false,
    expireDate: null,
    turnoverOf24h: 10000,
    fundingFeeRate: 0.0001,
  };

  beforeEach(() => localStorage.clear());

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    localStorage.clear();
  });

  async function runScan(
    options: {
      interestStatus?: number;
      candlesCode?: string;
      contractsCode?: string;
    } = {},
  ) {
    vi.spyOn(Date, "now").mockReturnValue(asOf + 30_000);
    vi.stubGlobal("Request", MockRequest);

    const fetchMock = vi.fn(async (request: MockRequest) => {
      const active = request.url.includes("/contracts/active");

      const interest = request.url.includes("/open-interest");

      const response = active
        ? {
            code: options.contractsCode ?? "200000",
            data: [
              contract,
              { ...contract, symbol: "ETHUSDTM", turnoverOf24h: 1000 },
            ],
          }
        : interest
          ? {
              code: "200000",
              data: Array.from({ length: 10 }, (_, i) => ({
                ts: asOf - i * interval,
                openInterest: String(100 - i),
              })),
            }
          : {
              code: options.candlesCode ?? "200000",
              data: Array.from({ length: 98 }, (_, i) => [
                asOf - (97 - i) * interval,
                100,
                110,
                90,
                101,
                10000,
                i === 96 ? 200 : 100,
              ]),
            };

      return new Response(JSON.stringify(response), {
        status: interest ? (options.interestStatus ?? 200) : 200,
        headers: { "content-type": "application/json" },
      });
    });

    vi.stubGlobal("fetch", fetchMock);

    const store = configureStore({
      reducer: { [kucoinApiSlice.reducerPath]: kucoinApiSlice.reducer },
      middleware: (getDefaultMiddleware) =>
        getDefaultMiddleware().concat(kucoinApiSlice.middleware),
    });

    const result = await store.dispatch(
      kucoinApiSlice.endpoints.candidateRankings.initiate({
        symbols: ["XBTUSDTM", "ETHUSDTM"],
        asOf,
      }),
    );

    store.dispatch(kucoinApiSlice.util.resetApiState());
    return { result, fetchMock };
  }

  testCase(
    "scans all eligible contracts through existing proxies with bounded, aligned windows",
    async () => {
      const { result, fetchMock } = await runScan();

      expectValue(result.data).toMatchObject({
        asOf,
        eligible: 2,
        turnoverFailures: 0,
        openInterestFailures: 0,
        rateLimited: false,
      });
      expectValue(result.data.turnover).toHaveLength(2);
      expectValue(result.data.turnover[0].relativeTurnover).toBe(2);
      expectValue(result.data.openInterest).toHaveLength(2);

      const urls = fetchMock.mock.calls.map(
        ([request]) => new URL(request.url, "http://localhost"),
      );

      expectValue(urls.map((url) => url.pathname)).toEqual([
        "/kucoin-futures/api/v1/contracts/active",
        "/kucoin-futures/api/v1/kline/query",
        "/kucoin/api/ua/v2/market/open-interest",
        "/kucoin-futures/api/v1/kline/query",
        "/kucoin/api/ua/v2/market/open-interest",
      ]);
      expectValue(Object.fromEntries(urls[1].searchParams)).toEqual({
        symbol: "XBTUSDTM",
        granularity: "15",
        from: String(asOf - 97 * interval),
        to: String(asOf),
      });
      expectValue(Object.fromEntries(urls[2].searchParams)).toEqual({
        symbol: "XBTUSDTM",
        interval: "15min",
        pageSize: "10",
        startAt: String(asOf - 9 * interval),
        endAt: String(asOf),
      });
    },
  );

  testCase(
    "preserves OI coverage when candle requests fail with HTTP success",
    async () => {
      const { result } = await runScan({ candlesCode: "400100" });

      expectValue(result.data).toMatchObject({
        turnover: [],
        turnoverFailures: 2,
        openInterestFailures: 0,
      });
      expectValue(result.data.openInterest).toHaveLength(2);
    },
  );

  testCase(
    "stops on rate limits and reports partial coverage instead of flooding remaining symbols",
    async () => {
      const { result, fetchMock } = await runScan({ interestStatus: 429 });

      expectValue(fetchMock).toHaveBeenCalledTimes(3);
      expectValue(result.data).toMatchObject({
        eligible: 2,
        rateLimited: true,
        openInterestFailures: 1,
        openInterest: [],
      });
      expectValue(result.data.turnover).toHaveLength(1);
    },
  );

  testCase(
    "reports a failed contracts feed instead of presenting an empty eligible universe",
    async () => {
      const { result, fetchMock } = await runScan({ contractsCode: "400100" });

      expectValue(fetchMock).toHaveBeenCalledTimes(1);
      expectValue(result.error).toMatchObject({ status: "CUSTOM_ERROR" });
      expectValue(result.data).toBeUndefined();
    },
  );

  const storedScan = {
    asOf,
    eligible: 1,
    turnover: [],
    openInterest: [],
    turnoverFailures: 0,
    openInterestFailures: 0,
    rateLimited: false,
  };

  testCase(
    "reuses this window's stored scan without any KuCoin request",
    async () => {
      storeScan(storedScan);

      const { result, fetchMock } = await runScan();

      expectValue(fetchMock).not.toHaveBeenCalled();
      expectValue(result.data).toEqual(storedScan);
    },
  );

  testCase("stores a finished scan for other tabs to reuse", async () => {
    const { result } = await runScan();

    expectValue(readStoredScan(asOf)).toEqual(result.data);
  });

  testCase(
    "a tab that waits for the scan lock reuses the scan another tab finished",
    async () => {
      const request = vi.fn(
        async (
          _name: string,
          _options: LockOptions,
          scan: () => Promise<unknown>,
        ) => {
          // The other tab finishes while this one waits.
          storeScan(storedScan);
          return scan();
        },
      );

      vi.stubGlobal("navigator", { ...navigator, locks: { request } });

      const { result, fetchMock } = await runScan();

      expectValue(request).toHaveBeenCalledWith(
        CANDIDATE_SCAN_LOCK,
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
        expect.any(Function),
      );
      expectValue(fetchMock).not.toHaveBeenCalled();
      expectValue(result.data).toEqual(storedScan);
    },
  );
});
