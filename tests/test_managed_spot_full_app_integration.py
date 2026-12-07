"""Full main.py FastAPI + Safe Retry + Managed Spot + CCXT + Discord offline integration suite.

Uses actual main.py (imported as a real module, no AST extraction), actual Settings/OrderRequest/MarketOrder,
actual safe_retry Store/Manager/Adapter/reconciliation, actual ManagedSpot/Worker, actual exchange bot wrappers
with offline CCXT markets, and real LogMaker Discord/alert formatting with mocked HTTP transport.
No real exchange calls, no production DBs, no real credentials.
"""
from __future__ import annotations

from contextlib import closing
from decimal import Decimal, ROUND_DOWN
import importlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import ccxt
from fastapi.testclient import TestClient
import pytest

from harness import ROOT, setup

schema, pre, util = setup()
from exchange import safe_retry
from exchange.binance import Binance
from exchange.bitget import Bitget
from exchange.bybit import Bybit
from exchange.okx import Okx
from exchange.upbit import Upbit
from exchange.managed_spot import ManagedSpot, ManagedError, key as spot_key


PASSWORD = "synthetic-full-app-password"
FAKE_KEYS = {
    "BINANCE_KEY": "mock-binance-key-001",
    "BINANCE_SECRET": "mock-binance-secret-001",
    "BYBIT_KEY": "mock-bybit-key-001",
    "BYBIT_SECRET": "mock-bybit-secret-001",
    "OKX_KEY": "mock-okx-key-001",
    "OKX_SECRET": "mock-okx-secret-001",
    "OKX_PASSPHRASE": "mock-okx-pass-001",
    "UPBIT_KEY": "mock-upbit-key-001",
    "UPBIT_SECRET": "mock-upbit-secret-001",
    "BITGET_KEY": "mock-bitget-key-001",
    "BITGET_SECRET": "mock-bitget-secret-001",
    "BITGET_PASSPHRASE": "mock-bitget-pass-001",
}


class OfflineVenueBroker:
    """In-memory exchange simulation wrapped inside a real ccxt.<venue> client with offline markets."""

    def __init__(self, venue: str, *, step: str = "0.000001", min_cost: float = 5.0, price: float = 10000.0):
        self.venue = venue.upper()
        self.step = Decimal(step)
        self.min_cost = min_cost
        self.price = price
        self.balances = {"BTC": 1.0, "ETH": 5.0, "USDT": 100000.0, "KRW": 100_000_000.0, "USD": 100000.0}
        self.orders: dict[str, dict] = {}
        self.trades: dict[str, list[dict]] = {}
        self.calls: list[dict] = []
        self.defer_order = False
        self.omit_fee = False
        self.incomplete_trade = False
        self.buy_fill_override: Decimal | None = None
        self.buy_base_fee_override: Decimal | None = None
        self.sell_base_fee_override: Decimal | None = None
        self.create_order_hook = None
        self.fail_next_with = None

        cls_map = {
            "BINANCE": ccxt.binance,
            "BYBIT": ccxt.bybit,
            "OKX": ccxt.okx,
            "UPBIT": ccxt.upbit,
            "BITGET": ccxt.bitget,
        }
        client_cfg = {"apiKey": FAKE_KEYS[f"{self.venue}_KEY"], "secret": FAKE_KEYS[f"{self.venue}_SECRET"]}
        if f"{self.venue}_PASSPHRASE" in FAKE_KEYS:
            client_cfg["password"] = FAKE_KEYS[f"{self.venue}_PASSPHRASE"]
        self.client = cls_map[self.venue](client_cfg)

        markets = {}
        for sym in ("BTC/USDT", "ETH/USDT", "BTC/KRW", "ETH/BTC", "BTC/USD"):
            base, quote = sym.split("/")
            markets[sym] = {
                "id": sym.replace("/", ""),
                "symbol": sym,
                "base": base,
                "quote": quote,
                "spot": True,
                "contract": False,
                "linear": False,
                "precision": {"amount": float(self.step), "price": 0.01},
                "limits": {
                    "amount": {"min": float(self.step), "max": 1000.0},
                    "cost": {"min": float(min_cost), "max": 1e9},
                },
            }
        self.client.markets = markets
        self.client.markets_by_id = {m["id"]: [m] for m in markets.values()}

        broker = self

        def _market(symbol):
            return broker.client.markets[symbol]

        def _fetch_ticker(symbol):
            return {"last": broker.price, "bid": broker.price, "ask": broker.price}

        def _fetch_free_balance(*args, **kwargs):
            return dict(broker.balances)

        def _fetch_trading_fee(symbol):
            return {"taker": 0.001, "maker": 0.001}

        def _create_order(symbol, typ, side, amount, price=None, params=None):
            params = dict(params or {})
            if broker.create_order_hook is not None:
                broker.create_order_hook(symbol, typ, side, amount, price, params)
            if broker.fail_next_with is not None:
                exc = broker.fail_next_with
                broker.fail_next_with = None
                raise exc
            oid = f"{broker.venue.lower()}-ord-{len(broker.calls) + 1}"
            cid = params.get("newClientOrderId") or params.get("orderLinkId") or params.get("clOrdId") or params.get("identifier")
            q_dec = Decimal(str(amount))
            if side == "buy":
                filled = broker.buy_fill_override if broker.buy_fill_override is not None else (
                    Decimal("0.0118") if q_dec == Decimal("0.012") else q_dec
                )
                base_fee = broker.buy_base_fee_override if broker.buy_base_fee_override is not None else (
                    Decimal("0.00001") if q_dec == Decimal("0.012") else Decimal("0")
                )
            else:
                filled = q_dec
                base_fee = broker.sell_base_fee_override if broker.sell_base_fee_override is not None else Decimal("0")

            status = "open" if broker.defer_order else "closed"
            base, quote = symbol.split("/")
            order_rec = {
                "id": oid,
                "uuid": oid,
                "clientOrderId": cid,
                "identifier": cid,
                "symbol": symbol,
                "side": side,
                "type": typ,
                "status": status,
                "amount": float(q_dec),
                "filled": float(filled),
                "remaining": float(max(Decimal(0), q_dec - filled)),
                "price": float(broker.price),
                "average": float(broker.price),
                "cost": float(filled * Decimal(str(broker.price))),
                "info": {"orderQty": str(filled * Decimal(str(broker.price)))},
            }
            broker.orders[oid] = order_rec
            if cid:
                broker.orders[cid] = order_rec

            trade_amt = Decimal("0.001") if broker.incomplete_trade else filled
            if broker.omit_fee:
                fee_obj = None
            elif side == "buy":
                fee_obj = {"currency": base, "cost": str(base_fee)}
            else:
                if base_fee > 0:
                    fee_obj = {"currency": base, "cost": str(base_fee)}
                else:
                    fee_obj = {"currency": quote, "cost": "0.05"}
            broker.trades[oid] = [{
                "id": f"{oid}-t1",
                "order": oid,
                "symbol": symbol,
                "side": side,
                "amount": str(trade_amt),
                "price": str(broker.price),
                "fee": fee_obj,
            }]
            broker.calls.append({
                "oid": oid,
                "symbol": symbol,
                "type": typ,
                "side": side,
                "amount": Decimal(str(amount)),
                "price": price,
                "params": params,
            })
            return dict(order_rec)

        def _fetch_order(oid, symbol=None, params=None):
            if oid in broker.orders:
                return dict(broker.orders[oid])
            raise ccxt.OrderNotFound(f"not found: {oid}")

        def _fetch_order_trades(oid, symbol=None):
            return list(broker.trades.get(oid, []))

        def _fetch_open_orders(symbol=None):
            return [dict(o) for o in broker.orders.values() if o.get("status") == "open"]

        def _fetch_closed_orders(symbol=None):
            return [dict(o) for o in broker.orders.values() if o.get("status") in ("closed", "canceled", "expired")]

        self.client.has["fetchOrderTrades"] = True
        self.client.market = _market
        self.client.fetch_ticker = _fetch_ticker
        self.client.fetch_free_balance = _fetch_free_balance
        self.client.fetch_total_balance = _fetch_free_balance
        self.client.fetch_trading_fee = _fetch_trading_fee
        _create_order.__name__ = "create_order"
        self.client.create_order = _create_order
        self.client.fetch_order = _fetch_order
        self.client.fetch_order_trades = _fetch_order_trades
        self.client.fetch_my_trades = lambda sym=None: [t for ts in broker.trades.values() for t in ts if sym is None or t["symbol"] == sym]
        self.client.fetch_open_orders = _fetch_open_orders
        self.client.fetch_closed_orders = _fetch_closed_orders
        self.client.privateGetOrder = lambda p=None: dict(broker.orders[(p or {}).get("uuid") or (p or {}).get("identifier")])
        self.client.load_time_difference = lambda: 0
        self.client.close = lambda: None

    def make_bot(self):
        bot_cls = {"BINANCE": Binance, "BYBIT": Bybit, "OKX": Okx, "UPBIT": Upbit, "BITGET": Bitget}[self.venue]
        bot = bot_cls.__new__(bot_cls)
        bot.client = self.client
        bot.position_mode = "one-way"
        bot.order_info = None
        return bot


