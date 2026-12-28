import type { FastestMover, FastestMoversSnapshot } from "./marketApiSlice";
import {
  MAX_RANK_GAP_MS,
  observeRanks,
  rankCandidates,
  validRankSnapshot,
} from "./rankAcceleration";

const NOW = 1_800_000_000_000;

export function moversSnapshot(at = NOW): FastestMoversSnapshot {
  const rows = (prefix: string, sign: number): FastestMover[] =>
    Array.from({ length: 10 }, (_, i) => ({
      symbol: `${prefix}${i + 1}USDTM`,
      price_change_1h_percent: sign * (10 - i),
      price_change_3h_percent: null,
      price_change_percent: 1,
      last_price: 100,
      turnover_24h: 1000,
    }));

  return {
    source: "kucoin_futures",
    recorded_at: new Date(at).toISOString(),
    comparison_at: new Date(at - 3_600_000).toISOString(),
    gainers: rows("G", 1),
    losers: rows("L", -1),
  };
}

describe("hourly mover rank continuity", () => {
  it("keeps original ranks 6–10 per side after filtering eligibility", () => {
    const snapshot = moversSnapshot();

    expect(
      rankCandidates(snapshot, undefined, ["G7USDTM", "L10USDTM"]),
    ).toMatchObject([
      { symbol: "G7USDTM", rank: 7, side: "Rising", rankClimb: null },
      { symbol: "L10USDTM", rank: 10, side: "Falling", rankClimb: null },
    ]);
  });

  it("computes a same-side climb and labels new entrants without guessing their old rank", () => {
    const previous = moversSnapshot(NOW - 300_000);

    [previous.gainers[6], previous.gainers[8]] = [
      previous.gainers[8],
      previous.gainers[6],
    ];

    previous.losers[9].symbol = "OTHERUSDTM";

    expect(
      rankCandidates(moversSnapshot(), previous, ["G7USDTM", "L10USDTM"]),
    ).toMatchObject([
      { symbol: "G7USDTM", rankClimb: 2, newlyRanked: false },
      { symbol: "L10USDTM", rankClimb: null, newlyRanked: true },
    ]);
  });

  it("polling an unchanged or older snapshot preserves the previous distinct observation", () => {
    const first = moversSnapshot(NOW - 300_000);

    const current = moversSnapshot();

    const history = observeRanks([first], current, NOW);

    expect(history).toEqual([first, current]);
    expect(observeRanks(history, { ...current }, NOW)).toBe(history);
    expect(observeRanks(history, first, NOW)).toBe(history);
  });

  it("does not compare ranks across exchanges", () => {
    const kucoin = moversSnapshot(NOW - 300_000);

    const hyperliquid = { ...moversSnapshot(), source: "hyperliquid_futures" };

    expect(observeRanks([kucoin], hyperliquid, NOW)).toEqual([hyperliquid]);
  });

  it("warms up again after a gap and rejects future, stale or invalid source snapshots", () => {
    const current = moversSnapshot();

    const old = moversSnapshot(NOW - MAX_RANK_GAP_MS - 1);

    expect(observeRanks([old], current, NOW)).toEqual([current]);
    expect(observeRanks([], moversSnapshot(NOW + 1), NOW)).toEqual([]);
    expect(observeRanks([], old, NOW)).toEqual([]);
    expect(validRankSnapshot({ ...current, gainers: [null] })).toBe(false);
    expect(validRankSnapshot({ ...current, source: "other" })).toBe(false);
    expect(rankCandidates(current, old, ["G7USDTM"])[0].rankClimb).toBeNull();
  });
});
