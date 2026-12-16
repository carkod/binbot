import { useEffect, useState } from "react";
import {
  CANDIDATE_INTERVAL_MS,
  candidateWindow,
} from "../../features/candidateRankings";

/** Wait after each boundary so KuCoin has published the candle that closed. */
export const CANDIDATE_SCAN_DELAY_MS = 20_000;

/** The 15-minute window to scan. It changes once per window, so a scan runs
 * once per window instead of on every poll. */
export function useCandidateWindow() {
  const [asOf, setAsOf] = useState(() =>
    candidateWindow(Date.now() - CANDIDATE_SCAN_DELAY_MS),
  );

  useEffect(() => {
    const timer = setTimeout(
      () => setAsOf(candidateWindow(Date.now() - CANDIDATE_SCAN_DELAY_MS)),
      asOf + CANDIDATE_INTERVAL_MS + CANDIDATE_SCAN_DELAY_MS - Date.now(),
    );

    return () => clearTimeout(timer);
  }, [asOf]);

  return asOf;
}