@pytest.fixture
def full_app(tmp_path, monkeypatch):
    """Wire real main.py, real Settings, real Safe Retry, real ManagedSpot/Worker, real LogMaker."""
    safe_retry.reset_reconciliation_state()
    if safe_retry._lock_file is not None:
        try:
            safe_retry._lock_file.close()
        except Exception:
            pass
        safe_retry._lock_file = None
    safe_retry._manager = None

    discord_events: list[dict] = []

    class FakeWebhook:
        def __init__(self, url):
            self.url = url

        def send(self, content=None, embed=None):
            discord_events.append({
                "content": content,
                "embed": getattr(embed, "to_dict", lambda: getattr(embed, "__dict__", None))() if embed else None,
            })

    st = schema.Settings(
        _env_file=None,
        PASSWORD=PASSWORD,
        WHITELIST=["testclient", "127.0.0.1"],
        MANAGED_SPOT_ENABLED=True,
        SAFE_RETRY_ENABLED=True,
        ORDER_RECONCILIATION_ENABLED=True,
        DUPLICATE_SIGNAL_PROTECTION=True,
        PERSIST_ORDER_STATE=True,
        UPBIT_SAFE_RETRY_ENABLED=True,
        RETRY_DISCORD_ALERTS=True,
        MAX_RETRY_ATTEMPTS=3,
        RETRY_BASE_DELAY=0.0,
        RETRY_MAX_DELAY=0.0,
        RETRY_JITTER_ENABLED=False,
        SAFE_RETRY_DB_PATH=str(tmp_path / "safe_orders.sqlite3"),
        VERIFIED_NOTIFICATIONS_DB_PATH=str(tmp_path / "notifications.sqlite3"),
        DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/123456789/synthetic-token",
        **FAKE_KEYS,
    )

    # Ensure OrderBase/HedgeData password validation uses our synthetic Settings (never disk .env).
    monkeypatch.setattr(schema, "Settings", lambda *a, **kw: st)
    util.settings = st
    sys.modules["exchange"].settings = st

    # Load real LogMaker without writing to repo ./log/poa.log.
    import loguru
    with patch.object(loguru.logger, "remove"), patch.object(loguru.logger, "add"):
        import dhooks
        monkeypatch.setattr(dhooks, "Webhook", FakeWebhook, raising=False)
        spec_lm = importlib.util.spec_from_file_location("exchange.utility.LogMaker", ROOT / "exchange/utility/LogMaker.py")
        logmaker = importlib.util.module_from_spec(spec_lm)
        spec_lm.loader.exec_module(logmaker)
    logmaker.hook = FakeWebhook(st.DISCORD_WEBHOOK_URL)

    for fn_name in (
        "log_message",
        "log_order_message",
        "log_error_message",
        "log_order_error_message",
        "log_alert_message",
        "print_alert_message",
        "log_validation_error_message",
    ):
        setattr(util, fn_name, getattr(logmaker, fn_name))
    sys.modules["exchange"].log_message = logmaker.log_message

    brokers = {v: OfflineVenueBroker(v) for v in ("BINANCE", "BYBIT", "OKX", "UPBIT", "BITGET")}
    monkeypatch.setattr(pre, "get_bot", lambda ex, kis=None: brokers[ex.upper()].make_bot())

    # Redirect Safe Retry reconciliation client pool to our offline brokers too.
    class FakeReconPool:
        def acquire_lease(self, exchange, is_futures=False):
            broker = brokers[str(exchange).upper()]

            class Lease:
                def __enter__(self):
                    return broker.client

                def __exit__(self, *a):
                    return False

            return Lease()

        def close(self, timeout=2.0):
            pass

    monkeypatch.setattr(safe_retry, "get_reconciliation_clients", lambda s: FakeReconPool())

    if "main" in sys.modules:
        main_mod = importlib.reload(sys.modules["main"])
    else:
        import main as main_mod

    main_mod.settings = st
    main_mod.get_bot = lambda ex, kis=None: brokers[ex.upper()].make_bot()
    main_mod.log_message = logmaker.log_message
    main_mod.log_order_message = logmaker.log_order_message
    main_mod.log_error_message = logmaker.log_error_message
    main_mod.log_order_error_message = logmaker.log_order_error_message
    main_mod.log_alert_message = logmaker.log_alert_message
    main_mod.print_alert_message = logmaker.print_alert_message
    main_mod.log_validation_error_message = logmaker.log_validation_error_message
    if "testclient" not in main_mod.whitelist:
        main_mod.whitelist.append("testclient")

    yield SimpleNamespace(
        main=main_mod,
        settings=st,
        brokers=brokers,
        discord=discord_events,
        logmaker=logmaker,
        tmp_path=tmp_path,
    )

    safe_retry.reset_reconciliation_state()
    if safe_retry._lock_file is not None:
        try:
            safe_retry._lock_file.close()
        except Exception:
            pass
        safe_retry._lock_file = None
    safe_retry._manager = None


