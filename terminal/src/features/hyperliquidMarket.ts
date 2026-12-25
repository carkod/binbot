import { type CandleClose } from "../utils/riskBeta";
import {
  analyzeKucoinOrderBook,
  DEPTH_BAND_RATIO,
  liquidityLabel,
  type ObiSnapshot,
} from "./kucoinLiquidity";
import { TRADES_WINDOW_MS, type KucoinMarketTrade } from "./kucoinTrades";

/**
 * Hyperliquid public market data. Hyperliquid allows browser requests from any
 * origin, so these calls use the viewer's connection and need no proxy.
 * Markets go by Hyperliquid's own names: `BTC`, `kPEPE`, `xyz:TSLA`.
 */
const REST_URL = "https://api.hyperliquid.xyz/info";

const WS_URL = "wss://api.hyperliquid.xyz/ws";

/** Hyperliquid closes a connection after 60 seconds without a message. */
const PING_INTERVAL_MS = 50_000;

const RECONNECT_DELAY_MS = 3_000;

/** The perp DEXs that binbot lists: the main one and the xyz HIP-3 one. */
const PERP_DEXS = ["", "xyz"];

/** `l2Book` returns at most this many levels a side. */
const BOOK_LEVELS = 20;

interface HyperliquidBook {
  time: number;
  levels: { px: string; sz: string }[][];
}

export interface HyperliquidTrade {
  coin: string;
  side: "A" | "B";
  px: string;
  sz: string;
  time: number;
  tid: number;
}

async function info<T>(
  body: Record<string, unknown>,
  signal?: AbortSignal,
): Promise<T> {
  const response = await fetch(REST_URL, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });

  if (!response.ok)
    throw new Error(`Hyperliquid request failed: ${response.status}`);
  return response.json() as Promise<T>;
}

/** All levels of a side, or levels that reach past the depth band. */
function coversDepthBand({ levels: [bids, asks] }: HyperliquidBook) {
  const midpoint = (Number(bids[0]?.px) + Number(asks[0]?.px)) / 2;

  return (
    (bids.length < BOOK_LEVELS ||
      Number(bids.at(-1)?.px) <= midpoint * (1 - DEPTH_BAND_RATIO)) &&
    (asks.length < BOOK_LEVELS ||
      Number(asks.at(-1)?.px) >= midpoint * (1 + DEPTH_BAND_RATIO))
  );
}

/**
 * Spread from the exact book, and depth from the finest book whose 20 levels
 * reach the whole depth band. On BTC the exact levels cover only a few dollars.
 */
export async function hyperliquidLiquidity(coin: string): Promise<ObiSnapshot> {
  const books = await Promise.all(
    [undefined, 4, 3].map((nSigFigs) =>
      info<HyperliquidBook>({ type: "l2Book", coin, nSigFigs }),
    ),
  );

  const [exact, depth] = [
    books[0],
    books.find(coversDepthBand) ?? books[2],
  ].map(({ time, levels }) => {
    const [bids, asks] = levels.map((side) =>
      side.map(({ px, sz }): [string, string] => [px, sz]),
    );

    return analyzeKucoinOrderBook({ symbol: coin, ts: time, bids, asks }, 1);
  });

  return {
    ...depth,
    spreadRatio: exact.spreadRatio,
    liquidity: liquidityLabel(
      exact.spreadRatio,
      depth.bidDepth,
      depth.askDepth,
    ),
    timestamp: books[0].time,
    multiplier: 1,
  };
}

export async function hyperliquidCandles(
  coin: string,
  start: number,
  end: number,
  signal?: AbortSignal,
): Promise<CandleClose[]> {
  const rows = await info<{ t: number; c: string }[]>(
    {
      type: "candleSnapshot",
      req: { coin, interval: "15m", startTime: start, endTime: end },
    },
    signal,
  );

  return rows.map(({ t, c }) => ({ timestamp: t, close: Number(c) }));
}

/** 24h change of every live market, biggest gain first. */
export async function hyperliquidRankings() {
  const dexes = await Promise.all(
    PERP_DEXS.map((dex) =>
      info<
        [
          { universe: { name: string; isDelisted?: boolean }[] },
          { markPx: string | null; prevDayPx: string }[],
        ]
      >({ type: "metaAndAssetCtxs", dex }),
    ),
  );

  return dexes
    .flatMap(([{ universe }, contexts]) =>
      universe.map(({ name, isDelisted }, i) => ({
        symbol: name,
        change: isDelisted
          ? NaN
          : (Number(contexts[i].markPx) / Number(contexts[i].prevDayPx) - 1) *
            100,
      })),
    )
    .filter(({ change }) => Number.isFinite(change))
    .sort((a, b) => b.change - a.change)
    .map(({ symbol, change }) => ({
      symbol,
      priceChangePercent: String(change),
    }));
}

/** Add new trades and drop those older than the tape window. */
export function mergeHyperliquidTrades(
  current: KucoinMarketTrade[],
  received: HyperliquidTrade[],
  now: number,
): KucoinMarketTrade[] {
  const trades = new Map(current.map((trade) => [trade.tradeId, trade]));

  received.forEach(({ tid, side, px, sz, time }) =>
    trades.set(String(tid), {
      tradeId: String(tid),
      // The side is the taker's: B bought, A sold.
      side: side === "B" ? "buy" : "sell",
      price: Number(px),
      size: Number(sz),
      timestamp: time,
    }),
  );
  return [...trades.values()].filter(
    ({ timestamp }) => timestamp >= now - TRADES_WINDOW_MS,
  );
}

/**
 * Live trades of one market. The first message holds the latest 30; REST
 * returns only 10. Reconnects until the returned function is called.
 */
export function streamHyperliquidTrades(
  coin: string,
  onTrades: (trades: HyperliquidTrade[]) => void,
): () => void {
  let socket: WebSocket;

  let retry: ReturnType<typeof setTimeout>;

  let stopped = false;

  const connect = () => {
    socket = new WebSocket(WS_URL);
    socket.onopen = () =>
      socket.send(
        JSON.stringify({
          method: "subscribe",
          subscription: { type: "trades", coin },
        }),
      );
    socket.onmessage = ({ data }) => {
      const message = JSON.parse(data as string);

      if (message.channel === "trades") onTrades(message.data);
    };
    socket.onclose = () => {
      if (!stopped) retry = setTimeout(connect, RECONNECT_DELAY_MS);
    };
  };

  const ping = setInterval(() => {
    if (socket.readyState === WebSocket.OPEN)
      socket.send(JSON.stringify({ method: "ping" }));
  }, PING_INTERVAL_MS);

  connect();
  return () => {
    stopped = true;
    clearInterval(ping);
    clearTimeout(retry);
    socket.close();
  };
}
