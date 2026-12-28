import { vi } from "vitest";
import { makeStore } from "../../app/store";
import { singleBot } from "./botInitialState";
import { botsApiSlice } from "./botsApiSlice";

class MockRequest {
  url: string;
  init?: RequestInit;

  constructor(input: RequestInfo | URL, init?: RequestInit) {
    this.url = String(input);
    this.init = init;
  }

  clone() {
    return this;
  }
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("returns the edited bot from the API data field so Deal can activate it", async () => {
  const bot = { ...singleBot, id: "bot-1" };

  vi.stubGlobal("Request", MockRequest);

  const fetchMock = vi.fn(
    async () =>
      new Response(
        JSON.stringify({
          message: "Successfully edited bot.",
          error: 0,
          data: bot,
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
  );

  vi.stubGlobal("fetch", fetchMock);

  const result = await makeStore().dispatch(
    botsApiSlice.endpoints.editBot.initiate({ id: bot.id, body: bot }),
  );

  expect(result.data).toEqual({ bot });
  expect(fetchMock).toHaveBeenCalledOnce();
});

const respondWith = (body: object) => {
  vi.stubGlobal("Request", MockRequest);

  const fetchMock = vi.fn(
    async () =>
      new Response(JSON.stringify(body), {
        status: 200,
        headers: { "content-type": "application/json" },
      }),
  );

  vi.stubGlobal("fetch", fetchMock);

  return fetchMock;
};

it("activates with a plain POST and returns the activated bot", async () => {
  const bot = { ...singleBot, id: "bot-1" };

  const fetchMock = respondWith({
    message: "Successfully activated bot.",
    error: 0,
    data: bot,
  });

  const result = await makeStore().dispatch(
    botsApiSlice.endpoints.activateBot.initiate(bot.id),
  );

  expect(result.data).toEqual({ bot });
  expect(fetchMock).toHaveBeenCalledOnce();

  const [request] = fetchMock.mock.calls[0] as unknown as [MockRequest];

  expect(request.url).toContain("/bot-1");
  expect(request.init?.method).toBe("POST");
});

it("rejects an activation the API reports as failed", async () => {
  respondWith({
    message: "Not an active symbol",
    error: 1,
    data: { ...singleBot, id: "bot-1" },
  });

  const result = await makeStore().dispatch(
    botsApiSlice.endpoints.activateBot.initiate("bot-1"),
  );

  expect(result.data).toBeUndefined();

  expect(result.error).toMatchObject({
    status: "CUSTOM_ERROR",
    error: "Not an active symbol",
  });
});

it("closes with a plain POST and rejects a failed close", async () => {
  respondWith({ message: "Close failed", error: 1, data: singleBot });

  const result = await makeStore().dispatch(
    botsApiSlice.endpoints.deactivateBot.initiate("bot-1"),
  );

  expect(result.error).toMatchObject({ error: "Close failed" });
});
