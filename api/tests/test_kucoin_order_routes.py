import os
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from kucoin_universal_sdk.generate.futures.positions.model_get_position_list_data import (
    GetPositionListData,
)


@pytest.fixture
def kucoin_futures(monkeypatch) -> Mock:
    futures = Mock()
    monkeypatch.setattr(
        "api.orders.routes.kucoin.KucoinFutures", Mock(return_value=futures)
    )
    return futures


def test_futures_positions_returns_every_open_position_from_one_kucoin_call(
    client: TestClient, kucoin_futures: Mock
) -> None:
    kucoin_futures.get_futures_positions.return_value = [
        GetPositionListData(symbol="NESUSDTM", current_qty=-9),
        GetPositionListData(symbol="BRUSDTM", current_qty=12),
    ]

    response = client.get("/order/kucoin/futures/positions")

    assert response.status_code == 200
    content = response.json()
    assert content["message"] == "Positions found!"
    assert [(row["symbol"], row["currentQty"]) for row in content["data"]] == [
        ("NESUSDTM", -9),
        ("BRUSDTM", 12),
    ]
    kucoin_futures.get_futures_positions.assert_called_once_with("USDT")
    kucoin_futures.retrieve_order.assert_not_called()


def test_undecodable_futures_positions_are_an_error_not_an_empty_list(
    client: TestClient, kucoin_futures: Mock
) -> None:
    kucoin_futures.get_futures_positions.side_effect = ValueError(
        "KuCoin returned futures positions that could not be decoded"
    )

    response = client.get("/order/kucoin/futures/positions")

    assert response.status_code == 422
    assert response.json()["error"] == 1


@pytest.mark.vcr(match_on=["method"])
def test_get_kucoin_futures_position_proxies_symbol(client: TestClient) -> None:
    symbol = os.getenv("KUCOIN_TEST_FUTURES_SYMBOL", "XBTUSDTM")

    response = client.get(f"/order/kucoin/futures/position/{symbol}")

    assert response.status_code == 200
    content = response.json()
    assert content["message"] == "Position found!"
    assert "data" in content


@pytest.mark.vcr(match_on=["method"])
def test_get_kucoin_futures_order_proxies_order_id(client: TestClient) -> None:
    order_id = os.getenv(
        "KUCOIN_TEST_FUTURES_ORDER_ID",
        "450247517263708160",
    )

    response = client.get(f"/order/kucoin/futures/{order_id}")

    assert response.status_code == 200
    content = response.json()
    assert content["message"] == "Order found!"
    assert "data" in content
