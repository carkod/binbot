"""KuCoin futures SDK services, faked below a real pybinbot KucoinFutures.

Deal code runs against a real KucoinFutures, so every request it sends
passes through pybinbot's own request builders exactly as in production.
Only the SDK services under it (order, positions, market) are fake. They
keep a small KuCoin account: resting orders, untriggered stops, fills and
one position. Answers are KuCoin's camelCase JSON read through the SDK's own
response models.

Tests assert on `sdk.writes()`: the normalised requests that change the
account. Those must stay identical while deal code moves from KuCoin's own
methods onto the exchange-neutral protocol (Phase 3), which is what makes
this harness the guard for that refactor.
"""

from itertools import count
from typing import Any, cast

from kucoin_universal_sdk.generate.futures.market import (
    GetFullOrderBookResp,
    GetMarkPriceResp,
    GetPartOrderBookResp,
    GetSymbolResp,
    GetTickerResp,
)
from kucoin_universal_sdk.generate.futures.order import (
    AddOrderResp,
    BatchCancelOrdersResp,
    CancelAllOrdersV3Resp,
    CancelOrderByIdResp,
    GetOrderByOrderIdResp,
    GetStopOrderListResp,
    GetTradeHistoryResp,
)
from kucoin_universal_sdk.generate.futures.positions import (
    GetPositionDetailsResp,
    GetPositionListResp,
    ModifyMarginLeverageResp,
    SwitchMarginModeResp,
)
from kucoin_universal_sdk.model.common import RestError, RestRateLimit, RestResponse
from pybinbot import KucoinFutures

SYMBOL = "BEATUSDTM"
# A fixed time in the past: real fills never lie in the future.
NOW_MS = 1_790_000_000_000

# Requests that change the account. Reads may change endpoint during the
# refactor (for example the full and the part order book); writes may not.
WRITE_ENDPOINTS = {
    "add_order",
    "cancel_order_by_id",
    "batch_cancel_orders",
    "cancel_all_orders_v3",
    "switch_margin_mode",
    "modify_margin_leverage",
}


def _with_envelope(response: Any, data: Any) -> Any:
    """Attach the REST envelope the SDK transport sets on every response."""
    response.common_response = RestResponse(
        code="200000",
        data=data,
        rate_limit=RestRateLimit(limit=2000, remaining=1999, reset=1000),
    )
    return response


def kucoin_error(code: str, message: str) -> RestError:
    return RestError(RestResponse(code=code, message=message), message)


def order_not_found() -> RestError:
    return kucoin_error("100001", "error.getOrder.orderNotExist")


def normalise_order(request: dict[str, Any]) -> dict[str, Any]:
    """An add_order request with KuCoin's documented defaults applied, so an
    omitted field and its default value compare equal."""
    order = {key: value for key, value in request.items() if value is not None}
    order.setdefault("reduceOnly", False)
    order.setdefault("closeOrder", False)
    order.setdefault("postOnly", False)
    if order.get("type") == "limit":
        order.setdefault("timeInForce", "GTC")
    return order


