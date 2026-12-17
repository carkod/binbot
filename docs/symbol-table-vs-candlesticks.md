# Symbol table vs candlesticks

Binbot has two sources of symbol data. They have different jobs and must stay
separate.

| | Symbol table (API database) | Candlesticks (kline streams) |
| --- | --- | --- |
| Content | What the exchange accepts: tradeable symbols, price and quantity precision, contract multiplier, margin flag | Market data: open, high, low, close and volume per interval |
| Source | KuCoin futures active contracts (`/api/v1/contracts/active`) and KuCoin spot symbols | KuCoin websocket streams, one topic per symbol |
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

Decision (2026-12-05): the futures re-ingestion keeps `SymbolTable.active` in
step with KuCoin's listing (`sync_futures_listing`). A contract is deactivated,
with a `blacklist_reason`, when:

| State on KuCoin | Action | `blacklist_reason` |
| --- | --- | --- |
| Delisting scheduled: `expireDate` is set, whatever the date | Deactivate now | `KuCoin futures delisting scheduled for YYYY-MM-DD HH:MM UTC` |
| Pre-market: raw `marketStage` is `PRE_MARKET` | Do not insert or update it. If it is already stored, deactivate it, because pre-market rules make bots fail | `KuCoin futures pre-market` |
| `status` is not `Open` (Closed, Paused, CancelOnly, BeingSettled, Settled, Init). KuCoin keeps these in the active-contracts response | Do not insert or update it. If it is already stored, deactivate it | `KuCoin futures status <status>` |
| Missing from the active-contracts list | Deactivate | `Delisted from KuCoin futures` |

KuCoin futures have no delisted flag. A delisted contract disappears from the
active list, and a scheduled delisting shows as `expireDate`. The SDK model
omits `marketStage`, so the ingest reads it from the raw payload
(`common_response.data`).

Rules:

- When the state clears (schedule withdrawn, pre-market ends, contract listed
  again), the next run reactivates the contract and clears the reason.
- Only rows that are active, or whose reason is exactly one generated above, are
  changed. A reason an operator edited, even by appending a note to a generated
  one, no longer matches in full, so that row stays a manual blacklist: it is
  never rewritten and never reactivated. Rows made inactive on purpose with no
  reason are never touched either. An active contract that KuCoin has scheduled
  for delisting is deactivated again, even if it was enabled by hand.
- The sync does not trust a missing or sharply reduced listing: if KuCoin
  returns no contracts, or fewer than half of the active stored contracts, it
  changes nothing and logs a warning.
- The sync runs only for USDT. For other fiats the futures suffix equals the
  fiat and would also match spot symbols.

### Spot listing

Decision (2026-12-06): the spot re-ingestion keeps `SymbolTable.active` in step
with KuCoin's spot listing (`sync_spot_listing`), with the same rules as futures:
reactivation when the state clears, manual blacklists and rows made inactive on
purpose left alone, and no change from a missing or sharply reduced listing.

| State on KuCoin | Action | `blacklist_reason` |
| --- | --- | --- |
| Missing from the symbols list (`/api/v2/symbols`) in the configured fiat | Deactivate | `Delisted from KuCoin spot` |
| `enableTrading` is false | Do not update it. If it is already stored, deactivate it | `KuCoin spot trading disabled` |
| `st` is true (at risk of delisting) | Refresh its increments. Deactivate it, or insert it inactive if new | `At risk to be delisted soon` |

Only pairs in the configured fiat with a KuCoin exchange link are compared.
Pairs in other quotes (BTC, ETH, USDC when the fiat is USDT) and rows only
Binance stored are not in the filtered response, so the sync does not judge
them. Binance is no longer ingested and those rows are not refreshed.

### Effect of `active = False`

- Open bots continue. Deal code and streaming load symbols with
  `SymbolsCrud.get_symbol`, which does not filter on `active`.
- `GET /symbols` returns inactive symbols unless the caller passes `active=true`.
- Bot creation does not check `active`, and binquant (candlestick streams and
  autotrade) does not filter on it. Deactivation therefore does not yet stop new
  trades by itself; see [Open items](#open-items).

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

1. Enforce `active` for new trades: reject bot creation on an inactive symbol,
   or make the symbol list used by binquant return active symbols only. Open
   bots must keep loading their symbol.
2. Move code that rounds with `price_precision` onto `tick_size` and `lot_size`
   once pybinbot publishes them on `SymbolModel` (they are columns here, but the
   API response drops them until then).
