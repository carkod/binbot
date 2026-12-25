import type { FastestMover, FastestMoversSnapshot } from "./marketApiSlice";

export const RANK_HISTORY_KEY = "binbot:candidate-ranks:v1";

const RANK_SOURCES = ["kucoin_futures", "hyperliquid_futures"];

export const MAX_RANK_GAP_MS = 30 * 60 * 1000;

export interface RankCandidate extends FastestMover {
  rank: number;
  side: "Rising" | "Falling";
  rankClimb: number | null;
  newlyRanked: boolean;
}

export function validRankSnapshot(
  value: unknown,
): value is FastestMoversSnapshot {
  if (!value || typeof value !== "object") return false;

  const snapshot = value as FastestMoversSnapshot;

  const at = Date.parse(snapshot.recorded_at);

  const comparison = Date.parse(snapshot.comparison_at);

  return (
    RANK_SOURCES.includes(snapshot.source) &&
    Number.isFinite(at) &&
    at - comparison >= 50 * 60 * 1000 &&
    at - comparison <= 70 * 60 * 1000 &&
    [snapshot.gainers, snapshot.losers].every(
      (rows) =>
        Array.isArray(rows) &&
        rows.every(
          (row) =>
            row &&
            typeof row.symbol === "string" &&
            Number.isFinite(row.price_change_1h_percent),
        ),
    )
  );
}

/** Keep two distinct observations; polling the same snapshot is not a rank change. */
export function observeRanks(
  history: FastestMoversSnapshot[],
  snapshot: FastestMoversSnapshot,
  now: number,
) {
  const at = Date.parse(snapshot?.recorded_at);

  if (!validRankSnapshot(snapshot) || at > now || now - at > MAX_RANK_GAP_MS)
    return history;

  // Ranks on another exchange are not an earlier position in this list.
  const latest = history.findLast((row) => row.source === snapshot.source);

  if (latest && Date.parse(latest.recorded_at) >= at) return history;

  return latest && at - Date.parse(latest.recorded_at) <= MAX_RANK_GAP_MS
    ? [latest, snapshot]
    : [snapshot];
}

export function rankCandidates(
  current: FastestMoversSnapshot,
  previous: FastestMoversSnapshot | undefined,
  eligible: string[],
): RankCandidate[] {
  if (!validRankSnapshot(current)) return [];

  const gap =
    Date.parse(current.recorded_at) - Date.parse(previous?.recorded_at);

  const comparable =
    validRankSnapshot(previous) && gap > 0 && gap <= MAX_RANK_GAP_MS;

  const allowed = new Set(eligible);

  return (["gainers", "losers"] as const).flatMap((side) => {
    const oldRanks = new Map(
      (comparable ? previous[side] : []).map((row, i) => [row.symbol, i + 1]),
    );

    return current[side].slice(5, 10).flatMap((mover, i) => {
      if (!allowed.has(mover.symbol)) return [];

      const oldRank = oldRanks.get(mover.symbol);

      return [
        {
          ...mover,
          rank: i + 6,
          side: side === "gainers" ? ("Rising" as const) : ("Falling" as const),
          rankClimb: oldRank === undefined ? null : oldRank - (i + 6),
          newlyRanked: comparable && oldRank === undefined,
        },
      ];
    });
  });
}