class FakeKucoinSdk:
    """KuCoin's futures order, positions and market services for one symbol."""

    def __init__(
        self,
        *,
        position_qty: float = 0,
        entry_price: float = 100.0,
        price: float = 100.0,
        tick_size: float = 0.01,
        multiplier: float = 1,
        lot_size: float = 1,
        taker_fee_rate: float = 0.0006,
    ) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.orders: dict[str, dict[str, Any]] = {}
        self.stop_ids: list[str] = []
        self.fills: list[dict[str, Any]] = []
        self.position_qty = position_qty
        self.entry_price = entry_price
        self.price = price
        self.tick_size = tick_size
        self.multiplier = multiplier
        self.lot_size = lot_size
        self.taker_fee_rate = taker_fee_rate
        # Share of an immediate-or-cancel limit that fills at its price.
        self.ioc_fill_ratio = 1.0
        self._order_ids = count(1)
        self._trade_ids = count(1)

        self.futures_order_api = _Service(self, "order")
        self.futures_positions_api = _Service(self, "positions")
        self.futures_market_api = _Service(self, "market")

    # ---- what tests read --------------------------------------------------

    def writes(self) -> list[tuple[str, dict[str, Any]]]:
        """Every account-changing request, in order. Client order ids become
        oid-1, oid-2... in order of first use, so uuid4 values compare."""
        names: dict[str, str] = {}
        result: list[tuple[str, dict[str, Any]]] = []
        for endpoint, request in self.requests:
            if endpoint not in WRITE_ENDPOINTS:
                continue
            payload = (
                normalise_order(request) if endpoint == "add_order" else dict(request)
            )
            oid = payload.get("clientOid")
            if oid is not None:
                payload["clientOid"] = names.setdefault(oid, f"oid-{len(names) + 1}")
            result.append((endpoint, payload))
        return result

    def endpoints(self) -> list[str]:
        return [endpoint for endpoint, _ in self.requests]

    def resting_stops(self) -> list[dict[str, Any]]:
        return [self.orders[order_id] for order_id in self.stop_ids]

    # ---- what tests do to the account -------------------------------------

    def trigger_stop(self, order_id: str, *, fill_qty: float | None = None) -> None:
        """KuCoin fires a resting stop: it leaves the stop list and its limit
        fills `fill_qty` (all of it by default) at the limit price."""
        self.stop_ids.remove(order_id)
        order = self.orders[order_id]
        order["stopTriggered"] = True
        size = float(order["size"])
        filled = size if fill_qty is None else fill_qty
        self._fill(order, filled, float(order.get("price") or self.price))
        if filled >= size:
            order.update(status="done", isActive=False, endAt=NOW_MS)

    # ---- KuCoin's behaviour ----------------------------------------------

    def _new_order(self, request: dict[str, Any]) -> dict[str, Any]:
        order_id = f"kc-{next(self._order_ids)}"
        order = {
            "id": order_id,
            "clientOid": request.get("clientOid"),
            "symbol": request["symbol"],
            "side": request["side"],
            "type": request["type"],
            "size": request["size"],
            "price": request.get("price") or "0",
            "reduceOnly": bool(request.get("reduceOnly")),
            "timeInForce": request.get("timeInForce") or "GTC",
            "stop": request.get("stop") or "",
            "stopPrice": request.get("stopPrice"),
            "stopPriceType": request.get("stopPriceType") or "",
            "stopTriggered": False,
            "status": "open",
            "isActive": True,
            "cancelExist": False,
            "filledSize": 0,
            "avgDealPrice": "0",
            "createdAt": NOW_MS,
            "updatedAt": NOW_MS,
        }
        self.orders[order_id] = order
        return order

    def _fill(self, order: dict[str, Any], quantity: float, price: float) -> None:
        if quantity <= 0:
            return
        previous = float(order["filledSize"])
        total = previous + quantity
        order["avgDealPrice"] = str(
            (previous * float(order["avgDealPrice"]) + quantity * price) / total
        )
        order["filledSize"] = total
        signed = quantity if order["side"] == "buy" else -quantity
        self.position_qty += signed
        self.fills.append(
            {
                "tradeId": f"t-{next(self._trade_ids)}",
                "orderId": order["id"],
                "symbol": order["symbol"],
                "side": order["side"],
                "size": quantity,
                "price": str(price),
                "fee": "0.01",
                "orderType": order["type"],
                "tradeTime": NOW_MS * 1_000_000,
                "createdAt": NOW_MS,
            }
        )

    def add_order(self, request: dict[str, Any]) -> AddOrderResp:
        order = self._new_order(request)
        if order["stop"]:
            self.stop_ids.append(order["id"])
        elif order["type"] == "market":
            self._fill(order, float(order["size"]), self.price)
            order.update(status="done", isActive=False, endAt=NOW_MS)
        elif order["timeInForce"] == "IOC":
            filled = float(order["size"]) * self.ioc_fill_ratio
            self._fill(order, filled, float(order["price"]))
            order.update(
                status="done",
                isActive=False,
                cancelExist=filled < float(order["size"]),
                endAt=NOW_MS,
            )
        return _with_envelope(
            AddOrderResp.from_dict(
                {"orderId": order["id"], "clientOid": order["clientOid"]}
            ),
            None,
        )

    def get_order(self, order_id: str | None, client_oid: str | None) -> Any:
        order = next(
            (
                row
                for row in self.orders.values()
                if (order_id is not None and row["id"] == order_id)
                or (client_oid is not None and row["clientOid"] == client_oid)
            ),
            None,
        )
        if order is None:
            raise order_not_found()
        return _with_envelope(GetOrderByOrderIdResp.from_dict(dict(order)), order)

    def cancel_order(self, order_id: str) -> CancelOrderByIdResp:
        order = self.orders.get(order_id)
        if order is None or not order["isActive"] or order_id in self.stop_ids:
            raise kucoin_error("100004", "The order cannot be canceled")
        order.update(status="done", isActive=False, cancelExist=True, endAt=NOW_MS)
        return _with_envelope(
            CancelOrderByIdResp.from_dict({"cancelledOrderIds": [order_id]}), None
        )

    def batch_cancel(self, order_ids: list[str]) -> BatchCancelOrdersResp:
        results = []
        for order_id in order_ids:
            if order_id in self.stop_ids:
                self.stop_ids.remove(order_id)
                self.orders[order_id].update(
                    status="done", isActive=False, cancelExist=True, endAt=NOW_MS
                )
                results.append({"orderId": order_id, "code": "200"})
            else:
                results.append(
                    {"orderId": order_id, "code": "100004", "msg": "order not exist"}
                )
        return _with_envelope(BatchCancelOrdersResp.from_dict(results), results)

    def cancel_all(self) -> CancelAllOrdersV3Resp:
        cancelled = [
            row["id"]
            for row in self.orders.values()
            if row["isActive"] and row["id"] not in self.stop_ids
        ]
        for order_id in cancelled:
            self.orders[order_id].update(
                status="done", isActive=False, cancelExist=True, endAt=NOW_MS
            )
        return _with_envelope(
            CancelAllOrdersV3Resp.from_dict({"cancelledOrderIds": cancelled}), None
        )

    def position(self) -> dict[str, Any]:
        return {
            "symbol": SYMBOL,
            "isOpen": self.position_qty != 0,
            "currentQty": self.position_qty,
            "avgEntryPrice": self.entry_price,
            "markPrice": self.price,
            "realLeverage": 1,
            "liquidationPrice": 0,
            "unrealisedPnl": 0,
            "openingTimestamp": NOW_MS,
            "currentComm": 0.01,
            "settleCurrency": "USDT",
        }

    def symbol(self) -> dict[str, Any]:
        return {
            "symbol": SYMBOL,
            "settleCurrency": "USDT",
            "isInverse": False,
            "multiplier": self.multiplier,
            "lotSize": self.lot_size,
            "tickSize": self.tick_size,
            "maxLeverage": 75,
            "takerFeeRate": self.taker_fee_rate,
            "makerFeeRate": 0.0002,
        }

    def book(self) -> dict[str, Any]:
        tick = self.tick_size
        return {
            "symbol": SYMBOL,
            "bids": [[self.price - tick, 500], [self.price - 2 * tick, 500]],
            "asks": [[self.price + tick, 500], [self.price + 2 * tick, 500]],
            "ts": NOW_MS * 1_000_000,
        }

    def trade_history(self, request: dict[str, Any]) -> GetTradeHistoryResp:
        order_id = request.get("orderId")
        items = [
            fill
            for fill in self.fills
            if (order_id is None or fill["orderId"] == order_id)
            and (request.get("symbol") is None or fill["symbol"] == request["symbol"])
        ]
        data = {"currentPage": 1, "pageSize": 100, "totalPage": 1, "items": items}
        return _with_envelope(GetTradeHistoryResp.from_dict(data), data)