def spot_minimal_payload(
    *,
    exchange="BINANCE",
    base="BTC",
    quote="USDT",
    reason="HL_ENTRY",
    amount="0.012",
    cycle="1",
    strategy="DualLong|AUTO1|FULLAPP",
    stage="ENTRY",
    password=PASSWORD,
    signal_sent_at=None,
):
    from datetime import datetime, timezone
    life = f"{strategy}|HL|1700000000|{cycle}"
    sig_stage = "SL|FULL" if reason in ("HL_SL", "HL_SL_GUARD", "LL_SL", "LL_SL_GUARD") else f"{reason}|{stage}"
    sent_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if signal_sent_at is None else signal_sent_at
    payload = {
        "password": password,
        "exchange": exchange,
        "base": base,
        "quote": quote,
        "side": "buy" if reason in ("HL_ENTRY", "LL_ENTRY") else "sell",
        "type": "market",
        "amount": amount,
        "strategy_id": strategy,
        "position_lifecycle_id": life,
        "signal_id": f"{life}|{sig_stage}",
        "order_name": f"{reason}|{life}|{stage}",
    }
    if sent_at is not None:
        payload["signal_sent_at"] = sent_at
    return payload


def wait_until(pred, timeout=6.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.05)
    raise AssertionError("Timed out waiting for background worker condition")


def test_full_app_legacy_routes_disabled_and_enabled(full_app):
    app_mod = full_app.main
    st = full_app.settings
    broker = full_app.brokers["BINANCE"]

    # 1. Fail-closed startup if MANAGED_SPOT_ENABLED=True without SAFE_RETRY_ENABLED=True
    st.MANAGED_SPOT_ENABLED = True
    st.SAFE_RETRY_ENABLED = False
    with pytest.raises(RuntimeError, match="Managed spot requires Safe Retry"):
        with TestClient(app_mod.app):
            pass

    # 2. MANAGED_SPOT_ENABLED=False, SAFE_RETRY_ENABLED=False: both "/" and "/order" run Legacy cleanly
    st.MANAGED_SPOT_ENABLED = False
    with TestClient(app_mod.app) as client:
        for url in ("/", "/order"):
            r = client.post(
                url,
                json={
                    "password": PASSWORD,
                    "exchange": "BINANCE",
                    "base": "BTC",
                    "quote": "USDT",
                    "side": "buy",
                    "amount": 0.012,
                },
            )
            assert r.status_code == 200 and r.json() == {"result": "success"}
        assert len(broker.calls) == 2
        assert client.post("/order", json=spot_minimal_payload()).status_code == 503

    # 3. MANAGED_SPOT_ENABLED=True + SAFE_RETRY_ENABLED=True: non-overlapping Legacy runs cleanly
    st.MANAGED_SPOT_ENABLED = True
    st.SAFE_RETRY_ENABLED = True
    with TestClient(app_mod.app) as client:
        r_eth = client.post(
            "/",
            json={
                "password": PASSWORD,
                "exchange": "BINANCE",
                "base": "ETH",
                "quote": "USDT",
                "side": "buy",
                "amount": 0.05,
                "signal_id": "legacy-eth-1",
            },
        )
        assert r_eth.status_code == 200 and r_eth.json() == {"result": "success"}
        assert broker.calls[-1]["symbol"] == "ETH/USDT"


