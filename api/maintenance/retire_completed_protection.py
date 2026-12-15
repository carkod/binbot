"""Audit and retire old completed bots' native protection before cutover.

Run with ``python -m api.maintenance.retire_completed_protection``. The default
only reads exchange/database state; --apply cancels exact owned order IDs and
records confirmed terminal states. It never closes positions or reactivates bots.
"""

import argparse
from dataclasses import dataclass
import json

from kucoin_universal_sdk.generate.futures.order import (
    GetOrderByOrderIdResp,
    GetOrderListReq,
    GetOrderListReqBuilder,
)
from kucoin_universal_sdk.model.common import RestError
from pybinbot import (
    BotModel,
    DealType,
    KucoinFutures,
    MarketType,
    OrderModel,
    OrderStatus,
    Status,
    convert_to_kucoin_symbol,
)

from api.databases.crud.bot_crud import BotTableCrud
from api.exchange_apis.kucoin.futures.utils import is_order_not_found
from api.tools.config import Config

PROTECTION_TYPES = {DealType.stop_loss, DealType.trailing_profit, DealType.take_profit}
TERMINAL_STATUSES = {
    OrderStatus.FILLED,
    OrderStatus.CANCELED,
    OrderStatus.EXPIRED,
    OrderStatus.REJECTED,
}


@dataclass(frozen=True)
class ProtectionState:
    state: str
    order_id: str | None
    is_stop: bool = False
    status: OrderStatus | None = None
    qty: float = 0
    price: float = 0


def lookup_protection(
    api: KucoinFutures, symbol: str, order_id: str | None, client_oid: str | None
) -> ProtectionState:
    """Resolve one owned identity, checking both kinds of resting exit orders."""
    stops = api.get_all_stop_loss_orders(symbol)
    stop_ids = {str(row.id) for row in stops}
    try:
        response = (
            api.retrieve_order(order_id)
            if order_id is not None
            else api.retrieve_order_by_client_oid(client_oid)
            if client_oid is not None
            else None
        )
    except RestError as error:
        if not is_order_not_found(error):
            raise
        response = None
    if response is None:
        matching = next(
            (
                row
                for row in stops
                if (
                    (order_id is not None and str(row.id) == order_id)
                    or (client_oid is not None and row.client_oid == client_oid)
                )
            ),
            None,
        )
        if matching is not None:
            if not matching.id or (
                order_id is not None and str(matching.id) != order_id
            ):
                raise ValueError("Native stop list returned a different order identity")
            if (
                client_oid is not None
                and matching.client_oid is not None
                and matching.client_oid != client_oid
            ):
                raise ValueError(
                    "Native stop list returned a different client identity"
                )
            return ProtectionState("live", str(matching.id), is_stop=True)
        # A triggered stop leaves the native stop list and can rest as a limit.
        # A lost acknowledgement also needs finished-order history to find its ID.
        statuses = [GetOrderListReq.StatusEnum.ACTIVE]
        if order_id is None:
            statuses.append(GetOrderListReq.StatusEnum.DONE)
        for status in statuses:
            page = 1
            while True:
                result = api.futures_order_api.get_order_list(
                    GetOrderListReqBuilder()
                    .set_symbol(symbol)
                    .set_status(status)
                    .set_current_page(page)
                    .build()
                )
                matched = next(
                    (
                        row
                        for row in result.items or []
                        if (
                            (order_id is not None and str(row.id) == order_id)
                            or (client_oid is not None and row.client_oid == client_oid)
                        )
                    ),
                    None,
                )
                if matched is not None:
                    if not matched.id or (
                        order_id is not None and str(matched.id) != order_id
                    ):
                        raise ValueError(
                            "Order list returned a different order identity"
                        )
                    if (
                        client_oid is not None
                        and matched.client_oid is not None
                        and matched.client_oid != client_oid
                    ):
                        raise ValueError(
                            "Order list returned a different client identity"
                        )
                    if status == GetOrderListReq.StatusEnum.ACTIVE:
                        return ProtectionState("live", str(matched.id))
                    response = matched
                    break
                if page >= (result.total_page or 1):
                    break
                page += 1
            if response is not None:
                break
        if response is None:
            if order_id is None:
                return ProtectionState("unresolved", None)
            qty, price, _ = api.get_order_execution(order_id)
            # Absence from both complete live-order lists proves no resting
            # order remains. It does not prove a historical cancellation/fill.
            return ProtectionState("absent", order_id, qty=qty, price=price)

    details = GetOrderByOrderIdResp.model_validate(response.model_dump(mode="json"))
    if not details.id or (order_id is not None and str(details.id) != order_id):
        raise ValueError("Exchange lookup returned a different order identity")
    if details.symbol is not None and details.symbol != symbol:
        raise ValueError("Exchange lookup returned a different contract")
    if (
        client_oid is not None
        and details.client_oid is not None
        and details.client_oid != client_oid
    ):
        raise ValueError("Exchange lookup returned a different client identity")
    qty = float(details.filled_size or 0)
    price = float(details.avg_deal_price or 0)
    wire_status = details.status.value if details.status is not None else None
    if details.is_active or wire_status == "open":
        return ProtectionState(
            "live", str(details.id), str(details.id) in stop_ids, qty=qty, price=price
        )
    if wire_status != "done":
        return ProtectionState("unresolved", str(details.id))
    status = (
        OrderStatus.CANCELED if details.cancel_exist or qty == 0 else OrderStatus.FILLED
    )
    return ProtectionState(
        "terminal", str(details.id), status=status, qty=qty, price=price
    )


