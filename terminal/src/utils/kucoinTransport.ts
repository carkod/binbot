/**
 * Every KuCoin public REST call from the terminal is built and sent here.
 *
 * KuCoin sends CORS headers only for https://www.kucoin.com, so a page on our
 * origin cannot read a direct answer. Calls therefore go to same-origin paths
 * that a proxy forwards: nginx in production (KuCoin counts the server's IP)
 * and the Vite dev server locally (KuCoin counts the developer's IP).
 *
 * One place owns the paths and the send function, so a transport that sends
 * from the viewer's device can replace the proxy without touching the callers.
 */
export type KucoinHost = "futures" | "spot";

// nginx.conf and vite.config.ts forward these prefixes to the KuCoin hosts.
const PROXY_PREFIX: Record<KucoinHost, string> = {
  futures: "/kucoin-futures", // https://api-futures.kucoin.com
  spot: "/kucoin", // https://api.kucoin.com
};

/** Same-origin path of a KuCoin API path, e.g. `/api/v1/kline/query`. */
export function kucoinPath(host: KucoinHost, path: string): string {
  return `${PROXY_PREFIX[host]}${path}`;
}

type Transport = typeof fetch;

// Looked up at call time, so a test or the page can replace the global fetch.
const proxyTransport: Transport = (input, init) => fetch(input, init);

let transport: Transport = proxyTransport;

/** Replace how KuCoin requests are sent. `null` restores the server proxy. */
export function setKucoinTransport(next: Transport | null): void {
  transport = next ?? proxyTransport;
}

/** `fetch` for KuCoin paths built with `kucoinPath`. */
export const kucoinFetch: Transport = (input, init) => transport(input, init);