def test_full_app_spot_minimal_json_auth_and_schema(full_app):
    app_mod = full_app.main
    broker = full_app.brokers["BINANCE"]

    with TestClient(app_mod.app) as client:
        # Wrong password -> 422
        assert client.post("/order", json=spot_minimal_payload(password="wrong-pw")).status_code == 422
        # Unapproved public IP -> 403 via middleware
        client_pub = TestClient(app_mod.app, client=("8.8.8.8", 44321))
        assert client_pub.post("/order", json=spot_minimal_payload()).status_code == 403
        # Malformed lifecycle -> 409 (never falls through to Legacy)
        bad = spot_minimal_payload()
        bad["position_lifecycle_id"] = "not-matching-strategy"
        assert client.post("/order", json=bad).status_code == 409
        assert not broker.calls


@pytest.mark.parametrize("venue", ["BINANCE", "BYBIT", "OKX", "UPBIT"])
def test_full_app_four_venues_exact_quantity_lifecycle(full_app, venue):
    app_mod = full_app.main
    broker = full_app.brokers[venue]
    quote = "KRW" if venue == "UPBIT" else "USDT"

    with TestClient(app_mod.app) as client:
        entry_p = spot_minimal_payload(exchange=venue, quote=quote, reason="HL_ENTRY", amount="0.012", stage="ENTRY")
        r1 = client.post("/", json=entry_p)
        assert r1.status_code == 202
        assert r1.json()["state"] == "QUEUED"

        # Wait for real startup background worker.run() to process & settle entry
        wait_until(lambda: client.post("/order", json=entry_p).status_code == 200)
        assert client.post("/order", json=entry_p).json()["state"] == "SETTLED"

        # 50% partial TP -> 0.005895 BTC
        tp_p = spot_minimal_payload(exchange=venue, quote=quote, reason="HL_TP_PARTIAL", amount="0.006", stage="INITIAL")
        assert client.post("/order", json=tp_p).status_code == 202
        wait_until(lambda: len(broker.calls) == 2)

        # Remaining SL -> 0.005895 BTC -> final remaining 0 (CLOSED)
        sl_p = spot_minimal_payload(exchange=venue, quote=quote, reason="HL_SL", amount="0.006", stage="STEP1")
        assert client.post("/order", json=sl_p).status_code == 202
        wait_until(lambda: len(broker.calls) == 3)

        def _closed():
            with safe_retry.get_manager(full_app.settings).store.connect() as c:
                row = c.execute("SELECT state, remaining FROM managed_spot_positions").fetchone()
                locks = c.execute("SELECT * FROM safe_locks").fetchall()
                return row is not None and row[0] == "CLOSED" and Decimal(row[1]) == 0 and locks == []

        wait_until(_closed)

    assert [c["amount"] for c in broker.calls] == [Decimal("0.012"), Decimal("0.005895"), Decimal("0.005895")]
    assert [c["side"] for c in broker.calls] == ["buy", "sell", "sell"]
    assert broker.calls[0]["price"] == (broker.price if venue in ("BYBIT", "UPBIT") else None)
    if venue == "OKX":
        assert broker.calls[0]["params"].get("tgtCcy") == "base_ccy"
    key_name = {"BINANCE": "newClientOrderId", "BYBIT": "orderLinkId", "OKX": "clOrdId", "UPBIT": "identifier"}[venue]
    assert len({c["params"][key_name] for c in broker.calls}) == 3


