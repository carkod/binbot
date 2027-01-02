"""The funds on Hyperliquid, a decentralised exchange.

Hyperliquid has one unified USDC balance per wallet address. Its ledger gives
the money that moved in and out of that address.
"""

from pybinbot import BinbotErrors, ExchangeId, HyperliquidFutures

from api.account.schemas import ExchangeBalance
from api.exchange_apis.hyperliquid.account import hyperliquid_futures
from api.tools.config import Config

# Ledger records that move funds from one address to another.
TRANSFER_TYPES = frozenset(
    {"send", "spotTransfer", "internalTransfer", "subAccountTransfer"}
)
# Reads of the equity before a transfer during each one becomes an error.
CONSISTENT_READ_ATTEMPTS = 3


def usdc_ledger_flow(delta: dict, account: str) -> float:
    """The USDC that one ledger record adds to the account (positive) or
    takes from it (negative). Trading results and moves between the account's
    own balances give 0."""
    match delta["type"]:
        case "deposit" | "vaultDistribution":
            return float(delta["usdc"])
        case "withdraw" | "vaultDeposit" | "vaultCreate":
            return -float(delta["usdc"])
        case "vaultWithdraw":
            return float(delta["netWithdrawnUsd"])
        case kind if kind in TRANSFER_TYPES:
            # send and spotTransfer name the token; the others are USDC only.
            if delta.get("token", "USDC") != "USDC":
                return 0.0
            received = delta["destination"].lower() == account.lower()
            sent = delta["user"].lower() == account.lower()
            amount = float(delta["usdc"] if "usdc" in delta else delta["amount"])
            return amount * (received - sent)
        case _:
            return 0.0


def ledger_records(
    client: HyperliquidFutures, known: dict[tuple, dict]
) -> dict[tuple, dict]:
    """The known ledger records and all the newer ones.

    The ledger answers in time order and limits the length of one response,
    so read from the last record's time until no new record comes back."""
    records = dict(known)
    start_time = max((row["time"] for row in records.values()), default=0)
    while True:
        page = client.call(
            client.info.user_non_funding_ledger_updates, client.account, start_time
        )
        new_records = {
            (row["time"], row["hash"], str(row["delta"])): row for row in page
        }
        if new_records.keys() <= records.keys():
            return records
        records.update(new_records)
        start_time = page[-1]["time"]


class HyperliquidAccount:
    def __init__(self, config: Config):
        self.client = hyperliquid_futures(config)

    def get_balance(self) -> ExchangeBalance:
        """One unified USDC balance for the main DEX and HIP-3 DEXs.
        Hyperliquid collateral is USDC."""
        balance = self.client.get_balance("USDC")
        return ExchangeBalance(
            exchange_id=ExchangeId.HYPERLIQUID,
            balances={"USDC": balance.equity},
            estimated_total_fiat=balance.equity,
            fiat_available=balance.available,
            fiat_currency="USDC",
        )

    def get_balance_and_net_deposits(self) -> tuple[ExchangeBalance, float]:
        """The balance, with all the USDC added to the account less all the
        USDC taken out, both for the same moment.

        Hyperliquid cannot read the two at one cutoff, so a balance counts only
        when the ledger is the same before and after its read."""
        records = ledger_records(self.client, {})
        for _ in range(CONSISTENT_READ_ATTEMPTS):
            balance = self.get_balance()
            latest = ledger_records(self.client, records)
            if latest.keys() == records.keys():
                net_deposits = sum(
                    usdc_ledger_flow(row["delta"], self.client.account)
                    for row in records.values()
                )
                return balance, net_deposits
            records = latest

        raise BinbotErrors(
            "Hyperliquid funds moved during each balance read; try again"
        )
