"""Comprehensive Dual Long V1.1.5 Managed Spot integration & P0/P1 verification suite.

Reuses full main.py FastAPI app, Settings, MarketOrder, OrderRequest, real safe_retry Store/Manager,
ManagedSpot, ManagedSafeAdapter, Worker, managed_spot_alerts, and managed_spot_cli offline.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import sys

from fastapi.testclient import TestClient
import pytest

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for p in (str(TESTS_DIR), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from harness import setup  # noqa: E402

setup()

from exchange import managed_spot_cli as cli  # noqa: E402
from exchange import safe_retry  # noqa: E402
from exchange.managed_spot import ManagedError, ManagedSpot, parse_strategy_metadata, parse_utc_iso8601  # noqa: E402
from exchange.managed_spot_alerts import send_managed_alert  # noqa: E402
from exchange.managed_spot_venues import classify_venue_error, normalize_order_status  # noqa: E402
from exchange.managed_spot_worker import GATE, Worker, account_id, compute_safe_id  # noqa: E402
from test_managed_spot_full_app_integration import (  # noqa: E402
    FAKE_KEYS,
    PASSWORD,
    OfflineVenueBroker,
    full_app,
    spot_minimal_payload,
    wait_until,
)


def _utc_iso(offset_seconds: float = 0.0) -> str:
    dt = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _render_v115_template(
    *,
    amount: str,
    signal_sent_at: str | None,
    exchange: str = "BINANCE",
    base: str = "BTC",
    quote: str = "USDT",
    side: str = "buy",
    strategy_id: str = "DualLong|AUTO1|MAIN|instance=instA|percent_mode=equity",
    lifecycle_leg: str = "HL",
    cycle: str = "101",
    reason: str = "HL_ENTRY",
    stage: str = "ENTRY",
    exit_type: str | None = None,
    password: str = PASSWORD,
) -> dict:
    life = f"{strategy_id}|{lifecycle_leg}|1700001000|{cycle}"
    sig_stage = "SL|FULL" if reason in ("HL_SL", "HL_SL_GUARD", "LL_SL", "LL_SL_GUARD") else f"{reason}|{stage}"
    alert_parts = {
        "password": password,
        "exchange": exchange,
        "base": base,
        "quote": quote,
        "type": "market",
        "side": side,
        "strategy_id": strategy_id,
        "position_lifecycle_id": life,
        "signal_id": f"{life}|{sig_stage}",
        "order_name": f"{reason}|{life}|{stage}",
    }
    if exit_type is not None:
        alert_parts["exit_type"] = exit_type
    inner = json.dumps(alert_parts)[1:-1]
    if signal_sent_at is None:
        raw_text = f'{{"amount":"{amount}",{inner}}}'
    else:
        raw_text = f'{{"amount":"{amount}","signal_sent_at":"{signal_sent_at}",{inner}}}'
    return json.loads(raw_text)


# ---------------------------------------------------------------------------
# 1 & 2. 5-Venue Mock E2E + V1.1.5 Real JSON Template -> HTTP -> Ledger -> Discord
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("venue", ["BINANCE", "BYBIT", "OKX", "UPBIT", "BITGET"])
def test_v115_five_venue_e2e_template_and_discord(full_app, venue):
    app_mod = full_app.main
    st = full_app.settings
    st.MANAGED_SPOT_BITGET_ENABLED = True
    broker = full_app.brokers[venue]
    quote = "KRW" if venue == "UPBIT" else "USDT"
    if venue == "UPBIT":
        broker.price = 100_000_000.0
    if venue == "BITGET":
        # CCXT 4.4.20 Bitget spot uses fetchMyTrades, not fetchOrderTrades, and requires price on market buy
        broker.client.has["fetchOrderTrades"] = False
        broker.client.options["createMarketBuyOrderRequiresPrice"] = True

    strat = f"DualLong|AUTO1|instance={venue.lower()}|percent_mode=equity"
    buy_payload = _render_v115_template(
        amount="0.012",
        signal_sent_at=_utc_iso(-2),
        exchange=venue,
        quote=quote,
        side="buy",
        strategy_id=strat,
        cycle="v115e2e",
        reason="HL_ENTRY",
        stage="ENTRY",
    )
    tp_payload = _render_v115_template(
        amount="0.006",
        signal_sent_at=_utc_iso(-1),
        exchange=venue,
        quote=quote,
        side="sell",
        strategy_id=strat,
        cycle="v115e2e",
        reason="HL_TP_PARTIAL",
        stage="TP1",
        exit_type="TP",
    )
    sl_payload = _render_v115_template(
        amount="0.012",
        signal_sent_at=_utc_iso(0),
        exchange=venue,
        quote=quote,
        side="sell",
        strategy_id=strat,
        cycle="v115e2e",
        reason="HL_SL",
        stage="SL1",
        exit_type="SL",
    )

    # Check price improvement on exit -> positive realized PnL verified in Discord alert
    with TestClient(app_mod.app) as client:
        assert client.post("/order", json=buy_payload).status_code == 202
        wait_until(lambda: len(broker.calls) == 1)
        assert client.post("/order", json=tp_payload).status_code == 202
        wait_until(lambda: len(broker.calls) == 2)
        broker.price = broker.price * 1.1
        assert client.post("/order", json=sl_payload).status_code == 202
        wait_until(lambda: len(broker.calls) == 3)
        wait_until(lambda: len([d for d in full_app.discord if "[MANAGED SPOT] FILL_SETTLED" in (d.get("content") or "")]) >= 3)

    assert [c["amount"] for c in broker.calls] == [Decimal("0.012"), Decimal("0.005895"), Decimal("0.005895")]
    if venue == "BITGET":
        buy_call = broker.calls[0]
        sell_call = broker.calls[1]
        assert buy_call["price"] == 10000.0
        assert sell_call["price"] is None
        assert "clientOid" in buy_call["params"] and len(buy_call["params"]["clientOid"]) == 32

    with safe_retry.get_manager(st).store.connect() as c:
        pos = c.execute("SELECT state, remaining FROM managed_spot_positions").fetchone()
        assert pos == ("CLOSED", "0.000000")
        notifs = c.execute("SELECT COUNT(*) FROM managed_spot_notifications WHERE sent_at IS NOT NULL").fetchone()[0]
        assert notifs == 3

    embeds = [d["embed"] for d in full_app.discord if d.get("embed") and "실체결" in (d["embed"].get("description") or "")]
    assert len(embeds) == 3
    descs = [e["description"] for e in embeds]
    assert any("실현손익 (실체결):" in txt and "HL_SL (SL)" in txt and f"instance={venue.lower()}" in txt for txt in descs)
    assert all(f"거래소: {venue}" in txt for txt in descs)


def test_v115_bitget_optin_disabled_vs_enabled_and_ccxt_rules(full_app):
    app_mod = full_app.main
    st = full_app.settings
    broker = full_app.brokers["BITGET"]

    # Default disabled -> Bitget managed rejected (409), zero calls, no Legacy fallback
    assert st.MANAGED_SPOT_BITGET_ENABLED is False
    with TestClient(app_mod.app) as client:
        r = client.post("/order", json=spot_minimal_payload(exchange="BITGET", cycle="bgdis"))
        assert r.status_code == 409 and r.json()["code"] == "UNSUPPORTED_MANAGED_ORDER"
    assert not broker.calls

    # Verify CCXT Bitget error & status normalizations
    import ccxt
    assert classify_venue_error("BITGET", ccxt.InsufficientFunds("bitget low")) == "fatal"
    assert classify_venue_error("BITGET", ccxt.RateLimitExceeded("bitget rl")) == "rate"
    assert classify_venue_error("BITGET", ccxt.InvalidNonce("bitget ts")) == "clock"
    assert classify_venue_error("BITGET", ccxt.RequestTimeout("bitget to")) == "unknown"
    assert classify_venue_error("BITGET", Exception('bitget {"code":"45110","msg":"min amount"}')) == "fatal"
    assert normalize_order_status("full_fill") == "closed"
    assert normalize_order_status("partial_fill") == "open"
    assert normalize_order_status("live") == "open"


def test_v115_discord_unverified_pnl_dedup_and_fault_isolation(full_app):
    app_mod = full_app.main
    st = full_app.settings
    broker = full_app.brokers["BINANCE"]

    # Case A: Foreign fee currency (BNB) -> realized PnL MUST remain 미확정
    orig_create = broker.client.create_order

    def foreign_fee_create(symbol, order_type, side, amount, price=None, params=None):
        res = orig_create(symbol, order_type, side, amount, price, params)
        if side == "sell":
            broker.trades[res["id"]][0]["fee"] = {"currency": "BNB", "cost": "0.001"}
        return res

    broker.client.create_order = foreign_fee_create

    with TestClient(app_mod.app) as client:
        p_buy = spot_minimal_payload(cycle="bnb1", reason="HL_ENTRY")
        assert client.post("/order", json=p_buy).status_code == 202
        wait_until(lambda: len(broker.calls) == 1)
        p_sell = spot_minimal_payload(cycle="bnb1", reason="HL_SL", stage="SL1")
        assert client.post("/order", json=p_sell).status_code == 202
        wait_until(lambda: len(broker.calls) == 2)
        wait_until(lambda: any("실현손익: 미확정" in ((d.get("embed") or {}).get("description") or "") for d in full_app.discord))

        # Case B: Discord webhook failure must NOT damage ledger or duplicate on retry
        def broken_send(*a, **kw):
            raise RuntimeError("simulated discord outage")
        full_app.logmaker.hook.send = broken_send
        assert client.post("/order", json=spot_minimal_payload(cycle="bnb2", reason="HL_ENTRY")).status_code == 202
        wait_until(lambda: len(broker.calls) == 3)
        # Re-posting duplicate webhook while SETTLED must NOT duplicate notifications
        count_before = len(full_app.discord)
        r_dup_buy = client.post("/order", json=p_buy)
        r_dup_sell = client.post("/order", json=p_sell)
        assert r_dup_buy.status_code == 200 and r_dup_buy.json().get("state") == "SETTLED"
        assert r_dup_sell.status_code == 200 and r_dup_sell.json().get("state") == "SETTLED"
        assert len(full_app.discord) == count_before

    with safe_retry.get_manager(st).store.connect() as c:
        states = c.execute("SELECT state, remaining FROM managed_spot_positions ORDER BY rowid").fetchall()
        assert states[0][0] == "CLOSED" and Decimal(states[0][1]) == Decimal("0") and states[1] == ("OPEN", "0.01179")


# ---------------------------------------------------------------------------
# 3. P0-2 Stale Signal Prevention & V1.1.4 Compatibility
# ---------------------------------------------------------------------------

def test_v115_stale_signal_prevention_ttl_skew_missing_and_sell_exemption(full_app):
    app_mod = full_app.main
    st = full_app.settings
    broker = full_app.brokers["BINANCE"]

    # Strict UTC parser unit checks
    assert parse_utc_iso8601("2026-12-06T12:34:56Z") > 0
    assert parse_utc_iso8601("2026-12-06T12:34:56+00:00") > 0
    for bad in ("2026-12-06T12:34:56", "2026-12-06T12:34:56+09:00", "2026-02-30T00:00:00Z", "1733488496", 123):
        with pytest.raises(ManagedError, match="INVALID_SIGNAL_SENT_AT"):
            parse_utc_iso8601(bad)

    with TestClient(app_mod.app) as client:
        # 1. Missing signal_sent_at blocked by default
        r_missing = client.post("/order", json=spot_minimal_payload(cycle="miss1", signal_sent_at=""))
        assert r_missing.status_code == 409 and r_missing.json()["code"] == "SIGNAL_SENT_AT_REQUIRED"

        # 2. Invalid/naive & future-skewed (>30s) blocked
        r_bad = client.post("/order", json=spot_minimal_payload(cycle="badts", signal_sent_at="2026-12-06T12:00:00"))
        assert r_bad.status_code == 409 and r_bad.json()["code"] == "INVALID_SIGNAL_SENT_AT"
        r_fut = client.post("/order", json=spot_minimal_payload(cycle="futts", signal_sent_at=_utc_iso(+60)))
        assert r_fut.status_code == 409 and r_fut.json()["code"] == "SIGNAL_FUTURE_DATED"

        # 3. Stale buy (>120s) persisted as terminal EXPIRED, duplicate returns EXPIRED, next cycle NOT blocked!
        stale_buy = spot_minimal_payload(cycle="stale1", signal_sent_at=_utc_iso(-180))
        r_stale1 = client.post("/order", json=stale_buy)
        assert r_stale1.status_code == 409 and r_stale1.json()["state"] == "EXPIRED"
        assert client.post("/order", json=stale_buy).json() == r_stale1.json()
        assert not broker.calls

        # 4. Queued buy expiring before submission is expired with zero exchange calls
        near_expiry_buy = spot_minimal_payload(cycle="qexp1", signal_sent_at=_utc_iso(0))
        prev_ttl = app_mod.app.state.managed_worker.signal_ttl
        prev_st_ttl = st.MANAGED_SPOT_SIGNAL_TTL_SECONDS
        app_mod.app.state.managed_worker.signal_ttl = 1.5
        st.MANAGED_SPOT_SIGNAL_TTL_SECONDS = 1.5
        try:
            with GATE:
                assert client.post("/order", json=near_expiry_buy).status_code == 202
                import time
                time.sleep(1.6)
            wait_until(lambda: client.post("/order", json=near_expiry_buy).json().get("state") == "EXPIRED")
        finally:
            app_mod.app.state.managed_worker.signal_ttl = prev_ttl
            st.MANAGED_SPOT_SIGNAL_TTL_SECONDS = prev_st_ttl
        assert not broker.calls

        # 5. Fresh buy + delayed SL (>600s old & missing signal_sent_at) STILL executes protective SL!
        assert client.post("/order", json=spot_minimal_payload(cycle="delay_ok", signal_sent_at=_utc_iso(-5))).status_code == 202
        wait_until(lambda: len(broker.calls) == 1)
        delayed_sl = spot_minimal_payload(cycle="delay_ok", reason="HL_SL", stage="SL1", signal_sent_at=_utc_iso(-700))
        assert client.post("/order", json=delayed_sl).status_code == 202
        wait_until(lambda: len(broker.calls) == 2)
        assert broker.calls[1]["amount"] == Decimal("0.01179")

    # 6. Explicit V1.1.4 compat flag allows missing signal_sent_at when enabled
    st.MANAGED_SPOT_ALLOW_MISSING_SIGNAL_SENT_AT = True
    with TestClient(app_mod.app) as client:
        v114_buy = _render_v115_template(amount="0.012", signal_sent_at=None, cycle="v114ok")
        assert client.post("/order", json=v114_buy).status_code == 202
        wait_until(lambda: len(broker.calls) == 3)

    # 7. Legacy request without signal_sent_at / numeric signal_time untouched when managed off
    st.MANAGED_SPOT_ENABLED = False
    st.SAFE_RETRY_ENABLED = False
    with TestClient(app_mod.app) as client:
        # Remove active position conflict by hitting ETH/USDT Legacy
        r_leg = client.post(
            "/order",
            json={
                "password": PASSWORD, "exchange": "BINANCE", "base": "ETH", "quote": "USDT",
                "side": "buy", "amount": 0.05, "signal_time": 1700000000.0,
            },
        )
        assert r_leg.status_code == 200 and r_leg.json() == {"result": "success"}


# ---------------------------------------------------------------------------
# 4. P0-3 Crash & Restart Recovery (REVIEW_NO_SAFE_ROW, Unproven, Partial)
# ---------------------------------------------------------------------------

def test_v115_crash_recovery_points_proven_unsent_vs_unproven(tmp_path):
    store = safe_retry.Store(tmp_path / "crash.sqlite3")
    manager = safe_retry.Manager(store)

    class CrashClient:
        apiKey = "crash-key-1"
        has = {"fetchOrderTrades": True}
        def __init__(self):
            self.orders = {}
            self.trades = {}
            self.calls = []
        def market(self, s):
            return {"spot": True, "limits": {"amount": {"min": 1e-6}, "cost": {"min": 5.0}}}
        def amount_to_precision(self, s, q):
            return str(Decimal(str(q)).quantize(Decimal("0.000001")))
        def fetch_ticker(self, s):
            return {"last": 10000.0}
        def fetch_free_balance(self):
            return {"BTC": 1.0, "USDT": 100000.0}
        def create_order(self, s, t, side, q, price, params):
            oid = f"cr-{len(self.calls)+1}"
            filled = Decimal("0.0118") if side == "buy" else Decimal(str(q))
            self.calls.append((side, Decimal(str(q)), params.copy()))
            rec = {"id": oid, "clientOrderId": params.get("newClientOrderId"), "symbol": s, "side": side, "status": "closed", "filled": float(filled)}
            self.orders[oid] = rec
            self.trades[oid] = [{"id": oid + "-t", "order": oid, "symbol": s, "side": side, "price": 10000.0, "amount": str(filled), "fee": {"currency": "BTC" if side == "buy" else "USDT", "cost": "0.00001" if side == "buy" else "0"}}]
            return rec
        def fetch_order(self, oid, s, *a):
            cid = (a[0] if a and isinstance(a[0], dict) else {}).get("origClientOrderId")
            for o in self.orders.values():
                if (oid and o["id"] == oid) or (cid and o.get("clientOrderId") == cid):
                    return o
            return None
        def fetch_open_orders(self, s):
            return []
        def fetch_closed_orders(self, s):
            return list(self.orders.values())
        def fetch_my_trades(self, s):
            return [t for ts in self.trades.values() for t in ts]
        def fetch_order_trades(self, oid, s):
            return self.trades[oid]

    from exchange.model import OrderRequest
    from exchange.managed_spot_venues import ManagedSafeAdapter
    from types import SimpleNamespace

    client = CrashClient()
    bot = SimpleNamespace(client=client, init_info=lambda _: None, position_mode="one-way")
    reports = []
    worker = Worker(
        manager, lambda *_: bot, OrderRequest, ManagedSafeAdapter,
        lambda _: account_id(client.apiKey), reports.append,
    )
    meta = parse_strategy_metadata("DualLong|AUTO1|CRASH|instance=c1")
    assert meta["instance_id"] == "c1"

    # Case 1: Crash between core.claim() (CLAIMED_PRE_SAFE) and safe_orders creation -> MUST requeue and execute ONCE!
    info_buy = OrderRequest(
        exchange="BINANCE", base="BTC", quote="USDT", side="buy", amount=0.012,
        strategy_id="DualLong|AUTO1|CRASH", position_lifecycle_id="DualLong|AUTO1|CRASH|HL|1|c1",
        signal_id="DualLong|AUTO1|CRASH|HL|1|c1|HL_ENTRY|ENTRY",
        order_name="HL_ENTRY|DualLong|AUTO1|CRASH|HL|1|c1|ENTRY",
        signal_sent_at=_utc_iso(-2),
    )
    ev1, _ = worker.enqueue(info_buy)
    acct = account_id(client.apiKey)
    asset = worker._rows(("QUEUED",))[0][1]
    claimed = worker.core.claim(
        asset, lambda q: q, Decimal(1), expected_event=ev1,
        safe_id_fn=lambda seq: compute_safe_id("BINANCE", acct, info_buy.strategy_id, "BTC/USDT", ev1, retry_seq=seq),
    )
    assert claimed is not None and not store.pending()
    # Restart Worker: _pending resolves CLAIMED_PRE_SAFE w/ no safe_orders row -> requeues and executes ONCE!
    worker2 = Worker(manager, lambda *_: bot, OrderRequest, ManagedSafeAdapter, lambda _: acct, reports.append)
    worker2.step()
    assert len(client.calls) == 1 and client.calls[0][0] == "buy"
    worker2.step()
    assert len(client.calls) == 1  # Idempotent: no duplicate on follow-up pass
    with store.connect() as c:
        assert c.execute("SELECT state, remaining FROM managed_spot_positions").fetchone() == ("OPEN", "0.01179")

    # Case 2: Unproven crash (DISPATCHING without safe_orders row) on SL -> MUST move to UNKNOWN, NEVER blindly resend!
    info_sl = OrderRequest(
        exchange="BINANCE", base="BTC", quote="USDT", side="sell", amount=0.012,
        strategy_id="DualLong|AUTO1|CRASH", position_lifecycle_id="DualLong|AUTO1|CRASH|HL|1|c1",
        signal_id="DualLong|AUTO1|CRASH|HL|1|c1|SL|FULL",
        order_name="HL_SL|DualLong|AUTO1|CRASH|HL|1|c1|SL1",
        signal_sent_at=_utc_iso(-1),
    )
    ev2, _ = worker2.enqueue(info_sl)
    worker2.core.claim(asset, lambda q: q, Decimal("0.01179"), expected_event=ev2)
    worker2.core.mark_intent_stage(ev2, "DISPATCHING")
    worker2.step()
    assert len(client.calls) == 1  # NO blind resend!
    with store.connect() as c:
        assert c.execute("SELECT state FROM managed_spot_events WHERE id=?", (ev2,)).fetchone() == ("UNKNOWN",)


# ---------------------------------------------------------------------------
# 5. P0-4 Local Admin CLI (inspect, balance-audit, plan, reconcile, cleanup-sell, track-dust, handover)
# ---------------------------------------------------------------------------

def test_v115_admin_cli_review_dust_shortfall_cleanup_and_handover(tmp_path):
    store = safe_retry.Store(tmp_path / "cli.sqlite3")
    manager = safe_retry.Manager(store)

    class CliClient:
        apiKey = "cli-key-1"
        has = {"fetchOrderTrades": True}
        def __init__(self):
            self.orders = {}
            self.trades = {}
            self.calls = []
            self.free_btc = Decimal("0.015795")
            self.min_cost = 5.0
        def market(self, s):
            return {"spot": True, "limits": {"amount": {"min": 1e-5}, "cost": {"min": self.min_cost}}}
        def amount_to_precision(self, s, q):
            return str(Decimal(str(q)).quantize(Decimal("0.00001")))
        def fetch_ticker(self, s):
            return {"last": 10000.0}
        def fetch_free_balance(self):
            return {"BTC": float(self.free_btc), "USDT": 100000.0}
        def create_order(self, s, t, side, q, price, params):
            oid = f"cli-{len(self.calls)+1}"
            self.calls.append((side, Decimal(str(q))))
            self.free_btc -= Decimal(str(q))
            rec = {"id": oid, "symbol": s, "side": side, "status": "closed", "filled": float(q)}
            self.orders[oid] = rec
            self.trades[oid] = [{"id": oid + "-t", "order": oid, "symbol": s, "side": side, "price": 10000.0, "amount": str(q), "fee": {"currency": "USDT", "cost": "0"}}]
            return rec
        def fetch_order(self, oid, s, *a):
            return self.orders[oid]
        def fetch_order_trades(self, oid, s):
            return self.trades[oid]

    from exchange.model import OrderRequest
    from exchange.managed_spot_venues import ManagedSafeAdapter
    from types import SimpleNamespace

    client = CliClient()
    bot = SimpleNamespace(client=client, init_info=lambda _: None, position_mode="one-way")
    bot_factory = lambda *_: bot
    acct = account_id(client.apiKey)
    settings = SimpleNamespace(BINANCE_KEY=client.apiKey)
    worker = Worker(manager, bot_factory, OrderRequest, ManagedSafeAdapter, lambda _: acct)

    # Seed Strategy A: OPEN 0.01179; Strategy B: REVIEW dust remainder 0.000005; Strategy C: REVIEW sellable 0.004
    spot = worker.core
    e_a, _ = spot.enqueue(
        exchange="BINANCE", account=acct, base="BTC", quote="USDT",
        strategy_id="DualLong|AUTO1|STRATA", lifecycle="DualLong|AUTO1|STRATA|HL|1|1",
        signal_id="DualLong|AUTO1|STRATA|HL|1|1|HL_ENTRY|ENTRY",
        order_name="HL_ENTRY|DualLong|AUTO1|STRATA|HL|1|1|ENTRY",
        side="buy", amount="0.012",
    )
    from exchange.managed_spot import key as spot_key
    asset_hash = spot_key("BINANCE", acct, "BTC")
    spot.claim(asset_hash, lambda q: q, Decimal("1.0"), expected_event=e_a)
    spot.settle(e_a, order_id="seed-a", filled="0.0118", base_fee="0.00001", avg_price=Decimal("10000"), quote_cost=Decimal("118"), fees={"BTC": "0.00001"})

    e_b, _ = spot.enqueue(
        exchange="BINANCE", account=acct, base="BTC", quote="USDT",
        strategy_id="DualLong|AUTO1|DUSTB", lifecycle="DualLong|AUTO1|DUSTB|HL|1|1",
        signal_id="DualLong|AUTO1|DUSTB|HL|1|1|HL_ENTRY|ENTRY",
        order_name="HL_ENTRY|DualLong|AUTO1|DUSTB|HL|1|1|ENTRY",
        side="buy", amount="0.012",
    )
    spot.claim(asset_hash, lambda q: q, Decimal("1.0"), expected_event=e_b)
    spot.settle(e_b, order_id="seed-b", filled="0.0118", base_fee="0.00001")
    e_b_sl, _ = spot.enqueue(
        exchange="BINANCE", account=acct, base="BTC", quote="USDT",
        strategy_id="DualLong|AUTO1|DUSTB", lifecycle="DualLong|AUTO1|DUSTB|HL|1|1",
        signal_id="DualLong|AUTO1|DUSTB|HL|1|1|SL|FULL",
        order_name="HL_SL|DualLong|AUTO1|DUSTB|HL|1|1|SL1",
        side="sell", amount="0.012",
    )
    spot.claim(asset_hash, lambda q: q, Decimal("1.0"), expected_event=e_b_sl)
    spot.settle(e_b_sl, order_id="seed-b-sl", filled="0.011785", base_fee="0")  # leaves 0.000005 REVIEW dust!

    e_c, _ = spot.enqueue(
        exchange="BINANCE", account=acct, base="BTC", quote="USDT",
        strategy_id="DualLong|AUTO1|CLEAN_C", lifecycle="DualLong|AUTO1|CLEAN_C|HL|1|1",
        signal_id="DualLong|AUTO1|CLEAN_C|HL|1|1|HL_ENTRY|ENTRY",
        order_name="HL_ENTRY|DualLong|AUTO1|CLEAN_C|HL|1|1|ENTRY",
        side="buy", amount="0.004",
    )
    spot.claim(asset_hash, lambda q: q, Decimal("1.0"), expected_event=e_c)
    spot.settle(e_c, order_id="seed-c", filled="0.004", base_fee="0", avg_price=Decimal("9000"), quote_cost=Decimal("36"), fees={})
    e_c_sl, _ = spot.enqueue(
        exchange="BINANCE", account=acct, base="BTC", quote="USDT",
        strategy_id="DualLong|AUTO1|CLEAN_C", lifecycle="DualLong|AUTO1|CLEAN_C|HL|1|1",
        signal_id="DualLong|AUTO1|CLEAN_C|HL|1|1|SL|FULL",
        order_name="HL_SL|DualLong|AUTO1|CLEAN_C|HL|1|1|SL1",
        side="sell", amount="0.004",
    )
    spot.claim(asset_hash, lambda q: q, Decimal("1.0"), expected_event=e_c_sl)
    spot.reject_terminal(e_c_sl)  # CLEAN_C is now REVIEW with 0.004 sellable!

    snap = cli.inspect_ledger(store)
    pos_a = next(p["position"] for p in snap["positions"] if p["strategy"] == "DualLong|AUTO1|STRATA")
    pos_b = next(p["position"] for p in snap["positions"] if p["strategy"] == "DualLong|AUTO1|DUSTB")
    pos_c = next(p["position"] for p in snap["positions"] if p["strategy"] == "DualLong|AUTO1|CLEAN_C")

    # 1. Read-only balance-audit & plan mutate zero rows & zero exchange calls
    plan = cli.plan_recovery(store, bot_factory, OrderRequest, settings)
    assert any(a["position"] == pos_b and a["action"] == "TRACK_DUST" for a in plan["actions"])
    assert any(a["position"] == pos_c and a["action"] == "CLEANUP_SELL" for a in plan["actions"])
    assert not client.calls

    # 2. Manual balance shortfall detection
    client.free_btc = Decimal("0.010")
    bal_short = cli.audit_balances(store, bot_factory, OrderRequest, settings)
    assert bal_short[0]["status"] == "SHORTFALL"
    with pytest.raises(ManagedError, match="MANUAL_BALANCE_SHORTFALL_BLOCKED"):
        cli.cleanup_sell_position(manager, bot_factory, OrderRequest, settings, position=pos_c, cleanup_id="run1", execute=True)
    client.free_btc = Decimal("0.015795")

    # 3. track-dust isolates DUSTB without affecting STRATA or CLEAN_C; refuses sellable CLEAN_C
    with pytest.raises(ManagedError, match="POSITION_IS_SELLABLE_USE_CLEANUP_SELL"):
        cli.track_dust_position(store, bot_factory, OrderRequest, position=pos_c, execute=True)
    td_res = cli.track_dust_position(store, bot_factory, OrderRequest, position=pos_b, execute=True)
    assert td_res["executed"] is True and td_res["dust_qty"] == "0.000005"

    life = "DualLong|AUTO1|CLEAN_C|HL|1|1"
    queued, state = spot.enqueue(
        exchange="BINANCE", account=acct, base="BTC", quote="USDT",
        strategy_id="DualLong|AUTO1|CLEAN_C", lifecycle=life, signal_id=life + "|HL_EXIT|LATE",
        order_name="HL_EXIT|" + life + "|LATE", side="sell", amount="0.004",
    )
    assert state == "QUEUED"

    # 4. cleanup-sell sells ONLY pos_c remaining (0.004), NEVER whole wallet, and is idempotent on replay
    reports = []
    cs_res = cli.cleanup_sell_position(manager, bot_factory, OrderRequest, settings, position=pos_c, cleanup_id="run1", notify=reports.append, execute=True)
    assert cs_res["executed"] is True and Decimal(cs_res["filled"]) == Decimal("0.004") and cs_res["post_state"] == "CLOSED"
    assert client.calls == [("sell", Decimal("0.004"))]
    assert cli.cleanup_sell_position(manager, bot_factory, OrderRequest, settings, position=pos_c, cleanup_id="run1", execute=True)["status"] == "ALREADY_SETTLED"
    assert len(client.calls) == 1
    with store.connect() as c:
        assert c.execute("SELECT state FROM managed_spot_events WHERE id=?", (queued,)).fetchone() == ("REJECTED",)

    # 5. A recreated alert requires a new lifecycle after evidence-based close.
    with pytest.raises(ManagedError, match="HANDOVER_REQUIRES_VERIFIED_CLOSE"):
        cli.handover_position(manager, bot_factory, OrderRequest, settings, position=pos_a,
                              to_strategy_id="DualLong|AUTO1|STRATA|instance=v2", execute=True)
    closed = cli.handover_position(manager, bot_factory, OrderRequest, settings, position=pos_a,
                                   close_with_sell=True, cleanup_id="strata-close", execute=True)
    assert closed["post_state"] == "CLOSED"
    assert len(client.calls) == 2
    old_strategy = "DualLong|AUTO1|STRATA"
    new_strategy = old_strategy + "|instance=v2"
    def enqueue_stop(strategy):
        life = strategy + "|HL|1|1"
        return spot.enqueue(exchange="BINANCE", account=acct, base="BTC", quote="USDT",
                            strategy_id=strategy, lifecycle=life, signal_id=life + "|SL|FULL",
                            order_name="HL_SL|" + life + "|SL1", side="sell", amount="0.012")
    life = new_strategy + "|HL|1|1"
    new_event, _ = spot.enqueue(exchange="BINANCE", account=acct, base="BTC", quote="USDT",
                                strategy_id=new_strategy, lifecycle=life, signal_id=life + "|HL_ENTRY|ENTRY",
                                order_name="HL_ENTRY|" + life + "|ENTRY", side="buy", amount="0.012")
    spot.claim(asset_hash, lambda q: q, Decimal(1), expected_event=new_event)
    spot.settle(new_event, order_id="new-instance-buy", filled="0.012", base_fee="0")
    old_stop, state = enqueue_stop(old_strategy)
    assert state == "REJECTED"
    assert enqueue_stop(old_strategy) == (old_stop, "REJECTED")
    with store.connect() as c:
        assert c.execute("SELECT strategy FROM managed_spot_routes WHERE position=?", (pos_a,)).fetchone() == (old_strategy,)
        assert c.execute("SELECT remaining FROM managed_spot_positions WHERE id=(SELECT position FROM managed_spot_events WHERE id=?)",
                         (new_event,)).fetchone() == ("0.012",)
        assert len(c.execute("SELECT * FROM managed_spot_admin_audit").fetchall()) >= 3


# ---------------------------------------------------------------------------
# 6. P1-1 Fee Buffer Balance Check, Multi-Strategy Instance Isolation & Disabled Legacy Guard
# ---------------------------------------------------------------------------

def test_v115_fee_buffer_instance_isolation_and_disabled_legacy_guard(full_app):
    app_mod = full_app.main
    st = full_app.settings
    broker = full_app.brokers["BINANCE"]

    # 1. Exact notional exists (120.0 USDT = 0.012 * 10000), but fee buffer (0.2% -> 120.24 USDT) lacks -> REJECTED without auto-shrinking qty!
    broker.balances["USDT"] = 120.0
    with TestClient(app_mod.app) as client:
        insufficient_buy = spot_minimal_payload(cycle="feebuf1", amount="0.012")
        assert client.post("/order", json=insufficient_buy).status_code == 202
        wait_until(lambda: client.post("/order", json=insufficient_buy).json().get("state") == "REJECTED")
        assert not broker.calls

        # 2. Restore USDT balance and run two isolated |instance=...| strategies concurrently on same symbol
        broker.balances["USDT"] = 100000.0
        s1_buy = spot_minimal_payload(strategy="DualLong|AUTO1|MAIN|instance=A|percent_mode=equity", cycle="iA")
        s2_buy = spot_minimal_payload(strategy="DualLong|AUTO1|MAIN|instance=B|percent_mode=cash", cycle="iB")
        assert client.post("/order", json=s1_buy).status_code == 202
        wait_until(lambda: len(broker.calls) == 1)
        assert client.post("/order", json=s2_buy).status_code == 202
        wait_until(lambda: len(broker.calls) == 2)

        # Cross-lifecycle sell from instance B using instance A's strategy_id rejected as out-of-scope tombstone
        cross_sl = _render_v115_template(
            amount="0.012",
            signal_sent_at=_utc_iso(0),
            side="sell",
            strategy_id="DualLong|AUTO1|MAIN|instance=A|percent_mode=equity",
            cycle="iB",
            reason="HL_SL",
            stage="SLX",
        )
        assert client.post("/order", json=cross_sl).status_code == 409

    # 3. Restart/Disable MANAGED_SPOT_ENABLED=False while active OPEN managed positions exist -> Legacy BTC order MUST still be blocked (409)!
    st.MANAGED_SPOT_ENABLED = False
    st.SAFE_RETRY_ENABLED = False
    calls_before = len(broker.calls)
    with TestClient(app_mod.app) as client:
        r_conflict = client.post(
            "/order",
            json={"password": PASSWORD, "exchange": "BINANCE", "base": "BTC", "quote": "USDT", "side": "sell", "amount": 0.001},
        )
        assert r_conflict.status_code == 409 and r_conflict.json()["code"] == "LEGACY_MANAGED_ASSET_CONFLICT"
        assert len(broker.calls) == calls_before
        # Unrelated ETH/USDT Legacy still succeeds cleanly!
        r_eth = client.post(
            "/order",
            json={"password": PASSWORD, "exchange": "BINANCE", "base": "ETH", "quote": "USDT", "side": "buy", "amount": 0.01},
        )
        assert r_eth.status_code == 200 and r_eth.json() == {"result": "success"}
        assert len(broker.calls) == calls_before + 1

def test_legacy_ledger_error_blocks_http_orders(full_app, tmp_path, monkeypatch):
    app_mod, settings = full_app.main, full_app.settings
    broker = full_app.brokers["BINANCE"]
    legacy = {"password": PASSWORD, "exchange": "BINANCE", "base": "BTC",
              "quote": "USDT", "side": "buy", "amount": 0.01}
    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_bytes(b"invalid SQLite file" * 100)
    with TestClient(app_mod.app) as client:
        active = client.post("/order", json=spot_minimal_payload(cycle="guarded"))
        assert active.status_code == 202
        wait_until(lambda: len(broker.calls) == 1)
        assert client.post("/order", json=legacy).status_code == 409
        assert len(broker.calls) == 1
    settings.MANAGED_SPOT_ENABLED = settings.SAFE_RETRY_ENABLED = False
    settings.SAFE_RETRY_DB_PATH = str(corrupt)
    with TestClient(app_mod.app) as client:
        response = client.post("/order", json=legacy)
        assert response.status_code == 503
        assert response.json()["code"] == "MANAGED_LEDGER_UNAVAILABLE"
        assert len(broker.calls) == 1
        settings.SAFE_RETRY_DB_PATH = str(tmp_path / "absent.sqlite3")
        assert client.post("/order", json=legacy).status_code == 200
        assert len(broker.calls) == 2


def test_cli_read_only_and_process_ownership(tmp_path, monkeypatch):
    import os
    import subprocess
    from exchange.utility import settings

    db = tmp_path / "ownership.sqlite3"
    store, *_ = cli._load_runtime(str(db))
    with pytest.raises(sqlite3.OperationalError):
        with store.connect():
            pass
    assert not db.exists()

    store = safe_retry.Store(db)
    ManagedSpot(store)
    baseline = db.read_bytes()
    reader, *_ = cli._load_runtime(str(db))
    assert cli.inspect_ledger(reader)["positions"] == []
    assert db.read_bytes() == baseline

    child = """
import sys
from harness import setup
setup()
from exchange.managed_spot_cli import main
raise SystemExit(main(['--db', sys.argv[1], 'reconcile', '--execute']))
"""
    env = dict(os.environ, PYTHONPATH=f"{ROOT / 'tests'}{os.pathsep}{ROOT}")
    monkeypatch.setattr(safe_retry, "_manager", None)
    monkeypatch.setattr(safe_retry, "_lock_file", None)
    owner_settings = settings.copy(update={
        "SAFE_RETRY_DB_PATH": str(db), "SAFE_RETRY_ENABLED": True,
        "ORDER_RECONCILIATION_ENABLED": True, "DUPLICATE_SIGNAL_PROTECTION": True,
        "PERSIST_ORDER_STATE": True,
    })
    safe_retry.get_manager(owner_settings)
    try:
        held = subprocess.run([sys.executable, "-c", child, str(db)], env=env,
                              capture_output=True, text=True, timeout=15)
        assert held.returncode == 1
        assert db.read_bytes() == baseline
    finally:
        safe_retry._lock_file.close()
    released = subprocess.run([sys.executable, "-c", child, str(db)], env=env,
                              capture_output=True, text=True, timeout=15)
    assert released.returncode == 0, released.stderr
