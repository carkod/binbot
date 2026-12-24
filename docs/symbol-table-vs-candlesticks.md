# Symbol table vs candlesticks

Binbot has two sources of symbol data. They have different jobs and must stay
separate.

| | Symbol table (API database) | Candlesticks (kline streams) |
| --- | --- | --- |
| Content | What the exchange accepts: tradeable symbols, price and quantity precision, contract multiplier, margin flag | Market data: open, high, low, close and volume per interval |
| Source | KuCoin futures active contracts (`/api/v1/contracts/active`), KuCoin spot symbols, and the Binance and OKX catalogs | KuCoin websocket streams, one topic per symbol |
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

Decision (2026-12-24): listing state is per exchange. Each `symbol_exchange`
link has a `listing_reason`. An empty value means that the exchange accepts new
trades for the pair. `SymbolTable.active` and `blacklist_reason` are only for
operator blacklists, and an operator blacklist applies to all exchanges.
Re-ingestion never changes them. Migration `a4c8e2f61b9d` moved the reasons
that the earlier KuCoin sync wrote on `symbol` to the KuCoin link.

Before this change, a KuCoin restriction on a shared symbol also blocked new
Binance and OKX trades for the same pair.

### KuCoin futures

The futures re-ingestion sets the KuCoin link of each stored contract from
KuCoin's listing (`sync_futures_listing`):

| State on KuCoin | Action | `listing_reason` |
| --- | --- | --- |
| Delisting scheduled: `expireDate` is set, whatever the date | Mark unavailable now | `KuCoin futures delisting scheduled for YYYY-MM-DD HH:MM UTC` |
| Pre-market: raw `marketStage` is `PRE_MARKET` | Do not insert or update it. If it is already stored, mark it unavailable, because pre-market rules make bots fail | `KuCoin futures pre-market` |
| `status` is not `Open` (Closed, Paused, CancelOnly, BeingSettled, Settled, Init). KuCoin keeps these in the active-contracts response | Do not insert or update it. If it is already stored, mark it unavailable | `KuCoin futures status <status>` |
| Missing from the active-contracts list | Mark unavailable | `Delisted from KuCoin futures` |

KuCoin futures have no delisted flag. A delisted contract disappears from the
active list, and a scheduled delisting shows as `expireDate`. The SDK model
omits `marketStage`, so the ingest reads it from the raw payload
(`common_response.data`). The sync runs only for USDT. For other fiats the
futures suffix equals the fiat and also matches spot symbols.

### KuCoin spot

The spot re-ingestion sets the KuCoin link of each stored pair in the
configured fiat (`sync_spot_listing`):

| State on KuCoin | Action | `listing_reason` |
| --- | --- | --- |
| Missing from the symbols list (`/api/v2/symbols`) in the configured fiat | Mark unavailable | `Delisted from KuCoin spot` |
| `enableTrading` is false | Do not update it. If it is already stored, mark it unavailable | `KuCoin spot trading disabled` |
| `st` is true (at risk of delisting) | Refresh its increments, and mark it unavailable | `At risk to be delisted soon` |

### Binance and OKX

`store_catalog` refreshes the Binance and OKX links from each catalog
snapshot. Then it compares the stored links of that exchange with the snapshot,
one market at a time (spot in the configured fiat, and `USDTM` futures). The
parsers drop instruments that cannot take new orders (Binance status other than
`TRADING`, OKX state other than `live` or rule type other than `normal`). Thus a
stored link that is not in the snapshot gets `Not trading on <Exchange> <market>`.
The link and its metadata stay. A failed fetch gives no snapshot, so nothing
changes.

### Rules for all syncs

- When the state clears (schedule withdrawn, pre-market ends, pair listed
  again), the next run clears the link's reason.
- A sync changes only the links of the exchange that gave the listing.
- A sync does not trust a missing or sharply reduced listing. If the listing is
  empty, or has fewer than half of the available stored links of that market,
  the sync changes nothing and logs a warning.

### Effect of an unavailable link or an operator blacklist

- `SymbolsCrud.get_all` and `get_symbol` return the symbol as the configured
  exchange sees it. `active` is false when an operator blacklisted the symbol or
  when the configured exchange's link has a `listing_reason`.
  `blacklist_reason` shows the operator reason first, else the link's reason.
- `GET /symbols?active=true` leaves out these symbols. The binquant agent entry
  worker reads this list. The kline streams read all symbols.
- Bot creation and activation of a new trade check the configured exchange
  (`inactive_symbol_message`) and refuse the pair with the reason.
- Open bots continue. Deal code and streaming load symbols with
  `SymbolsCrud.get_symbol`, which does not filter on `active`.
- When the terminal saves a symbol, it sends back the state that it showed. If
  the reason it sends is the link's `listing_reason`, the API does not copy that
  reason or the inactive flag to the symbol.

## Schedule

| Trigger | When |
| --- | --- |
| Cron (`cronjobs/main.py`, job `update_symbols`) | Every Wednesday and Saturday at 04:00 in the cronjobs `TZ` |
| API startup (`ApiDb.init_symbols`) | Only when the symbol table is empty; a normal deploy does not re-ingest |
| Manual | `GET /symbol/reingest` (background task). Do not pass `delete_existing=true`; it truncates the symbol table |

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
