import { eligibleCandidateSymbols } from "./candidateRankings";
import type { ISymbol } from "./symbolsApiSlice";

const AS_OF = 1_800_000_000_000;

describe("candidate symbols", () => {
  it("ranks only enabled KuCoin USDT symbols whose cooldown in seconds has elapsed", () => {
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
});