def test_full_app_base_sell_fee_truncation_and_min_notional(full_app):
    app_mod = full_app.main

    # 1. Base-asset sell fee deducted from remaining on partial, then remaining closes cleanly
    broker = full_app.brokers["BINANCE"]
    with TestClient(app_mod.app) as client:
        assert client.post("/order", json=spot_minimal_payload(cycle="fee1")).status_code == 202
        wait_until(lambda: len(broker.calls) == 1)
        broker.sell_base_fee_override = Decimal("0.000005")
        assert client.post(
            "/order", json=spot_minimal_payload(cycle="fee1", reason="HL_TP_PARTIAL", amount="0.006", stage="INITIAL")
        ).status_code == 202
        wait_until(lambda: len(broker.calls) == 2)

        def _after_partial():
            with safe_retry.get_manager(full_app.settings).store.connect() as c:
                row = c.execute("SELECT state, remaining FROM managed_spot_positions").fetchone()
                return row is not None and row[0] == "OPEN" and Decimal(row[1]) == Decimal("0.005890")

        wait_until(_after_partial)
        broker.sell_base_fee_override = Decimal("0")
        assert client.post("/order", json=spot_minimal_payload(cycle="fee1", reason="HL_SL", amount="0.006")).status_code == 202
        wait_until(lambda: len(broker.calls) == 3)

        def _closed_fee1():
            with safe_retry.get_manager(full_app.settings).store.connect() as c:
                row = c.execute("SELECT state, remaining FROM managed_spot_positions").fetchone()
                return row is not None and row[0] == "CLOSED" and Decimal(row[1]) == 0

        wait_until(_closed_fee1)
    assert broker.calls[2]["amount"] == Decimal("0.005890")

    # 2. Min notional skips partial without stranding SL (even with SL q=0.012 > tv=0.006!)
    broker_byb = OfflineVenueBroker("BYBIT", step="0.00001", min_cost=80.0, price=10000.0)
    full_app.brokers["BYBIT"] = broker_byb
    with TestClient(app_mod.app) as client:
        assert client.post("/order", json=spot_minimal_payload(exchange="BYBIT", cycle="dust1")).status_code == 202
        wait_until(lambda: len(broker_byb.calls) == 1)
        assert client.post(
            "/order", json=spot_minimal_payload(exchange="BYBIT", cycle="dust1", reason="HL_TP_PARTIAL", amount="0.006", stage="INITIAL")
        ).status_code == 202
        assert client.post(
            "/order", json=spot_minimal_payload(exchange="BYBIT", cycle="dust1", reason="HL_SL", amount="0.012")
        ).status_code == 202
        wait_until(lambda: len(broker_byb.calls) == 2)

        def _closed_byb():
            with safe_retry.get_manager(full_app.settings).store.connect() as c:
                rows = c.execute(
                    "SELECT p.state, p.remaining FROM managed_spot_positions p JOIN managed_spot_routes r ON r.position=p.id WHERE r.exchange='BYBIT'"
                ).fetchall()
                return len(rows) == 1 and rows[0][0] == "CLOSED" and Decimal(rows[0][1]) == 0

        wait_until(_closed_byb)
    assert broker_byb.calls[1]["amount"] == Decimal("0.01179")

    # 3. Precision truncation dust remainder (0.011795 held, step 0.00001 -> sells 0.01179, leaves 0.000005 -> REVIEW)
    broker_okx = OfflineVenueBroker("OKX", step="0.00001", min_cost=5.0, price=10000.0)
    broker_okx.buy_fill_override = Decimal("0.01180")
    broker_okx.buy_base_fee_override = Decimal("0.000005")
    full_app.brokers["OKX"] = broker_okx
    with TestClient(app_mod.app) as client:
        assert client.post("/order", json=spot_minimal_payload(exchange="OKX", cycle="dust2")).status_code == 202
        wait_until(lambda: len(broker_okx.calls) == 1)
        assert client.post("/order", json=spot_minimal_payload(exchange="OKX", cycle="dust2", reason="HL_SL", amount="0.012")).status_code == 202
        wait_until(lambda: len(broker_okx.calls) == 2)

        def _review_dust():
            with safe_retry.get_manager(full_app.settings).store.connect() as c:
                rows = c.execute(
                    "SELECT p.state, p.remaining FROM managed_spot_positions p JOIN managed_spot_routes r ON r.position=p.id WHERE r.exchange='OKX'"
                ).fetchall()
                return len(rows) == 1 and rows[0][0] == "REVIEW" and Decimal(rows[0][1]) == Decimal("0.000005")

        wait_until(_review_dust)
    assert broker_okx.calls[1]["amount"] == Decimal("0.01179")

    # 4. Base-asset sell fee on full exit exceeding remaining -> OVERSELL_EVIDENCE blocks without blind retry
    broker_up = OfflineVenueBroker("UPBIT", step="0.000001", min_cost=5000.0, price=100000000.0)
    full_app.brokers["UPBIT"] = broker_up
    with TestClient(app_mod.app) as client:
        assert client.post("/order", json=spot_minimal_payload(exchange="UPBIT", quote="KRW", cycle="overfee1")).status_code == 202
        wait_until(lambda: len(broker_up.calls) == 1)
        broker_up.sell_base_fee_override = Decimal("0.00001")
        assert client.post("/order", json=spot_minimal_payload(exchange="UPBIT", quote="KRW", cycle="overfee1", reason="HL_SL", amount="0.012")).status_code == 202
        wait_until(lambda: len(broker_up.calls) == 2)
        time.sleep(1.2)
    assert len(broker_up.calls) == 2  # Never auto-resubmits!


def test_full_app_duplicate_signal_and_restart_dedup(full_app):
    from exchange.managed_spot_worker import GATE

    app_mod = full_app.main
    broker = full_app.brokers["BINANCE"]
    p = spot_minimal_payload(cycle="dup1")

    with TestClient(app_mod.app) as client:
        with GATE:
            r1 = client.post("/order", json=p)
            assert r1.status_code == 202
            assert client.post("/", json=p).json() == r1.json()
        wait_until(lambda: client.post("/order", json=p).status_code == 200)
        assert client.post("/order", json=spot_minimal_payload(cycle="dup1", amount="0.015")).status_code == 409

    # Shutdown completed; restart app against same SQLite DB and replay same signal_id
    with TestClient(app_mod.app) as client:
        r_after = client.post("/order", json=p)
        assert r_after.status_code == 200 and r_after.json()["state"] == "SETTLED"
        time.sleep(1.2)
    assert len(broker.calls) == 1


def test_full_app_concurrent_sl_during_in_flight_entry(full_app):
    app_mod = full_app.main
    broker = full_app.brokers["BINANCE"]
    entered = threading.Event()
    release = threading.Event()

    def slow_hook(symbol, typ, side, amount, price, params):
        if side == "buy":
            entered.set()
            assert release.wait(5)

    broker.create_order_hook = slow_hook

    with TestClient(app_mod.app) as client:
        assert client.post("/order", json=spot_minimal_payload(cycle="conc1")).status_code == 202
        assert entered.wait(5), "background worker did not begin slow entry"
        r_sl = client.post("/order", json=spot_minimal_payload(cycle="conc1", reason="HL_SL", amount="0.012"))
        assert r_sl.status_code == 202 and r_sl.json()["state"] == "QUEUED"
        release.set()
        wait_until(lambda: len(broker.calls) == 2)
    assert [c["side"] for c in broker.calls] == ["buy", "sell"]


