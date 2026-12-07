from pydantic.v1 import BaseModel, BaseSettings, validator, root_validator
from typing import Literal
import os
from pathlib import Path
from enum import Enum
from devtools import debug

CRYPTO_LITERAL = Literal["BINANCE", "UPBIT", "BYBIT", "BITGET", "OKX"]


STOCK_LITERAL = Literal[
    "KRX",
    "NASDAQ",
    "NYSE",
    "AMEX",
]


EXCHANGE_LITERAL = Literal[
    "BINANCE",
    "UPBIT",
    "BYBIT",
    "BITGET",
    "OKX",
    "KRX",
    "NASDAQ",
    "NYSE",
    "AMEX",
]

QUOTE_LITERAL = Literal[
    "USDT", "USDT.P", "USDTPERP", "BUSD", "BUSD.P", "BUSDPERP", "KRW", "USD", "USD.P"
]

SIDE_LITERAL = Literal[
    "buy", "sell", "entry/buy", "entry/sell", "close/buy", "close/sell"
]


def find_env_file():
    current_path = os.path.abspath(__file__)
    while True:
        parent_path = os.path.dirname(current_path)
        env_path = os.path.join(parent_path, ".env")
        dev_env_path = os.path.join(parent_path, ".env.dev")
        if os.path.isfile(dev_env_path):
            return dev_env_path
        elif os.path.isfile(env_path):
            return env_path
        if parent_path == current_path:
            break
        current_path = parent_path
    return None


env_path = find_env_file()


CRYPTO_EXCHANGES = ("BINANCE", "UPBIT", "BYBIT", "BITGET", "OKX")

STOCK_EXCHANGES = (
    "KRX",
    "NASDAQ",
    "NYSE",
    "AMEX",
)

COST_BASED_ORDER_EXCHANGES = ("UPBIT", "BYBIT", "BITGET")

NO_ORDER_AMOUNT_OUTPUT_EXCHANGES = (
    "BITGET",
    "KRX",
    "NASDAQ",
    "NYSE",
    "AMEX",
)

# "BITGET", "KRX", "NASDAQ", "AMEX", "NYSE")


crypto_futures_code = ("PERP", ".P")

# Literal[
#     "KRW", "USDT", "USDTPERP", "BUSD", "BUSDPERP", "USDT.P", "USD", "BUSD.P"
# ]


