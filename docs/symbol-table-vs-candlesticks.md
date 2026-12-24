# Symbol table vs candlesticks

Binbot has two sources of symbol data. They have different jobs and must stay
separate.

| | Symbol table (API database) | Candlesticks (kline streams) |
| --- | --- | --- |
| Content | What the exchange accepts: tradeable symbols, price and quantity precision, contract multiplier, margin flag | Market data: open, high, low, close and volume per interval |
| Source | KuCoin futures active contracts (`/api/v1/contracts/active`) and the Binance, OKX and Hyperliquid catalogs | KuCoin websocket streams, one topic per symbol |
| Change rate | Rarely: listings, delistings, tick-size changes | Continuously |
| Refresh | Re-ingestion (see [Schedule](#schedule)) | Streamed |

Keep them separate because:

1. Candlesticks must stay faithful to the candlestick format; mixing in exchange
   metadata risks data corruption.
2. The data is different in nature. A candlestick changes every few seconds;
   symbol metadata changes when the exchange changes its rules.
3. Exchange metadata requests have a high rate-limit weight. Poll them on a
   schedule, not at stream frequency.

The candlestick streams take their symbol list from the symbol table (binquant
`shared/streaming/websocket_factory.py` reads `GET /symbols` and filters by
fiat). The symbol table therefore decides which candlesticks exist.

## Symbol table is the source of truth for exchange rules

Re-ingestion copies what KuCoin accepts into `symbol` (`SymbolTable`) and
`symbol_exchange` (`SymbolExchangeTable`):

| Field | Futures (`USDTM`) | Spot and margin |
| --- | --- | --- |
| `price_precision` | Decimal places of `tickSize` | Decimal places of `priceIncrement` |
| `qty_precision` | Decimal places of `lotSize`; always 0, because futures trade whole contracts | Decimal places of `baseIncrement` |
| `multiplier` | Contract `multiplier` | Not reported |
| `is_margin_trading_allowed` | Not reported | `isMarginEnabled` |
| `tick_size` | `tickSize`, exact | `priceIncrement`, exact |
| `lot_size` | `lotSize`, exact | `baseIncrement`, exact |
| `min_notional` | 0: a futures minimum order is one lot | `minFunds` or `quoteMinSize` |

A precision of 0 is valid exchange data, not a missing value.

`tick_size` and `lot_size` hold KuCoin's exact increments (nullable columns,
added by migration `b7d1e9f3a2c4`, filled by the next re-ingestion). On
2026-12-05 every increment was a power of ten (725 USDTM contracts, 823 USDT spot
pairs), so the decimal counts were exact then; a tick such as 0.05 only fits the
increment columns. Prefer the increments, and fall back to the decimal counts
for rows not yet re-ingested.

### What re-ingestion refreshes

Decision (2026-12-05): re-ingestion is the source of truth, so it refreshes
existing rows, not only new ones (`upsert_exchange_link`).

- `price_precision` and `qty_precision`: refreshed every run. KuCoin narrows tick
  sizes over time. On 2026-12-05, 106 contracts had a stored price precision one
  decimal coarser than KuCoin's tick, because earlier runs only inserted.
- `multiplier`: refreshed when the futures pass reports it.
- `is_margin_trading_allowed`: refreshed when the spot pass reports it. The
  futures pass reports `None`, so it never overwrites the spot value.
- `tick_size` and `lot_size`: refreshed every run.
- `min_notional`: refreshed every run. Futures stored a decimal count here
  (3, 4, 5, 20, 22) that grid sizing read as USDT; it is now 0.

## Listing state

Decision (2026-12-24): `SymbolTable.active` and `blacklist_reason` hold the
listing state for all exchanges, together with operator blacklists. The first
reason wins:

- A sync deactivates an active symbol that its exchange does not accept, and
  writes its reason. A symbol that is inactive with no reason gets the reason
  and stays inactive.
- A sync does not change a symbol that is already inactive with a reason. The
  reason can come from an operator or from any exchange.
- No sync reactivates a symbol. An operator reactivates it in the terminal.

Thus one exchange's reason blocks new trades on every exchange. For example, if
OKX drops a swap that KuCoin still lists, KuCoin bots cannot open new trades on
that contract until an operator reactivates it.

Migration `c7f3a9d2e5b1` removed the per-link `symbol_exchange.listing_reason`
column (added by `a4c8e2f61b9d`). It moved each link reason to its symbol with
the same rule, KuCoin reasons first.

### KuCoin futures

`sync_futures_listing` compares the stored KuCoin contracts with KuCoin's
listing:

| State on KuCoin | Action | `blacklist_reason` |
| --- | --- | --- |
| Delisting scheduled: `expireDate` is set, whatever the date | Deactivate now | `KuCoin futures delisting scheduled for YYYY-MM-DD HH:MM UTC` |
| Pre-market: raw `marketStage` is `PRE_MARKET` | Do not insert or update it. If it is already stored, deactivate it, because pre-market rules make bots fail | `KuCoin futures pre-market` |
| `status` is not `Open` (Closed, Paused, CancelOnly, BeingSettled, Settled, Init). KuCoin keeps these in the active-contracts response | Do not insert or update it. If it is already stored, deactivate it | `KuCoin futures status <status>` |
| Missing from the active-contracts list | Deactivate | `Delisted from KuCoin futures` |

KuCoin futures have no delisted flag. A delisted contract disappears from the
active list, and a scheduled delisting shows as `expireDate`. The SDK model
omits `marketStage`, so the ingest reads it from the raw payload
(`common_response.data`). The sync runs only for USDT. For other fiats the
futures suffix equals the fiat and also matches spot symbols.

### KuCoin spot

KuCoin spot pairs are not ingested, because binbot trades KuCoin futures.
Stored KuCoin spot rows stay as they are, and re-ingestion does not refresh
them. A full reset (`delete_existing=true`) also keeps them, because open
KuCoin spot and margin bots load their symbol through the KuCoin link.

### Binance, OKX and Hyperliquid

`store_catalog` refreshes the Binance, OKX and Hyperliquid links from each catalog
snapshot. Then it compares the stored symbols linked to that exchange with the
snapshot, one market at a time (spot in the configured fiat, and futures by
their settle currency: `USDTM` on OKX, `USDCM` on Hyperliquid). The parsers drop
instruments that cannot take new orders (Binance status other than `TRADING`,
OKX state other than `live` or rule type other than `normal`, Hyperliquid
markets marked delisted). Thus a stored symbol that is not in the snapshot is deactivated with
`Not trading on <Exchange> <market>`. The link and its metadata stay. A failed
fetch gives no snapshot, so nothing changes.

### Hyperliquid

`get_hyperliquid_catalog` reads public data only (`HyperliquidFuturesPublic`,
no credentials). It ingests the main DEX and the `xyz` HIP-3 DEX; on
2026-12-25 that was 177 + 141 = 318 USDC perps.

| Hyperliquid | Symbol id | `instrument_id` |
| --- | --- | --- |
| Main DEX coin | `{BASE}USDCM`, BTC as XBT: `XBTUSDCM`, `GALAUSDCM` | `BTC`, `GALA` |
| k coin (1 unit = 1000 tokens) | `1000{BASE}USDCM`: `1000PEPEUSDCM` | `kPEPE` |
| `xyz` market | `XYZ{BASE}USDCM`: `XYZTSLAUSDCM` | `xyz:TSLA` |

- An `xyz` market whose base also trades on the main DEX is skipped. A
  same-named HIP-3 market can be another asset: `STX` is Stacks on the main
  DEX, Seagate on `xyz`.
- A third party runs `xyz` (oracle prices, leverage limits, halts). New `xyz`
  symbols are created inactive with `HIP-3 market: enable manually`; an
  operator enables each one. A refresh never reactivates or deactivates them
  for that reason alone.
- Each link stores Hyperliquid's price rule (`price_significant_figures` = 5,
  `price_precision` = 6 - szDecimals; there is no fixed `tick_size` step, the
  stored one is the finest), `lot_size` = 10^-szDecimals, `multiplier` = 1,
  `min_notional` = 10 USDC and the market's `max_leverage`.