def test_full_app_stale_lifecycle_and_unsent_entry_canceled(full_app):
    app_mod = full_app.main
    broker = full_app.brokers["BINANCE"]

    with TestClient(app_mod.app) as client:
        assert client.post("/order", json=spot_minimal_payload(cycle="old1", reason="HL_SL")).status_code == 409
        assert client.post("/order", json=spot_minimal_payload(cycle="old1", reason="HL_ENTRY")).status_code == 409

        from exchange.managed_spot_worker import GATE
        with GATE:
            r_e = client.post("/order", json=spot_minimal_payload(cycle="cancel1", reason="HL_ENTRY"))
            r_x = client.post("/order", json=spot_minimal_payload(cycle="cancel1", reason="HL_SL"))
            assert r_e.status_code == 202 and r_x.status_code == 409
        time.sleep(1.2)
    assert not broker.calls


def test_full_app_lost_response_missing_fee_and_insufficient_balance(full_app):
    app_mod = full_app.main
    broker = full_app.brokers["BINANCE"]

    broker.omit_fee = True
    orig_create = broker.client.create_order

    def _lost_once(symbol, typ, side, amount, price=None, params=None):
        if side == "buy" and not broker.orders:
            orig_create(symbol, typ, side, amount, price, params)
            raise ccxt.RequestTimeout("simulated lost response")
        return orig_create(symbol, typ, side, amount, price, params)

    _lost_once.__name__ = "create_order"
    broker.client.create_order = _lost_once

    with TestClient(app_mod.app) as client:
        assert client.post("/order", json=spot_minimal_payload(cycle="lost1")).status_code == 202
        wait_until(lambda: len(broker.calls) == 1)
        assert client.post("/order", json=spot_minimal_payload(cycle="lost1", reason="HL_SL")).status_code == 202
        time.sleep(1.3)
        assert len(broker.calls) == 1

        broker.trades["binance-ord-1"][0]["fee"] = {"currency": "BTC", "cost": "0.00001"}
        wait_until(lambda: len(broker.calls) == 2)
    assert [c["side"] for c in broker.calls] == ["buy", "sell"]
    assert broker.calls[1]["amount"] == Decimal("0.01179")

    broker2 = OfflineVenueBroker("BYBIT")
    broker2.balances["USDT"] = 0.0
    full_app.brokers["BYBIT"] = broker2
    with TestClient(app_mod.app) as client:
        r = client.post("/order", json=spot_minimal_payload(exchange="BYBIT", cycle="insuff1"))
        assert r.status_code == 202

        def _rejected():
            with safe_retry.get_manager(full_app.settings).store.connect() as c:
                return c.execute("SELECT state FROM managed_spot_positions WHERE state='REJECTED'").fetchone() is not None

        wait_until(_rejected)
    assert not broker2.calls


def test_full_app_multi_strategy_isolation(full_app):
    app_mod = full_app.main
    broker = full_app.brokers["BINANCE"]

    with TestClient(app_mod.app) as client:
        assert client.post("/order", json=spot_minimal_payload(strategy="DualLong|AUTO1|STRAT_A", cycle="1")).status_code == 202
        wait_until(lambda: len(broker.calls) == 1)
        assert client.post("/order", json=spot_minimal_payload(strategy="DualLong|AUTO1|STRAT_B", cycle="1")).status_code == 202
        wait_until(lambda: len(broker.calls) == 2)

        broker.balances["BTC"] = 0.020
        assert client.post("/order", json=spot_minimal_payload(strategy="DualLong|AUTO1|STRAT_A", reason="HL_SL", cycle="1")).status_code == 202
        time.sleep(1.3)
        assert len(broker.calls) == 2

        broker.balances["BTC"] = 0.02358
        wait_until(lambda: len(broker.calls) == 3)

        def _checked():
            with safe_retry.get_manager(full_app.settings).store.connect() as c:
                rows = c.execute("SELECT state, remaining FROM managed_spot_positions").fetchall()
                states = sorted((r[0], Decimal(r[1])) for r in rows)
                return states == [("CLOSED", Decimal("0")), ("OPEN", Decimal("0.01179"))]

        wait_until(_checked)
    assert broker.calls[2]["amount"] == Decimal("0.01179")


def test_full_app_invalid_partial_does_not_strand_sl(full_app):
    app_mod = full_app.main
    broker = full_app.brokers["BINANCE"]

    with TestClient(app_mod.app) as client:
        assert client.post("/order", json=spot_minimal_payload(cycle="invp1")).status_code == 202
        wait_until(lambda: len(broker.calls) == 1)
        assert client.post(
            "/order", json=spot_minimal_payload(cycle="invp1", reason="HL_TP_PARTIAL", amount="0.012", stage="INITIAL")
        ).status_code == 202
        assert client.post("/order", json=spot_minimal_payload(cycle="invp1", reason="HL_SL", amount="0.012")).status_code == 202
        wait_until(lambda: len(broker.calls) == 2)
    assert broker.calls[1]["amount"] == Decimal("0.01179")


