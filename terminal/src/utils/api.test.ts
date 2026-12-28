import { vi } from "vitest";
import { toast } from "react-toastify";
import {
  binbotBaseQuery,
  buildBackUrl,
  getApiErrorMessage,
  readApiResponse,
} from "./api";

describe("readApiResponse", () => {
  afterEach(() => vi.restoreAllMocks());

  it("returns data and reports application errors", () => {
    const errorToast = vi.spyOn(toast, "error").mockReturnValue("error");

    expect(
      readApiResponse(
        { data: null, error: 1, message: "Order rejected" },
        true,
      ),
    ).toBeNull();

    expect(errorToast).toHaveBeenCalledWith(
      "Order rejected",
      expect.any(Object),
    );
  });

  it("reports successful mutations while preserving falsy data", () => {
    const successToast = vi.spyOn(toast, "success").mockReturnValue("success");

    expect(readApiResponse({ data: 0, error: 0, message: "Saved" }, true)).toBe(
      0,
    );

    expect(successToast).toHaveBeenCalledWith("Saved", expect.any(Object));
  });
});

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

describe("buildBackUrl", () => {
  it("uses the same-origin API path for the staging hostname on the terminal port", () => {
    expect(
      buildBackUrl({
        hostname: "staging-binbot",
        port: "8007",
        protocol: "http:",
      }),
    ).toBe("/api");
  });

  it("uses the same-origin API path for a staging machine hostname on port 80", () => {
    expect(
      buildBackUrl({
        hostname: "staging-binbot",
        port: "",
        protocol: "http:",
      }),
    ).toBe("/api");
  });

  it("uses port 8008 for non-staging machine hostnames on the terminal port", () => {
    expect(
      buildBackUrl({
        hostname: "desktop-mkotse4",
        port: "8007",
        protocol: "http:",
      }),
    ).toBe("http://desktop-mkotse4:8008");
  });

  it("uses port 8008 for localhost", () => {
    expect(
      buildBackUrl({
        hostname: "localhost",
        port: "5173",
        protocol: "http:",
      }),
    ).toBe("http://localhost:8008");
  });

  it("uses port 8008 for loopback IP hosts", () => {
    expect(
      buildBackUrl({
        hostname: "127.0.0.1",
        port: "5173",
        protocol: "http:",
      }),
    ).toBe("http://127.0.0.1:8008");
  });

  it("uses the API subdomain for a deployed domain", () => {
    expect(
      buildBackUrl({
        hostname: "binbot.in",
        port: "",
        protocol: "https:",
      }),
    ).toBe("https://api.binbot.in");
  });
});

describe("getApiErrorMessage", () => {
  it("reads KuCoin messages from HTTP errors and query application errors", () => {
    expect(
      getApiErrorMessage({ status: 400, data: { msg: "Symbol not found" } }),
    ).toBe("Symbol not found");

    expect(
      getApiErrorMessage({ status: "CUSTOM_ERROR", error: "Symbol not found" }),
    ).toBe("Symbol not found");
  });

  it("reads FastAPI detail messages from RTK query errors", () => {
    expect(
      getApiErrorMessage(
        {
          error: {
            status: 405,
            data: { detail: "Method Not Allowed" },
          },
        },
        "Login failed",
      ),
    ).toBe("Method Not Allowed");
  });

  it("falls back to a status-qualified message when no payload message exists", () => {
    expect(
      getApiErrorMessage(
        {
          error: {
            status: 405,
            data: {},
          },
        },
        "Login failed",
      ),
    ).toBe("Login failed (405)");
  });
});

describe("binbotBaseQuery", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    window.localStorage.clear();
    window.history.pushState({}, "", "/");
  });

  it("removes an expired token when the API returns unauthorized", async () => {
    window.history.pushState({}, "", "/login");
    window.localStorage.setItem("binbot-token", JSON.stringify("expired"));
    vi.stubGlobal("Request", MockRequest);

    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        return new Response(
          JSON.stringify({ detail: "Credentials are invalid" }),
          {
            status: 401,
            statusText: "Unauthorized",
            headers: { "content-type": "application/json" },
          },
        );
      }),
    );

    await binbotBaseQuery("/users", {}, {});

    expect(window.localStorage.getItem("binbot-token")).toBeNull();
  });
});