class Settings(BaseSettings):
    MANAGED_SPOT_ENABLED: bool = False
    MANAGED_SPOT_BITGET_ENABLED: bool = False
    MANAGED_SPOT_SIGNAL_TTL_SECONDS: float = 120.0
    MANAGED_SPOT_SIGNAL_FUTURE_SKEW_SECONDS: float = 30.0
    MANAGED_SPOT_ALLOW_MISSING_SIGNAL_SENT_AT: bool = False
    MANAGED_SPOT_QUOTE_FEE_BUFFER_PCT: float = 0.002
    SAFE_RETRY_ENABLED: bool = False
    ORDER_RECONCILIATION_ENABLED: bool = False
    DUPLICATE_SIGNAL_PROTECTION: bool = False
    PERSIST_ORDER_STATE: bool = False
    RETRY_DISCORD_ALERTS: bool = False
    MAX_RETRY_ATTEMPTS: int = 3
    RETRY_BASE_DELAY: float = 0.5
    RETRY_MAX_DELAY: float = 8.0
    RETRY_JITTER_ENABLED: bool = True
    ENTRY_SIGNAL_TTL_SECONDS: float = 30
    MAX_ENTRY_PRICE_DEVIATION_PCT: float = 0.1
    SAFE_RETRY_DB_PATH: str = "safe_orders.sqlite3"
    UPBIT_SAFE_RETRY_ENABLED: bool = False
    # Verified PnL and Discord Alert Feature Flags (Defaults to False)
    VERIFIED_DISCORD_ALERTS: bool = False
    VERIFIED_FILL_PRICE: bool = False
    NET_REALIZED_PNL_ENABLED: bool = False
    EXIT_REASON_CLASSIFICATION_V2: bool = False
    PARTIAL_FILL_ALERTS: bool = False
    DISCORD_OUTBOX_ENABLED: bool = False
    DISCORD_RETRY_ENABLED: bool = False
    EXCHANGE_NATIVE_TPSL_MONITOR: bool = False
    FILL_VERIFICATION_TIMEOUT_SEC: float = 30.0
    DISCORD_RETRY_MAX_ATTEMPTS: int = 5
    VERIFIED_NOTIFICATIONS_DB_PATH: str = "notifications.sqlite3"
    # Only enable after verifying a flat start and complete, exclusively owned history.
    VERIFIED_COST_BASIS_COMPLETE: bool = False
    # Lightweight profile & Staged verification options (Defaults to False / safe defaults)
    LIGHTWEIGHT_MODE: bool = False
    VERIFY_MAX_CONCURRENCY: int = 2
    VERIFY_STAGED_DELAYS: list[float] = [2.0, 5.0, 10.0, 20.0, 40.0]
    LONG_TERM_RECOVERY_ENABLED: bool = True
    LONG_TERM_RECOVERY_MAX_DELAY: float = 300.0
    # Upbit Verified PnL and Alert Feature Flags (Defaults to False / safe defaults)
    UPBIT_VERIFIED_ALERTS: bool = False
    UPBIT_NET_PNL_ENABLED: bool = False
    UPBIT_PARTIAL_FILL_ALERTS: bool = False
    UPBIT_MAX_VERIFY_ATTEMPTS: int = 5
    UPBIT_VERIFY_BACKOFF_ENABLED: bool = True
    # Notification read opt-in. Reusing trading keys requires a separate explicit mode.
    POA_NOTIFICATION_SERVER_ALIAS: str | None = None
    POA_UPBIT_ESTIMATED_READ_ENABLED: bool = False
    POA_EXCHANGE_FILL_CONFIRMATION_ENABLED: bool = False
    POA_UPBIT_READ_CREDENTIAL_MODE: str = "disabled"
    POA_UPBIT_READ_BINDING_FILE: str = "/etc/poa/upbit-notification-binding.json"
    POA_UPBIT_READ_BINDING_SHA256: str = ""
    PASSWORD: str
    WHITELIST: list[str] | None = None
    PORT: int | None = None
    DISCORD_WEBHOOK_URL: str | None = None
    UPBIT_KEY: str | None = None
    UPBIT_SECRET: str | None = None
    BINANCE_KEY: str | None = None
    BINANCE_SECRET: str | None = None
    BYBIT_KEY: str | None = None
    BYBIT_SECRET: str | None = None
    BITGET_KEY: str | None = None
    BITGET_SECRET: str | None = None
    BITGET_PASSPHRASE: str | None = None
    OKX_KEY: str | None = None
    OKX_SECRET: str | None = None
    OKX_PASSPHRASE: str | None = None
    KIS1_ACCOUNT_NUMBER: str | None = None
    KIS1_ACCOUNT_CODE: str | None = None
    KIS1_KEY: str | None = None
    KIS1_SECRET: str | None = None
    KIS2_ACCOUNT_NUMBER: str | None = None
    KIS2_ACCOUNT_CODE: str | None = None
    KIS2_KEY: str | None = None
    KIS2_SECRET: str | None = None
    KIS3_ACCOUNT_NUMBER: str | None = None
    KIS3_ACCOUNT_CODE: str | None = None
    KIS3_KEY: str | None = None
    KIS3_SECRET: str | None = None
    KIS4_ACCOUNT_NUMBER: str | None = None
    KIS4_ACCOUNT_CODE: str | None = None
    KIS4_KEY: str | None = None
    KIS4_SECRET: str | None = None
    DB_ID: str = "poa@admin.com"
    DB_PASSWORD: str = "poabot!@#$"

    class Config:
        env_file = env_path  # ".env"
        env_file_encoding = "utf-8"


def get_extra_order_info(order_info):
    extra_order_info = {
        "is_futures": None,
        "is_crypto": None,
        "is_stock": None,
        "is_spot": None,
        "is_entry": None,
        "is_close": None,
        "is_buy": None,
        "is_sell": None,
    }
    if order_info["exchange"] in CRYPTO_EXCHANGES:
        extra_order_info["is_crypto"] = True
        if any([order_info["quote"].endswith(code) for code in crypto_futures_code]):
            extra_order_info["is_futures"] = True
        else:
            extra_order_info["is_spot"] = True

    elif order_info["exchange"] in STOCK_EXCHANGES:
        extra_order_info["is_stock"] = True

    if order_info["side"] in ("entry/buy", "entry/sell"):
        extra_order_info["is_entry"] = True
        _side = order_info["side"].split("/")[-1]
        if _side == "buy":
            extra_order_info["is_buy"] = True
        elif _side == "sell":
            extra_order_info["is_sell"] = True
    elif order_info["side"] in ("close/buy", "close/sell"):
        extra_order_info["is_close"] = True
        _side = order_info["side"].split("/")[-1]
        if _side == "buy":
            extra_order_info["is_buy"] = True
        elif _side == "sell":
            extra_order_info["is_sell"] = True
    elif order_info["side"] == "buy":
        extra_order_info["is_buy"] = True
    elif order_info["side"] == "sell":
        extra_order_info["is_sell"] = True

    return extra_order_info


def parse_side(side: str):
    if side.startswith("entry/") or side.startswith("close/"):
        return side.split("/")[-1]
    else:
        return side


def parse_quote(quote: str):
    if quote.endswith(".P"):
        return quote.replace(".P", "")
    else:
        return quote