def test_full_app_discord_alerts_legacy_and_managed(full_app):
    app_mod = full_app.main
    st = full_app.settings
    broker = full_app.brokers["BINANCE"]

    st.MANAGED_SPOT_ENABLED = False
    st.SAFE_RETRY_ENABLED = False
    with TestClient(app_mod.app) as client:
        r_ok = client.post(
            "/order",
            json={
                "password": PASSWORD,
                "exchange": "BINANCE",
                "base": "ETH",
                "quote": "USDT",
                "side": "buy",
                "amount": 0.05,
                "order_name": "LegacyEntry",
            },
        )
        assert r_ok.status_code == 200
        broker.fail_next_with = RuntimeError("simulated legacy failure")
        r_err = client.post(
            "/order",
            json={
                "password": PASSWORD,
                "exchange": "BINANCE",
                "base": "ETH",
                "quote": "USDT",
                "side": "sell",
                "amount": 0.05,
            },
        )
        assert r_err.status_code == 200 and r_err.json() is None

    assert any(d.get("embed") is not None for d in full_app.discord)

    full_app.discord.clear()
    st.MANAGED_SPOT_ENABLED = True
    st.SAFE_RETRY_ENABLED = True
    with TestClient(app_mod.app) as client:
        assert client.post("/order", json=spot_minimal_payload(cycle="alert1")).status_code == 202
        wait_until(lambda: any("[MANAGED SPOT] FILL_SETTLED" in (d.get("content") or "") for d in full_app.discord))

    serialized = json.dumps(full_app.discord)
    assert "[MANAGED SPOT] FILL_SETTLED" in serialized
    assert "[SAFE RETRY]" in serialized
    for secret in (PASSWORD, FAKE_KEYS["BINANCE_KEY"], FAKE_KEYS["BINANCE_SECRET"], "synthetic-token"):
        assert secret not in serialized


def test_full_app_bitget_managed_rejected_and_legacy_preserved(full_app):
    app_mod = full_app.main
    st = full_app.settings
    broker = full_app.brokers["BITGET"]

    with TestClient(app_mod.app) as client:
        r = client.post("/order", json=spot_minimal_payload(exchange="BITGET", cycle="bg1"))
        assert r.status_code == 409 and r.json()["code"] == "UNSUPPORTED_MANAGED_ORDER"
    assert not broker.calls

    st.MANAGED_SPOT_ENABLED = False
    st.SAFE_RETRY_ENABLED = False
    with TestClient(app_mod.app) as client:
        for url in ("/", "/order"):
            r = client.post(
                url,
                json={
                    "password": PASSWORD,
                    "exchange": "BITGET",
                    "base": "BTC",
                    "quote": "USDT",
                    "side": "buy",
                    "amount": 0.01,
                },
            )
            assert r.status_code == 200 and r.json() == {"result": "success"}
    assert len(broker.calls) == 2