- The catalog is ingested whatever the configured fiat: Hyperliquid perps
  settle in USDC.

### Trusted listings

A sync does not trust a missing or sharply reduced listing. If the listing is
empty, or has fewer than half of the active stored symbols of that market, the
sync changes nothing and logs a warning.

### Effect of `active = False`

- Open bots continue. Deal code and streaming load symbols with
  `SymbolsCrud.get_symbol`, which does not filter on `active`.
- `GET /symbols?active=true` leaves out inactive symbols. The binquant agent
  entry worker reads this list. The kline streams read all symbols.
- Bot creation and activation of a new trade refuse an inactive symbol with its
  reason (`inactive_symbol_message`).

## Schedule

| Trigger | When |
| --- | --- |
| Cron (`cronjobs/main.py`, job `update_symbols`) | Every Wednesday and Saturday at 04:00 in the cronjobs `TZ` |
| API startup (`ApiDb.init_symbols`) | Only when the symbol table is empty; a normal deploy does not re-ingest |
| Manual | `GET /symbol/reingest` (background task). `delete_existing=true` deletes every symbol except legacy KuCoin spot symbols, with their operator settings, then rebuilds KuCoin futures, Binance, OKX and Hyperliquid. Use it only to recover from bad data |

Decision (2026-12-05): keep the weekly schedule. Precision and listing changes
are infrequent; run a manual re-ingestion after a known change or a deploy that
changes ingestion.

## Rounding to exchange precision

- Store and send prices on the exchange grid. Use the live KuCoin `tick_size`
  when it is loaded, and the stored precision otherwise
  (`resolve_tick_size(tick_size, price_precision)`).
- Protective stops round away from the market (`round_stop_to_tick`): down for
  longs, up for shorts, so a stop is never tighter than configured.
- Quantities and amounts round down (`round_numbers`), so an order never exceeds
  what is available. Round up (`round_numbers_ceiling`) only where a shortfall is
  worse, for example a margin repayment.
- pybinbot 2.2.2 rounds in `Decimal`; earlier releases turned 2.3 into 2.29.
  `round_numbers_floor` is deprecated; use `round_numbers`.
- Bot percentages (`stop_loss`, `trailing_profit`, `trailing_deviation`) are
  settings, not exchange values, and use two decimals. No percentage can map an
  unknown fill price onto the tick grid, so the price derived from a percentage
  is rounded once, where it is computed.

## Snapshot 2026-12-05 (production versus KuCoin)

- USDTM stored: 797, all active. KuCoin listed 720 normal and 5 pre-market.
- Stale price precision: 106 contracts, all one decimal coarser than KuCoin.
- The next re-ingestion deactivates 83 contracts (77 delisted, 5 pre-market,
  1 scheduled: SNXXUSDTM, 2026-12-07 07:00 UTC) and inserts 5 new listings
  (AMDLUSDTM, FRHCUSDTM, IGVUSDTM, JNJUSDTM, NIOUSDTM).

## Open items

1. Move code that rounds with `price_precision` onto `tick_size` and `lot_size`
   once pybinbot publishes them on `SymbolModel` (they are columns here, but the
   API response drops them until then).
