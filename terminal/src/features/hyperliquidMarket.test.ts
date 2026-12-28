import { SUPPORTED_EXCHANGES } from "binbot-charts";
import { vi } from "vitest";
import {
  hyperliquidLiquidity,
  hyperliquidRankings,
  mergeHyperliquidTrades,
  streamHyperliquidTrades,
} from "./hyperliquidMarket";

const NOW = 1_800_000_000_000;

const answer = (reply: (body: any) => unknown) =>
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_url: string, init: RequestInit) => ({
      ok: true,
      json: async () => reply(JSON.parse(String(init.body))),
    })),
  );

/** Twenty levels a side around 100, `step` apart, one coin each. */
const book = (step: number) => ({
  time: NOW,
  levels: [-1, 1].map((side) =>
    Array.from({ length: 20 }, (_, i) => ({
      px: String(100 + side * step * (i + 1)),
      sz: "1",
    })),
  ),
});

const trade = (tid: number, time: number, side: "A" | "B" = "B") => ({
  coin: "BTC",
  side,
  px: "100",
  sz: "2",
  time,
  tid,
});

afterEach(() => vi.unstubAllGlobals());

describe("Hyperliquid market data", () => {
  it("reads depth from the finest book that reaches the whole band", async () => {
    // The exact levels end 0.02% from the middle, far inside the 0.5% band.
    answer(({ nSigFigs }) =>
      book(nSigFigs === undefined ? 0.001 : nSigFigs === 4 ? 0.04 : 1),
    );

    const snapshot = await hyperliquidLiquidity("BTC");

    expect(snapshot.spreadRatio).toBeCloseTo(0.00002, 10);
    // Twelve bids and twelve asks of the 0.04 book sit within 0.5 of 100.
    expect(snapshot.bidDepth).toBeCloseTo(1196.88, 5);
    expect(snapshot.askDepth).toBeCloseTo(1203.12, 5);
    expect(snapshot).toMatchObject({ timestamp: NOW, multiplier: 1 });
  });

  it("ranks both DEXs and skips delisted markets", async () => {
    answer(({ dex }) =>
      dex === "xyz"
        ? [
            { universe: [{ name: "xyz:TSLA" }] },
            [{ markPx: "120", prevDayPx: "100" }],
          ]
        : [
            { universe: [{ name: "BTC" }, { name: "OLD", isDelisted: true }] },
            [
              { markPx: "110", prevDayPx: "100" },
              { markPx: "500", prevDayPx: "100" },
            ],
          ],
    );

    const rankings = await hyperliquidRankings();

    expect(rankings.map(({ symbol }) => symbol)).toEqual(["xyz:TSLA", "BTC"]);
    expect(Number(rankings[1].priceChangePercent)).toBeCloseTo(10, 10);
  });

  it("adds trades once and drops those older than five minutes", () => {
    const first = mergeHyperliquidTrades(
      [],
      [trade(1, NOW - 299_000), trade(2, NOW, "A")],
      NOW,
    );

    expect(first.map(({ side }) => side)).toEqual(["buy", "sell"]);

    const next = mergeHyperliquidTrades(
      first,
      [trade(2, NOW, "A"), trade(3, NOW + 2_000)],
      NOW + 2_000,
    );

    expect(next.map(({ tradeId }) => tradeId)).toEqual(["2", "3"]);
  });

  it("is supported by the installed chart package", () => {
    // Without this adapter the chart of a Hyperliquid bot never renders.
    expect(SUPPORTED_EXCHANGES.hyperliquid?.restApiUrl).toBe(
      "https://api.hyperliquid.xyz",
    );
  });

  it("reconnects a dropped trade stream until it is stopped", () => {
    vi.useFakeTimers();

    const sockets: any[] = [];

    class FakeSocket {
      static readonly OPEN = 1;
      readyState = 1;
      send = vi.fn();
      close = vi.fn(() => (this as any).onclose());
      constructor() {
        sockets.push(this);
      }
    }

    vi.stubGlobal("WebSocket", FakeSocket);

    const onTrades = vi.fn();

    const stop = streamHyperliquidTrades("BTC", onTrades);

    sockets[0].onopen();

    expect(JSON.parse(sockets[0].send.mock.calls[0][0])).toEqual({
      method: "subscribe",
      subscription: { type: "trades", coin: "BTC" },
    });

    sockets[0].onmessage({
      data: JSON.stringify({ channel: "trades", data: [trade(1, NOW)] }),
    });

    expect(onTrades).toHaveBeenCalledWith([trade(1, NOW)]);

    sockets[0].onclose();
    vi.advanceTimersByTime(3_000);
    expect(sockets).toHaveLength(2);

    stop();
    vi.advanceTimersByTime(60_000);
    expect(sockets).toHaveLength(2);
    vi.useRealTimers();
  });
});
