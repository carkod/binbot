import type { ISymbol } from "./symbolsApiSlice";

export const CANDIDATE_INTERVAL_MS = 15 * 60 * 1000;

export const TURNOVER_BASELINE_BARS = 96;

export type CandidateCandle = [
  number,
  number | string,
  number | string,
  number | string,
  number | string,
  number | string,
  number | string,
];

export interface CandidateContract {
  symbol: string;
  status: string;
  quoteCurrency: string;
  settleCurrency: string;
  isInverse: boolean;
  expireDate: number | null;
  turnoverOf24h: number | string;
  fundingFeeRate: number | string | null;
}

export interface OpenInterestPoint {
  ts: number;
  openInterest: string | number;
}

export interface TurnoverRanking {
  symbol: string;
  relativeTurnover: number;
  turnover: number;
  baseline: number;
  priceChange: number;
}

export interface OpenInterestRanking {
  symbol: string;
  growth15m: number;
  acceleration15m: number;
  growth1h: number;
  acceleration1h: number;
  fundingRate: number | null;
}

export interface CandidateRankings {
  asOf: number;
  eligible: number;
  turnover: TurnoverRanking[];
  openInterest: OpenInterestRanking[];
  turnoverFailures: number;
  openInterestFailures: number;
  rateLimited: boolean;
}

export function eligibleCandidateSymbols(symbols: ISymbol[], now: number) {
  return symbols
    .filter(
      (symbol) =>
        symbol.active &&
        symbol.exchange_id === "kucoin" &&
        symbol.quote_asset === "USDT" &&
        (symbol.cooldown_start_ts ?? 0) + symbol.cooldown * 1000 <= now,
    )
    .map((symbol) => symbol.id)
    .sort();
}

export function eligibleCandidateContracts(
  contracts: CandidateContract[],
  symbols: string[],
) {
  const allowed = new Set(symbols);

  return contracts
    .filter(
      (contract) =>
        allowed.has(contract.symbol) &&
        contract.status === "Open" &&
        contract.quoteCurrency === "USDT" &&
        contract.settleCurrency === "USDT" &&
        contract.isInverse === false &&
        contract.expireDate === null,
    )
    .sort((a, b) => Number(b.turnoverOf24h) - Number(a.turnoverOf24h));
}

/** Use quote turnover, never contracts/volume, and exclude the forming candle. */
export function relativeTurnover(
  symbol: string,
  candles: CandidateCandle[],
  asOf: number,
): TurnoverRanking | null {
  const byTime = new Map(candles.map((candle) => [Number(candle[0]), candle]));

  const window = Array.from({ length: TURNOVER_BASELINE_BARS + 1 }, (_, i) =>
    byTime.get(asOf - (TURNOVER_BASELINE_BARS + 1 - i) * CANDIDATE_INTERVAL_MS),
  );

  // A sparse or newly listed market has no comparable 24-hour baseline.
  if (
    window.some(
      (candle) =>
        !candle ||
        candle[6] === null ||
        !Number.isFinite(Number(candle[6])) ||
        Number(candle[6]) < 0,
    )
  ) {
    return null;
  }

  const latest = window.at(-1)!;

  const baseline =
    window.slice(0, -1).reduce((sum, candle) => sum + Number(candle[6]), 0) /
    TURNOVER_BASELINE_BARS;

  const open = Number(latest[1]);

  const close = Number(latest[4]);

  if (
    baseline <= 0 ||
    !Number.isFinite(open) ||
    open <= 0 ||
    !Number.isFinite(close) ||
    close <= 0
  ) {
    return null;
  }

  return {
    symbol,
    relativeTurnover: Number(latest[6]) / baseline,
    turnover: Number(latest[6]),
    baseline,
    priceChange: (close / open - 1) * 100,
  };
}

/** Compare equal, consecutive windows in lots; price cannot inflate OI growth. */
export function openInterestAcceleration(
  contract: CandidateContract,
  points: OpenInterestPoint[],
  asOf: number,
): OpenInterestRanking | null {
  const byTime = new Map(
    points.map((point) => [Number(point.ts), Number(point.openInterest)]),
  );

  const values = [0, 1, 2, 4, 8].map((bars) =>
    byTime.get(asOf - bars * CANDIDATE_INTERVAL_MS),
  );

  if (
    values.some(
      (value) => value === undefined || !Number.isFinite(value) || value <= 0,
    )
  ) {
    return null;
  }

  const [current, previous15m, before15m, previous1h, before1h] = values;

  const growth15m = (current / previous15m - 1) * 100;

  const growth1h = (current / previous1h - 1) * 100;

  const fundingRate =
    contract.fundingFeeRate === null
      ? null
      : Number(contract.fundingFeeRate) * 100;

  return {
    symbol: contract.symbol,
    growth15m,
    acceleration15m: growth15m - (previous15m / before15m - 1) * 100,
    growth1h,
    acceleration1h: growth1h - (previous1h / before1h - 1) * 100,
    fundingRate: Number.isFinite(fundingRate) ? fundingRate : null,
  };
}