class _Service:
    """One SDK service. Every call is recorded as (endpoint, request JSON)."""

    def __init__(self, sdk: FakeKucoinSdk, name: str) -> None:
        self._sdk = sdk
        self._name = name

    def __getattr__(self, endpoint: str) -> Any:
        sdk = self._sdk

        def call(request: Any = None) -> Any:
            # The JSON body KuCoin receives, with enums as their values.
            payload: dict[str, Any] = (
                request.model_dump(mode="json", by_alias=True, exclude_none=True)
                if request is not None
                else {}
            )
            sdk.requests.append((endpoint, payload))
            return _answer(sdk, endpoint, payload)

        return call


def _answer(sdk: FakeKucoinSdk, endpoint: str, request: dict[str, Any]) -> Any:
    if endpoint == "add_order":
        return sdk.add_order(request)
    if endpoint == "get_order_by_order_id":
        # A path parameter: the SDK names it order-id.
        return sdk.get_order(request["order-id"], None)
    if endpoint == "get_order_by_client_oid":
        return sdk.get_order(None, request["clientOid"])
    if endpoint == "cancel_order_by_id":
        return sdk.cancel_order(request["orderId"])
    if endpoint == "batch_cancel_orders":
        return sdk.batch_cancel(list(request.get("orderIdsList") or []))
    if endpoint == "cancel_all_orders_v3":
        return sdk.cancel_all()
    if endpoint == "get_stop_order_list":
        data = {
            "currentPage": 1,
            "pageSize": 50,
            "totalPage": 1,
            "items": [dict(order) for order in sdk.resting_stops()],
        }
        return _with_envelope(GetStopOrderListResp.from_dict(data), data)
    if endpoint == "get_trade_history":
        return sdk.trade_history(request)
    if endpoint == "get_position_details":
        data = sdk.position()
        return _with_envelope(GetPositionDetailsResp.from_dict(data), data)
    if endpoint == "get_position_list":
        data = [sdk.position()]
        return _with_envelope(GetPositionListResp.from_dict(data), data)
    if endpoint == "switch_margin_mode":
        data = {"symbol": request.get("symbol"), "marginMode": request["marginMode"]}
        return _with_envelope(SwitchMarginModeResp.from_dict(data), data)
    if endpoint == "modify_margin_leverage":
        return _with_envelope(ModifyMarginLeverageResp.from_dict(True), True)
    if endpoint == "get_symbol":
        data = sdk.symbol()
        return _with_envelope(GetSymbolResp.from_dict(data), data)
    if endpoint == "get_ticker":
        data = {"symbol": SYMBOL, "price": str(sdk.price), "ts": NOW_MS * 1_000_000}
        return _with_envelope(GetTickerResp.from_dict(data), data)
    if endpoint == "get_mark_price":
        data = {"symbol": SYMBOL, "value": sdk.price, "timePoint": NOW_MS}
        return _with_envelope(GetMarkPriceResp.from_dict(data), data)
    if endpoint == "get_full_order_book":
        data = sdk.book()
        return _with_envelope(GetFullOrderBookResp.from_dict(data), data)
    if endpoint == "get_part_order_book":
        data = sdk.book()
        return _with_envelope(GetPartOrderBookResp.from_dict(data), data)
    raise NotImplementedError(f"FakeKucoinSdk has no answer for {endpoint}")


def kucoin_client(sdk: FakeKucoinSdk) -> KucoinFutures:
    """A real KucoinFutures whose SDK services are the fake ones."""
    client = cast(Any, object.__new__(KucoinFutures))
    client.DEFAULT_LEVERAGE = 3
    client.DEFAULT_MULTIPLIER = 1
    client.futures_order_api = sdk.futures_order_api
    client.futures_positions_api = sdk.futures_positions_api
    client.futures_market_api = sdk.futures_market_api
    return cast(KucoinFutures, client)
