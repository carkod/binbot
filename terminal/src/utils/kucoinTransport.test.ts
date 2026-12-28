import { vi } from "vitest";
import { kucoinFetch, kucoinPath, setKucoinTransport } from "./kucoinTransport";

describe("KuCoin transport", () => {
  afterEach(() => {
    setKucoinTransport(null);
    vi.unstubAllGlobals();
  });

  it("builds the same-origin proxy paths that nginx and Vite forward", () => {
    expect(kucoinPath("futures", "/api/v1/kline/query")).toBe(
      "/kucoin-futures/api/v1/kline/query",
    );

    expect(kucoinPath("spot", "/api/ua/v2/market/open-interest")).toBe(
      "/kucoin/api/ua/v2/market/open-interest",
    );
  });

  it("sends through the server proxy by default, using the current global fetch", async () => {
    const first = vi.fn(async () => new Response("first"));

    vi.stubGlobal("fetch", first);
    await kucoinFetch("/kucoin/api/v1/market/candles");

    const second = vi.fn(async () => new Response("second"));

    vi.stubGlobal("fetch", second);
    await kucoinFetch("/kucoin/api/v1/market/candles", { method: "GET" });

    expect(first).toHaveBeenCalledWith(
      "/kucoin/api/v1/market/candles",
      undefined,
    );

    expect(second).toHaveBeenCalledWith("/kucoin/api/v1/market/candles", {
      method: "GET",
    });
  });

  it("sends through a replacement transport until the proxy is restored", async () => {
    const global = vi.fn(async () => new Response("proxy"));

    const device = vi.fn(async () => new Response("device"));

    vi.stubGlobal("fetch", global);
    setKucoinTransport(device);

    await expect(
      kucoinFetch("/kucoin-futures/api/v1/contracts/active").then((response) =>
        response.text(),
      ),
    ).resolves.toBe("device");

    expect(global).not.toHaveBeenCalled();

    setKucoinTransport(null);

    await expect(
      kucoinFetch("/kucoin-futures/api/v1/contracts/active").then((response) =>
        response.text(),
      ),
    ).resolves.toBe("proxy");
  });
});
