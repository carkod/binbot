import pytest

from api.exchange_apis.futures_exchange import same_client_oid

SAVED = "0c2b8f2e-6a54-4f4a-9d8e-1b7a3c5d9e01"


@pytest.mark.parametrize(
    "first,second,expected",
    [
        (SAVED, SAVED, True),
        (SAVED, "0x0c2b8f2e6a544f4a9d8e1b7a3c5d9e01", True),
        (SAVED, "0X0C2B8F2E6A544F4A9D8E1B7A3C5D9E01", True),
        (SAVED, "0x" + "1" * 32, False),
        ("owned-client", "owned-client", True),
        ("owned-client", "different-client", False),
        (SAVED, None, False),
        (None, None, False),
    ],
)
def test_client_ids_name_the_same_order_in_either_exchange_form(
    first, second, expected
):
    assert same_client_oid(first, second) is expected
