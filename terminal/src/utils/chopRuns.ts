export const CHOP_SHADE = "rgba(255, 193, 7, 0.22)";

const CANDLE_MS = 15 * 60 * 1000;

type ChopBar = {
  /** Candle close time. */
  timestamp: string;
  chop: boolean;
};

/** Contiguous confirmed-chop runs, spanning each bar from open to close. */
export const chopRuns = (points: ChopBar[]) => {
  const runs: { x0: string; x1: string }[] = [];

  points.forEach((point, index) => {
    if (!point.chop) {
      return;
    }

    if (index > 0 && points[index - 1].chop) {
      runs[runs.length - 1].x1 = point.timestamp;

      return;
    }

    runs.push({
      x0: new Date(
        new Date(point.timestamp).getTime() - CANDLE_MS,
      ).toISOString(),
      x1: point.timestamp,
    });
  });

  return runs;
};
