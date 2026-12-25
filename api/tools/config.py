from dotenv import load_dotenv
import os

load_dotenv()


class ConfigurationError(Exception):
    """
    Raised when required environment variable is missing
    """

    pass


class Config:
    """
    Singleton that validates and provides access to environment variables

    Configuration module for loading environment variables.
    Loads .env file and makes variables available via os.getenv()

    Load environment variables from .env file
    Searches for .env in current directory and parent directories automatically

    Won't override existing environment variables (useful for production)
    """

    def __init__(self):
        self._env = os.getenv("ENV", "")
        self._ci_mode = self._env.lower() == "ci"
        if not self._ci_mode:
            self._validate_required_vars()

    def _get_required(self, key: str) -> str:
        """Get required environment variable or raise exception"""
        value = os.getenv(key)
        if value is None or value == "":
            if self._ci_mode:
                return ""
            raise ConfigurationError(
                f"Required environment variable '{key}' is not set"
            )
        return value

    def _get_optional(self, key: str, default: str = "") -> str:
        """Get optional environment variable with fallback default"""
        value = os.getenv(key)
        if value is None or value == "":
            return default
        return value

    def _validate_required_vars(self):
        """Validate that all required environment variables are present"""
        required_vars = [
            "DEBUG",
            "LOG_LEVEL",
            "TZ",
            "SECRET_KEY",
            "ENV",
            "BACKEND_DOMAIN",
            "FRONTEND_DOMAIN",
            "POSTGRES_USER",
            "POSTGRES_PASSWORD",
            "POSTGRES_DB",
            "POSTGRES_HOSTNAME",
            "USER",
            "PASSWORD",
            "EMAIL",
            "BINANCE_KEY",
            "BINANCE_SECRET",
            "KUCOIN_KEY",
            "KUCOIN_SECRET",
            "KUCOIN_PASSPHRASE",
        ]

        missing = [var for var in required_vars if not os.getenv(var)]
        if missing:
            raise ConfigurationError(
                f"Missing required environment variables: {', '.join(missing)}"
            )

    @property
    def log_level(self) -> str:
        return self._get_required("LOG_LEVEL")

    @property
    def timezone(self) -> str:
        return self._get_required("TZ")

    @property
    def secret_key(self) -> str:
        return self._get_required("SECRET_KEY")

    @property
    def env(self) -> str:
        return self._get_required("ENV")

    @property
    def backend_domain(self) -> str:
        return self._get_required("BACKEND_DOMAIN")

    @property
    def frontend_domain(self) -> str:
        return self._get_required("FRONTEND_DOMAIN")

    # PostgreSQL settings
    @property
    def postgres_user(self) -> str:
        return self._get_required("POSTGRES_USER")

    @property
    def postgres_password(self) -> str:
        return self._get_required("POSTGRES_PASSWORD")

    @property
    def postgres_db(self) -> str:
        return self._get_required("POSTGRES_DB")

    @property
    def postgres_hostname(self) -> str:
        return self._get_required("POSTGRES_HOSTNAME")

    # User settings
    @property
    def user(self) -> str:
        return self._get_required("USER")

    @property
    def password(self) -> str:
        return self._get_required("PASSWORD")

    @property
    def email(self) -> str:
        return self._get_required("EMAIL")

    @property
    def role(self) -> str:
        """
        Default to user role for safety, can be overridden by env variable
        """
        return self._get_optional("ROLE", "user")

    # Binance settings
    @property
    def binance_key(self) -> str:
        return self._get_required("BINANCE_KEY")

    @property
    def binance_secret(self) -> str:
        return self._get_required("BINANCE_SECRET")

    # KuCoin settings
    @property
    def kucoin_key(self) -> str:
        return self._get_required("KUCOIN_KEY")

    @property
    def kucoin_secret(self) -> str:
        return self._get_required("KUCOIN_SECRET")

    @property
    def kucoin_passphrase(self) -> str:
        return self._get_required("KUCOIN_PASSPHRASE")

    # OKX settings. They are not in the startup check: only code that calls
    # OKX reads them, so an environment without OKX keys still starts.
    @property
    def okx_key(self) -> str:
        return self._get_required("OKX_API_KEY")

    @property
    def okx_secret(self) -> str:
        return self._get_required("OKX_SECRET_KEY")

    @property
    def okx_passphrase(self) -> str:
        return self._get_required("OKX_PASSPHRASE")

    # Hyperliquid settings. Not in the startup check: only code that calls
    # Hyperliquid reads them. There is no API key, secret or passphrase:
    # reads use the main account address, and an API (agent) wallet key that
    # the main wallet approved signs orders. Never the main wallet's own key.
    @property
    def hyperliquid_account_address(self) -> str:
        """The main wallet address that holds the funds."""
        return self._get_required("HYPERLIQUID_WALLET")

    @property
    def hyperliquid_api_private_key(self) -> str:
        """The API wallet key from app.hyperliquid.xyz/API."""
        return self._get_required("HYPERLIQUID_API_PRIVATE_KEY")

    @property
    def service_password(self) -> str:
        return self._get_optional("SERVICE_PASSWORD")

    @property
    def service_user(self) -> str:
        return self._get_optional("SERVICE_USER")

    @property
    def service_email(self) -> str:
        return self._get_optional("SERVICE_EMAIL")

    @property
    def service_role(self) -> str:
        # Keep lowest privilege by default, for security
        return self._get_optional("SERVICE_ROLE", "user")