def retire_completed_protection(
    bot: BotModel, api: KucoinFutures, controller: BotTableCrud, *, apply: bool = False
) -> list[dict]:
    """Cancel only a completed bot's recorded IDs, leaving its deal accounting intact."""
    if bot.status != Status.completed or bot.market_type != MarketType.FUTURES:
        raise ValueError("Cutover only accepts completed futures bots")
    targets: dict[str, tuple[str | None, str | None, OrderModel | None]] = {}
    for order in bot.orders:
        if (
            order.deal_type in PROTECTION_TYPES
            and order.status not in TERMINAL_STATUSES
        ):
            identity = str(order.order_id)
            order_id = None if identity.startswith("pending:") else identity
            targets[order_id or f"pending:{order.client_oid}"] = (
                order_id,
                order.client_oid,
                order,
            )
    intent = bot.deal.conditional_close_order
    if intent is not None:
        key = intent.order_id or f"pending:{intent.client_oid}"
        targets.setdefault(key, (intent.order_id, intent.client_oid, None))

    reports = []
    symbol = convert_to_kucoin_symbol(bot)
    for order_id, client_oid, order in targets.values():
        report: dict = {
            "bot_id": str(bot.id),
            "symbol": symbol,
            "order_id": order_id,
            "client_oid": client_oid,
        }
        try:
            state = lookup_protection(api, symbol, order_id, client_oid)
            cancelled = False
            if apply and state.state == "live":
                if state.order_id is None:
                    raise ValueError("Cannot cancel without an exact exchange order ID")
                if state.is_stop:
                    api.batch_cancel_stop_loss_orders([state.order_id])
                else:
                    api.cancel_futures_order(state.order_id)
                cancelled = True
                state = lookup_protection(api, symbol, state.order_id, client_oid)
            report.update(
                state=state.state,
                order_id=state.order_id,
                filled_qty=state.qty,
                filled_price=state.price,
                cancelled=cancelled,
            )
            terminal_status = state.status or (
                OrderStatus.CANCELED if cancelled and state.state == "absent" else None
            )
            if apply and order is not None and terminal_status is not None:
                if state.order_id is None:
                    raise ValueError("Terminal exchange order has no identity")
                order.order_id = state.order_id
                order.status = terminal_status
                previous_qty = order.qty
                order.qty = state.qty
                if state.price > 0 or state.qty == 0 or state.qty != previous_qty:
                    order.price = state.price
        except Exception as error:
            report.update(state="unresolved", error=str(error))
        reports.append(report)
    if apply and reports:
        if all(report["state"] in {"terminal", "absent"} for report in reports):
            bot.deal.conditional_close_order = None
        controller.save(bot)
    return reports


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Cancel exact owned order IDs and persist confirmed outcomes",
    )
    parser.add_argument(
        "--bot-id", help="Audit or retire one completed bot instead of the full backlog"
    )
    args = parser.parse_args()
    config = Config()
    api = KucoinFutures(
        key=config.kucoin_key,
        secret=config.kucoin_secret,
        passphrase=config.kucoin_passphrase,
    )
    controller = BotTableCrud(runtime_only=True)
    reports = []
    offset = 0
    while True:
        rows = (
            [controller.get_one(bot_id=args.bot_id)]
            if args.bot_id
            else controller.get(status=Status.completed, limit=200, offset=offset)
        )
        for row in rows:
            if row.market_type != MarketType.FUTURES:
                continue
            reports.extend(
                retire_completed_protection(
                    BotModel.dump_from_table(row), api, controller, apply=args.apply
                )
            )
        if args.bot_id or len(rows) < 200:
            break
        offset += len(rows)
    outstanding = sum(report["state"] in {"live", "unresolved"} for report in reports)
    print(
        json.dumps(
            {
                "mode": "apply" if args.apply else "audit",
                "orders": reports,
                "outstanding": outstanding,
            }
        )
    )
    return int(outstanding > 0)


if __name__ == "__main__":
    raise SystemExit(main())
