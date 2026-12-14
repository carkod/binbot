import { useEffect, useState } from "react";
import type { FastestMoversSnapshot } from "../../features/marketApiSlice";
import {
  MAX_RANK_GAP_MS,
  observeRanks,
  RANK_HISTORY_KEY,
  validRankSnapshot,
} from "../../features/rankAcceleration";

export function useRankAcceleration(
  snapshot: FastestMoversSnapshot | undefined,
) {
  const [history, setHistory] = useState<FastestMoversSnapshot[]>(() => {
    try {
      const saved: unknown = JSON.parse(
        localStorage.getItem(RANK_HISTORY_KEY) ?? "[]",
      );

      return Array.isArray(saved)
        ? saved
            .filter(validRankSnapshot)
            .filter((row) => {
              const age = Date.now() - Date.parse(row.recorded_at);

              return age >= 0 && age <= 2 * MAX_RANK_GAP_MS;
            })
            .sort(
              (a, b) => Date.parse(a.recorded_at) - Date.parse(b.recorded_at),
            )
            .slice(-2)
        : [];
    } catch {
      return [];
    }
  });

  useEffect(() => {
    if (!snapshot) return;
    setHistory((saved) => observeRanks(saved, snapshot, Date.now()));
  }, [snapshot]);

  useEffect(() => {
    try {
      localStorage.setItem(RANK_HISTORY_KEY, JSON.stringify(history));
    } catch {
      // Private browsing or a full store still permits in-memory comparisons.
    }
  }, [history]);

  return history.find(
    (row) => Date.parse(row.recorded_at) < Date.parse(snapshot?.recorded_at),
  );
}
