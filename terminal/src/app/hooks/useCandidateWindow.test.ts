import { act, renderHook } from "@testing-library/react";
import {
  afterEach as afterEachTest,
  describe as describeBlock,
  expect as expectValue,
  it as testCase,
  vi,
} from "vitest";
import { CANDIDATE_INTERVAL_MS as INTERVAL } from "../../features/candidateRankings";
import {
  CANDIDATE_SCAN_DELAY_MS as DELAY,
  useCandidateWindow,
} from "./useCandidateWindow";

const BOUNDARY = 1_800_000_000_000;

describeBlock("useCandidateWindow", () => {
  afterEachTest(() => vi.useRealTimers());

  testCase(
    "moves to the next window once, after the closed candle is published",
    () => {
      vi.useFakeTimers();
      vi.setSystemTime(BOUNDARY + DELAY);

      const { result } = renderHook(() => useCandidateWindow());

      expectValue(result.current).toBe(BOUNDARY);
      act(() => vi.advanceTimersByTime(INTERVAL - 1));
      expectValue(result.current).toBe(BOUNDARY);
      act(() => vi.advanceTimersByTime(1));
      expectValue(result.current).toBe(BOUNDARY + INTERVAL);
    },
  );
});