def test_full_app_real_subprocess_restart_and_queue_restore(tmp_path):
    """Launch two completely independent OS processes running real uvicorn + main.py (no harness/conftest)."""
    db_path = tmp_path / "restart_safe.sqlite3"
    notif_db = tmp_path / "restart_notif.sqlite3"
    local_store_db = tmp_path / "local_store.db"
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(ROOT),
        "PASSWORD": PASSWORD,
        "WHITELIST": '["127.0.0.1"]',
        "MANAGED_SPOT_ENABLED": "true",
        "SAFE_RETRY_ENABLED": "true",
        "ORDER_RECONCILIATION_ENABLED": "true",
        "DUPLICATE_SIGNAL_PROTECTION": "true",
        "PERSIST_ORDER_STATE": "true",
        "UPBIT_SAFE_RETRY_ENABLED": "true",
        "SAFE_RETRY_DB_PATH": str(db_path),
        "VERIFIED_NOTIFICATIONS_DB_PATH": str(notif_db),
        "BINANCE_KEY": FAKE_KEYS["BINANCE_KEY"],
        "BINANCE_SECRET": FAKE_KEYS["BINANCE_SECRET"],
        "DISCORD_WEBHOOK_URL": "",
    }

    common_bootstrap = f"""
import asyncio, json, os, socket, sqlite3, sys, threading, time, urllib.request
from decimal import Decimal
from pathlib import Path
import uvicorn

os.chdir({repr(str(tmp_path))})
(Path({repr(str(tmp_path))}) / "log").mkdir(exist_ok=True)
_orig_connect = sqlite3.connect
def _safe_connect(target, *a, **kw):
    if Path(str(target)).name == "store.db":
        target = {repr(str(local_store_db))}
    return _orig_connect(target, *a, **kw)
sqlite3.connect = _safe_connect

import ccxt
from exchange.binance import Binance

class ChildClient:
    apiKey = {repr(FAKE_KEYS["BINANCE_KEY"])}
    has = {{"fetchOrderTrades": True}}
    options = {{"defaultType": "spot"}}
    def __init__(self, block_sell=False, oid_prefix="p1"):
        self.block_sell = block_sell
        self.oid_prefix = oid_prefix
        self.orders = {{}}
        self.trades = {{}}
        self.calls = []
    def market(self, s):
        return {{"id": "BTCUSDT", "symbol": s, "base": "BTC", "quote": "USDT", "spot": True, "contract": False, "precision": {{"amount": 1e-6}}, "limits": {{"amount": {{"min": 1e-6}}, "cost": {{"min": 5.0}}}}}}
    def amount_to_precision(self, s, q):
        c = ccxt.binance(); c.markets = {{s: self.market(s)}}
        return c.amount_to_precision(s, str(q))
    def fetch_ticker(self, s):
        return {{"last": 10000.0}}
    def fetch_free_balance(self):
        return {{"BTC": 1.0, "USDT": 100000.0}}
    def create_order(self, s, t, side, q, price, params):
        if side == "sell" and self.block_sell:
            raise AssertionError("sell must not run in phase1")
        oid = f"{{self.oid_prefix}}-{{len(self.calls)+1}}"
        filled = Decimal("0.0118") if side == "buy" else Decimal(str(q))
        self.calls.append((side, Decimal(str(q))))
        rec = {{"id": oid, "symbol": s, "side": side, "status": "closed", "filled": float(filled)}}
        self.orders[oid] = rec
        self.trades[oid] = [{{"id": oid + "-t", "order": oid, "symbol": s, "side": side, "amount": str(filled), "fee": {{"currency": "BTC" if side == "buy" else "USDT", "cost": "0.00001"}}}}]
        return rec
    def fetch_order(self, oid, s, *a):
        return self.orders[oid]
    def fetch_order_trades(self, oid, s):
        return self.trades[oid]

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

def post_json(port, path, payload):
    req = urllib.request.Request(
        f"http://127.0.0.1:{{port}}{{path}}",
        data=json.dumps(payload).encode(),
        headers={{"Content-Type": "application/json"}},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode())

def get_hi(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{{port}}/hi", timeout=2) as resp:
        return resp.status, json.loads(resp.read().decode())
"""

    phase1 = common_bootstrap + f"""
import main
from datetime import datetime, timezone
client_obj = ChildClient(block_sell=True)
bot = Binance.__new__(Binance); bot.client = client_obj; bot.position_mode = "one-way"
main.get_bot = lambda *a: bot

now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
entry = {{
    "password": {repr(PASSWORD)},
    "exchange": "BINANCE", "base": "BTC", "quote": "USDT", "side": "buy", "type": "market", "amount": "0.012",
    "strategy_id": "DualLong|AUTO1|PROC", "position_lifecycle_id": "DualLong|AUTO1|PROC|HL|1|1",
    "signal_id": "DualLong|AUTO1|PROC|HL|1|1|HL_ENTRY|ENTRY", "order_name": "HL_ENTRY|DualLong|AUTO1|PROC|HL|1|1|ENTRY",
    "signal_sent_at": now_iso,
}}
sl = {{
    "password": {repr(PASSWORD)},
    "exchange": "BINANCE", "base": "BTC", "quote": "USDT", "side": "sell", "type": "market", "amount": "0.012",
    "strategy_id": "DualLong|AUTO1|PROC", "position_lifecycle_id": "DualLong|AUTO1|PROC|HL|1|1",
    "signal_id": "DualLong|AUTO1|PROC|HL|1|1|SL|FULL", "order_name": "HL_SL|DualLong|AUTO1|PROC|HL|1|1|STEP1",
    "signal_sent_at": now_iso,
}}

port = free_port()
srv = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=port, log_level="warning"))
t = threading.Thread(target=srv.run, daemon=True)
t.start()
for _ in range(100):
    try:
        if get_hi(port) == (200, "hi!!"):
            break
    except Exception:
        time.sleep(0.05)

code, body = post_json(port, "/order", entry)
assert code == 202, (code, body)
for _ in range(100):
    st_code, st_body = post_json(port, "/order", entry)
    if st_code == 200:
        break
    time.sleep(0.05)
assert st_code == 200 and st_body["state"] == "SETTLED", (st_code, st_body)

# Hold GATE while enqueuing SL and initiating clean shutdown so SL stays QUEUED in SQLite across restart!
from exchange.managed_spot_worker import GATE
with GATE:
    sl_code, sl_body = post_json(port, "/", sl)
    assert sl_code == 202 and sl_body["state"] == "QUEUED"
    srv.should_exit = True
t.join(timeout=15)
assert not t.is_alive()
assert client_obj.calls == [("buy", Decimal("0.012"))]
"""

    phase2 = common_bootstrap + f"""
import main
from datetime import datetime, timezone
client_obj = ChildClient(block_sell=False, oid_prefix="p2")
bot = Binance.__new__(Binance); bot.client = client_obj; bot.position_mode = "one-way"
main.get_bot = lambda *a: bot

now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
entry = {{
    "password": {repr(PASSWORD)},
    "exchange": "BINANCE", "base": "BTC", "quote": "USDT", "side": "buy", "type": "market", "amount": "0.012",
    "strategy_id": "DualLong|AUTO1|PROC", "position_lifecycle_id": "DualLong|AUTO1|PROC|HL|1|1",
    "signal_id": "DualLong|AUTO1|PROC|HL|1|1|HL_ENTRY|ENTRY", "order_name": "HL_ENTRY|DualLong|AUTO1|PROC|HL|1|1|ENTRY",
    "signal_sent_at": now_iso,
}}

port = free_port()
srv = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=port, log_level="warning"))
t = threading.Thread(target=srv.run, daemon=True)
t.start()
for _ in range(100):
    try:
        if get_hi(port) == (200, "hi!!"):
            break
    except Exception:
        time.sleep(0.05)

# Duplicate entry replay must be 200 SETTLED and never re-buy
r_code, r_body = post_json(port, "/order", entry)
assert r_code == 200 and r_body["state"] == "SETTLED", (r_code, r_body)

# Background worker spawned by startup() restores queued SL + 0.01179 balance and closes!
for _ in range(120):
    with sqlite3.connect({repr(str(db_path))}) as c:
        row = c.execute("SELECT state, remaining FROM managed_spot_positions").fetchone()
    if row is not None and row[0] == "CLOSED" and Decimal(row[1]) == 0:
        break
    time.sleep(0.05)
assert row is not None and row[0] == "CLOSED" and Decimal(row[1]) == 0, row
srv.should_exit = True
t.join(timeout=15)
assert not t.is_alive()
assert client_obj.calls == [("sell", Decimal("0.01179"))], client_obj.calls
"""

    p1 = subprocess.run([sys.executable, "-c", phase1], env=env, capture_output=True, text=True, timeout=60)
    assert p1.returncode == 0, f"Phase 1 failed:\nSTDOUT:\n{p1.stdout}\nSTDERR:\n{p1.stderr}"
    p2 = subprocess.run([sys.executable, "-c", phase2], env=env, capture_output=True, text=True, timeout=60)
    assert p2.returncode == 0, f"Phase 2 failed:\nSTDOUT:\n{p2.stdout}\nSTDERR:\n{p2.stderr}"
    assert not (ROOT / "store.db").exists()

