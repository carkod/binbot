import {
  CANDIDATE_INTERVAL_MS as INTERVAL,
  candidateWindow,
  eligibleCandidateContracts,
  eligibleCandidateSymbols,
  openInterestAcceleration,
  readStoredScan,
  relativeTurnover,
  storeScan,
} from "./candidateRankings";
import type { CandidateCandle, CandidateContract } from "./candidateRankings";
import type { ISymbol } from "./symbolsApiSlice";

const AS_OF = 1_800_000_000_000;

export const candidateContract: CandidateContract = {
  symbol: "XBTUSDTM",
  status: "Open",
  quoteCurrency: "USDT",
  settleCurrency: "USDT",
  isInverse: false,
  expireDate: null,
  turnoverOf24h: "10000000",
  fundingFeeRate: "0.0001",
};

export const turnoverCandles = (): CandidateCandle[] =>
  Array.from({ length: 98 }, (_, index) => [
    AS_OF - (97 - index) * INTERVAL,
    "100",
    "110",
    "90",
    "102",
    "999999",
    index === 96 ? "300" : index === 97 ? "9999999" : "100",
  ]);

export const interestPoints = () =>
  Array.from({ length: 10 }, (_, index) => ({
    ts: AS_OF - index * INTERVAL,
    openInterest: String(
      [121, 110, 100, 100, 100, 100, 100, 100, 100, 100][index],
    ),
  }));

describe("candidate market calculations", () => {
  it("compares completed quote turnover with the preceding 24h and ignores the forming candle", () => {
    expect(
      relativeTurnover("XBTUSDTM", turnoverCandles().reverse(), AS_OF),
    ).toEqual({
      symbol: "XBTUSDTM",
      relativeTurnover: 3,
      turnover: 300,
      baseline: 100,
      priceChange: expect.closeTo(2),
    });
  });

  it("requires contiguous, fresh turnover history and a positive baseline", () => {
    expect(relativeTurnover("X", turnoverCandles().slice(1), AS_OF)).toBeNull();
    expect(
      relativeTurnover("X", turnoverCandles().slice(0, -2), AS_OF),
    ).toBeNull();
    expect(
      relativeTurnover(
        "X",
        turnoverCandles().map(
          (row) => [...row.slice(0, 6), 0] as CandidateCandle,
        ),
        AS_OF,
      ),
    ).toBeNull();

    const invalid = turnoverCandles();

    invalid[3][6] = "invalid";
    expect(relativeTurnover("X", invalid, AS_OF)).toBeNull();
  });

  it("measures OI growth in lots and acceleration in percentage points over equal windows", () => {
    const result = openInterestAcceleration(
      candidateContract,
      interestPoints().reverse(),
      AS_OF,
    );

    expect(result).toMatchObject({
      growth15m: expect.closeTo(10),
      acceleration15m: expect.closeTo(0),
      growth1h: expect.closeTo(21),
      acceleration1h: expect.closeTo(21),
      fundingRate: 0.01,
    });
  });

  it("keeps missing, stale and zero OI baselines out of the rankings", () => {
    expect(
      openInterestAcceleration(
        candidateContract,
        interestPoints().slice(1),
        AS_OF,
      ),
    ).toBeNull();
    expect(
      openInterestAcceleration(
        candidateContract,
        interestPoints().slice(0, 8),
        AS_OF,
      ),
    ).toBeNull();
    expect(
      openInterestAcceleration(
        candidateContract,
        interestPoints().map((point) => ({ ...point, openInterest: "0" })),
        AS_OF,
      ),
    ).toBeNull();
  });

  it("scans only enabled KuCoin USDT symbols whose cooldown in seconds has elapsed", () => {
    const symbol = {
      id: "XBTUSDTM",
      active: true,
      exchange_id: "kucoin",
      quote_asset: "USDT",
      cooldown_start_ts: AS_OF - 60_001,
      cooldown: 60,
    } as ISymbol;

    expect(
      eligibleCandidateSymbols(
        [
          symbol,
          { ...symbol, id: "blacklisted", active: false },
          { ...symbol, id: "other-exchange", exchange_id: "binance" },
          { ...symbol, id: "cooling", cooldown_start_ts: AS_OF - 59_999 },
        ],
        AS_OF,
      ),
    ).toEqual(["XBTUSDTM"]);
  });

  it("excludes inverse, dated, closed and non-USDT contracts", () => {
    expect(
      eligibleCandidateContracts(
        [
          candidateContract,
          { ...candidateContract, isInverse: true },
          { ...candidateContract, expireDate: AS_OF + INTERVAL },
          { ...candidateContract, status: "Closed" },
          { ...candidateContract, settleCurrency: "USDC" },
          { ...candidateContract, symbol: "UNKNOWNUSDTM" },
        ],
        ["XBTUSDTM"],
      ),
    ).toEqual([candidateContract]);
  });

  it("shares a stored scan only within its own 15-minute window", () => {
    localStorage.clear();

    const scan = {
      asOf: candidateWindow(AS_OF + 60_000),
      eligible: 0,
      turnover: [],
      openInterest: [],
      turnoverFailures: 0,
      openInterestFailures: 0,
      rateLimited: false,
    };

    storeScan(scan);

    expect(readStoredScan(AS_OF)).toEqual(scan);
    expect(readStoredScan(AS_OF + INTERVAL)).toBeNull();
    localStorage.clear();
  });
});
