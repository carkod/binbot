import logging

from api.account.schemas import BalanceSchema, ExchangeBalance
from api.databases.crud.balances_crud import BalancesCrud
from api.exchange_apis.binance.assets import Assets
from pybinbot import ExchangeId
from api.databases.utils import get_session
from sqlmodel import Session
from api.exchange_apis.hyperliquid.balance import HyperliquidAccount
from api.exchange_apis.kucoin.balance import KucoinAccount
from api.exchange_apis.kucoin.deals.base import KucoinBaseBalance
from typing import Dict
from api.tools.config import Config, ConfigurationError


class ConsolidatedAccounts:
    def __init__(self, session: Session = None):
        if not session:
            self.session = get_session()
        else:
            self.session = session

        self.config = Config()
        self.binance_assets = Assets(session=self.session)
        self.autotrade_settings = self.binance_assets.autotrade_settings
        self.balances_crud = BalancesCrud(session=self.session)
        self.fiat = self.autotrade_settings.fiat
        self.kucoin = KucoinAccount(self.config, self.fiat)
        # Loading settings starts a read transaction. Return its connection
        # before the slower exchange API calls begin.
        self.session.rollback()

    def get_balance(self) -> BalanceSchema:
        """
        Always try to use this function to get balances to have
        one funnel for balance data

        This helps with architecting caching
        and endpoint limit weights as we are making multiple external calls and db interactions

        - We use get_ticker_price to get conversion rates
        - We use get_account_balance to get raw balances
        """

        exchange_id = self.autotrade_settings.exchange_id
        total_deposit = 0.0

        if exchange_id == ExchangeId.KUCOIN:
            balance = self.kucoin.get_balance()
            total_deposit = self.kucoin.get_total_deposit()
        elif exchange_id == ExchangeId.HYPERLIQUID:
            balance, total_deposit = HyperliquidAccount(
                self.config
            ).get_balance_and_net_deposits()
        else:
            balance = self._get_binance_balance()

        return BalanceSchema(
            balances=balance.balances,
            estimated_total_fiat=balance.estimated_total_fiat,
            fiat_available=balance.fiat_available,
            fiat_currency=balance.fiat_currency,
            total_deposit=total_deposit,
        )

    def _get_binance_balance(self) -> ExchangeBalance:
        total_balances: Dict[str, float] = dict()
        estimated_total_fiat = 0.0
        fiat_available = 0.0

        binance_balances = self.binance_assets.get_raw_balance()

        for asset in binance_balances:
            if float(asset["free"]) > 0 or float(asset["locked"]) > 0:
                if asset["asset"] == self.autotrade_settings.fiat:
                    fiat_available += float(asset["free"])

                if asset["asset"] not in [
                    self.autotrade_settings.fiat,
                    "TUSD",
                    "USDT",
                    "TRY",  # blocked, but still in shows in balance
                    "BAKE",  # delisted, but still in shows in balance
                    "NFT",
                ]:
                    rate = self.binance_assets.get_ticker_price(
                        f"{asset['asset']}{self.autotrade_settings.fiat}"
                    )
                    fiat_available += float(asset["free"]) * float(rate)
                    estimated_total_fiat += (
                        float(asset["free"]) + float(asset["locked"])
                    ) * float(rate)
                else:
                    continue

                total_balances[asset["asset"]] = (
                    total_balances.get(asset["asset"], 0)
                    + float(asset["free"])
                    + float(asset["locked"])
                )

        return ExchangeBalance(
            exchange_id=ExchangeId.BINANCE,
            balances=total_balances,
            estimated_total_fiat=estimated_total_fiat,
            fiat_available=fiat_available,
            fiat_currency=self.autotrade_settings.fiat,
        )

    def get_balance_across_exchanges(self) -> BalanceSchema:
        """The configured exchange's balance, plus the funds on every other
        exchange with credentials, for the account page only.

        Trading checks (grid margin, capital, balance history) use
        get_balance, so they never wait on an exchange they do not trade.
        """
        result = self.get_balance()
        result.exchanges = self.exchange_balances(
            ExchangeBalance(
                exchange_id=self.autotrade_settings.exchange_id,
                balances=result.balances,
                estimated_total_fiat=result.estimated_total_fiat,
                fiat_available=result.fiat_available,
                fiat_currency=result.fiat_currency,
            )
        )
        return result

    def exchange_balances(self, configured: ExchangeBalance) -> list[ExchangeBalance]:
        """The configured exchange first, then every other exchange with
        credentials. An exchange that cannot be read is left out, so one
        outage does not hide the balance of the others."""
        exchanges = [configured]
        if configured.exchange_id != ExchangeId.HYPERLIQUID:
            try:
                exchanges.append(HyperliquidAccount(self.config).get_balance())
            except ConfigurationError:
                # No Hyperliquid credentials: the exchange is not in use.
                pass
            except Exception as error:
                logging.warning("Could not read the Hyperliquid balance: %s", error)
        return exchanges

    def store_balance(self):
        exchange_id = self.autotrade_settings.exchange_id
        if exchange_id in (ExchangeId.KUCOIN, ExchangeId.HYPERLIQUID):
            balance = self.get_balance()
            return self.balances_crud.create_balance_series(
                balance.balances,
                balance.net_of_deposits(),
                exchange_id=exchange_id,
            )
        return Assets(session=self.session).store_balance()

    def clean_balance_assets(self, bypass: bool = False):
        """
        Move any assets from trade or margin accounts to main account that are below a certain threshold

        Kucoin doesn't punish us for using the endpoint too much so no need to bypass
        """
        if self.autotrade_settings.exchange_id == ExchangeId.HYPERLIQUID:
            raise NotImplementedError(
                "Moving funds on Hyperliquid needs the main wallet; do it in the "
                "Hyperliquid app."
            )
        if self.autotrade_settings.exchange_id == ExchangeId.KUCOIN:
            kucoin_balance = KucoinBaseBalance()
            kucoin_balance.clean_assets()
        else:
            Assets(session=self.session).clean_balance_assets(bypass=bypass)