class OrderRequest(BaseModel):
    # Notification-only; never copied into execution price/amount.
    tv_signal: str | None = None

    @validator("tv_signal", pre=True)
    def validate_tv_signal(cls, value):
        if value is None:return None
        from exchange.verified_pnl.tradingview_signal import parse
        from exchange.verified_pnl.evidence import canonical
        return canonical(parse(value))

    @root_validator(skip_on_failure=True)
    def validate_tv_binding(cls, values):
        if values.get('tv_signal') is not None:
            from exchange.verified_pnl.tradingview_signal import parse
            s=parse(values['tv_signal'])
            if values.get('signal_id') is not None and values['signal_id']!=s['signal_id']:raise ValueError('tv_signal_binding')
            if values.get('signal_time') is not None:
                timed=parse(dict(s,signal_time=str(values['signal_time'])))
                if s.get('signal_time',timed['signal_time'])!=timed['signal_time']:raise ValueError('tv_time_binding')
            if values.get('is_futures') or values.get('is_coinm') or s['strategy_id']!=values.get('strategy_id') or s['action']!=('buy' if values.get('is_buy') else 'sell'):
                raise ValueError('tv_request_binding')
        return values

    signal_id: str | None = None
    signal_time: float | None = None
    strategy_id: str | None = None
    position_lifecycle_id: str | None = None
    signal_sent_at: str | None = None
    exchange: EXCHANGE_LITERAL
    base: str
    quote: QUOTE_LITERAL
    # QUOTE
    type: Literal["market", "limit"] = "market"
    side: SIDE_LITERAL
    amount: float | None = None
    price: float | None = None
    cost: float | None = None
    percent: float | None = None
    amount_by_percent: float | None = None
    leverage: int | None = None
    stop_price: float | None = None
    profit_price: float | None = None
    order_name: str = "주문"
    exit_type: str | None = None
    kis_number: int | None = 1
    hedge: str | None = None
    unified_symbol: str | None = None
    is_crypto: bool | None = None
    is_stock: bool | None = None
    is_spot: bool | None = None
    is_futures: bool | None = None
    is_coinm: bool | None = None
    is_entry: bool | None = None
    is_close: bool | None = None
    is_buy: bool | None = None
    is_sell: bool | None = None
    is_total: bool | None = None
    is_contract: bool | None = None
    contract_size: float | None = None
    margin_mode: str | None = None

    class Config:
        use_enum_values = True

    @root_validator(pre=True)
    def root_validate(cls, values):
        # "NaN" to None
        for key, value in values.items():
            if value in ("NaN", ""):
                values[key] = None

        values |= get_extra_order_info(values)

        values["side"] = parse_side(values["side"])
        values["quote"] = parse_quote(values["quote"])
        base = values["base"]
        quote = values["quote"]
        unified_symbol = f"{base}/{quote}"
        exchange = values["exchange"]
        if values["is_futures"]:
            if quote == "USD":
                unified_symbol = f"{base}/{quote}:{base}"
                values["is_coinm"] = True
            else:
                unified_symbol = f"{base}/{quote}:{quote}"

        if not values["is_stock"]:
            values["unified_symbol"] = unified_symbol

        if values["exchange"] in STOCK_EXCHANGES:
            values["is_stock"] = True
        # debug("after", values)
        return values


class OrderBase(OrderRequest):
    password: str

    @validator("password")
    def password_validate(cls, v):
        setting = Settings()
        if v != setting.PASSWORD:
            raise ValueError("비밀번호가 틀렸습니다")
        return v


class MarketOrder(OrderBase):
    price: float | None = None
    type: Literal["market"] = "market"


class PriceRequest(BaseModel):
    exchange: EXCHANGE_LITERAL
    base: str
    quote: QUOTE_LITERAL
    is_crypto: bool | None = None
    is_stock: bool | None = None
    is_futures: bool | None = None

    @root_validator(pre=True)
    def root_validate(cls, values):
        # "NaN" to None
        for key, value in values.items():
            if value in ("NaN", ""):
                values[key] = None

        values |= get_extra_order_info(values)

        return values


# class PositionRequest(BaseModel):
#     exchange: EXCHANGE_LITERAL
#     base: str
#     quote: QUOTE_LITERAL


class Position(BaseModel):
    exchange: EXCHANGE_LITERAL
    base: str
    quote: QUOTE_LITERAL
    side: Literal["long", "short"]
    amount: float
    entry_price: float
    roe: float


class HedgeData(BaseModel):
    password: str
    exchange: Literal["BINANCE"]
    base: str
    quote: QUOTE_LITERAL = "USDT.P"
    amount: float | None = None
    leverage: int | None = None
    hedge: str

    @validator("password")
    def password_validate(cls, v):
        setting = Settings()
        if v != setting.PASSWORD:
            raise ValueError("비밀번호가 틀렸습니다")
        return v

    @root_validator(pre=True)
    def root_validate(cls, values):
        for key, value in values.items():
            if key in ("exchange", "base", "quote", "hedge"):
                values[key] = value.upper()
        return values
