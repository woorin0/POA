"""Extended Managed Spot venue adapters (including Bitget spot v2, Safe Retry execution,
CCXT-aligned Bitget error/status reconciliation, fee-buffered spot balance validation,
and multi-currency verified fill evidence collection).
"""
from __future__ import annotations

from decimal import Decimal
import json
import random
import time
import uuid

from . import safe_retry
from .managed_spot import ManagedError, quantity

ALL_SPOT_CLIENT_KEYS = {
    **safe_retry.ALL_CLIENT_KEYS,
    'BITGET': 'clientOid',
}

BITGET_RETRY_CODES = {
    '429': 'rate',
    '30014': 'rate',
    '30026': 'rate',
    '30005': 'clock',
    '40004': 'clock',
    '40005': 'clock',
    '40008': 'clock',
}

BITGET_FATAL_CODES = {
    '400', '401', '403', '404', '405',
    '30001', '30002', '30003', '30004', '30006', '30007', '30010', '30011',
    '30012', '30013', '30015', '30020', '30021', '30022', '30023', '30024',
    '30025', '30027', '30028', '30029', '30031', '30032', '30033',
    '40001', '40002', '40003', '40006', '40007', '40009', '40010', '40011',
    '40012', '40014', '40016', '40018', '40019', '40031', '40037',
    '40102', '40103', '40108', '40201', '40203', '40204', '40205', '40206',
    '40207', '40208', '40209', '40301', '40302', '40303', '40304', '40305',
    '40309', '40402', '40403', '40404', '40405', '40406', '40500', '40506',
    '40507', '40700', '40705', '40706', '40707', '40708', '40711', '40712',
    '40762', '40808', '43011', '43012', '43025', '43111', '45110',
}

_STATUS_MAP = {
    'closed': 'closed',
    'done': 'closed',
    'filled': 'closed',
    'full_fill': 'closed',
    'triggered': 'closed',
    'executed': 'closed',
    'open': 'open',
    'live': 'open',
    'new': 'open',
    'init': 'open',
    'wait': 'open',
    'watch': 'open',
    'partial_fill': 'open',
    'partially_fill': 'open',
    'partially_filled': 'open',
    'canceled': 'canceled',
    'cancelled': 'canceled',
    'cancel': 'canceled',
    'expired': 'expired',
    'rejected': 'rejected',
    'fail_execute': 'rejected',
    'fail_trigger': 'rejected',
}


def normalize_order_status(raw_status) -> str:
    if raw_status is None:
        return ''
    low = str(raw_status).strip().lower()
    return _STATUS_MAP.get(low, low)


def classify_venue_error(exchange: str, exc: Exception) -> str:
    if str(exchange).upper() != 'BITGET':
        return safe_retry.classify(exchange, exc)
    import ccxt
    if isinstance(exc, (ccxt.RateLimitExceeded, ccxt.DDoSProtection)):
        return 'rate'
    if isinstance(exc, ccxt.InvalidNonce):
        return 'clock'
    if isinstance(exc, (ccxt.AuthenticationError, ccxt.PermissionDenied, ccxt.InsufficientFunds,
                        ccxt.InvalidOrder, ccxt.BadRequest, ccxt.BadSymbol)):
        return 'fatal'
    if isinstance(exc, (ccxt.NetworkError, ccxt.RequestTimeout, ccxt.ExchangeNotAvailable, ccxt.OnMaintenance)):
        return 'unknown'
    text = str(exc)
    try:
        body = json.loads(text[text.index('{'):])
    except (ValueError, TypeError):
        return 'unknown'
    code = str(body.get('code') or body.get('err_code') or '')
    if code in BITGET_FATAL_CODES:
        return 'fatal'
    return BITGET_RETRY_CODES.get(code, 'unknown')


class ManagedSafeAdapter(safe_retry.Adapter):
    """Managed Spot extension of Safe Retry Adapter supporting Bitget + fee buffers + signal_sent_at."""

    def __init__(
        self,
        instance,
        info,
        *,
        signal_ttl: float = 120.0,
        future_skew: float = 30.0,
        quote_fee_buffer_pct: float = 0.002,
        other_reserved_quote: Decimal = Decimal(0),
        signal_sent_ts: float | None = None,
        is_managed_entry: bool | None = None,
    ):
        super().__init__(instance, info)
        self.signal_ttl = float(signal_ttl)
        self.future_skew = float(future_skew)
        self.quote_fee_buffer_pct = Decimal(str(quote_fee_buffer_pct))
        self.other_reserved_quote = quantity(other_reserved_quote)
        self.signal_sent_ts = signal_sent_ts
        self.is_managed_entry = is_managed_entry

    def validate(self, args, row, cfg, now):
        info = self.info
        if info.is_futures or info.is_coinm:
            raise safe_retry.SafetyError('Managed safe mode supports spot only')
        if info.stop_price is not None or info.profit_price is not None:
            raise safe_retry.SafetyError('Multi-leg TP/SL is not supported in safe mode')
        if self.is_managed_entry is True and self.signal_sent_ts is not None:
            age = float(now) - float(self.signal_sent_ts)
            if age > self.signal_ttl or age < -self.future_skew:
                raise safe_retry.SafetyError('Signal expired or future dated')
        elif self.is_managed_entry is None and getattr(info, 'side', None) == 'buy':
            if not 0 <= float(now) - float(row['created']) <= float(cfg.ttl):
                raise safe_retry.SafetyError('Signal expired or future dated')
        # Note: managed protective sells are NEVER rejected on signal TTL alone.

        amount = safe_retry.number(args[3])
        if amount <= 0:
            raise safe_retry.SafetyError('Zero quantity')
        last = safe_retry.number(self.client.fetch_ticker(args[0])['last'])
        reference = safe_retry.number(row['reference'])
        if reference == 0 or last == 0 or abs(last / reference - 1) * 100 > safe_retry.number(cfg.deviation):
            raise safe_retry.SafetyError('Price deviation exceeded')

        market = self.client.market(args[0])
        limits = market.get('limits') or {}
        for field, value in [
            ('amount', amount),
            ('cost', amount * last),
            ('market', amount),
        ]:
            bounds = limits.get(field) or {}
            for bound, invalid in [('min', lambda n: value < n), ('max', lambda n: value > n)]:
                if bounds.get(bound) is not None and invalid(safe_retry.number(bounds[bound])):
                    raise safe_retry.SafetyError('Exchange order limit exceeded')

        balances = self.client.fetch_free_balance()
        is_buy = bool(getattr(info, 'is_buy', None) if getattr(info, 'is_buy', None) is not None else getattr(info, 'side', None) == 'buy')
        if is_buy:
            taker_raw = market.get('taker')
            taker = Decimal(0)
            if taker_raw is not None:
                try:
                    t = safe_retry.number(taker_raw)
                    if t > 0:
                        taker = t
                except Exception:
                    pass
            fee_rate = max(self.quote_fee_buffer_pct, taker)
            required = amount * last * (Decimal(1) + fee_rate)
            free_quote = balances.get(info.quote)
            if free_quote is None or (safe_retry.number(free_quote) - self.other_reserved_quote) < required:
                raise safe_retry.SafetyError('Insufficient available spot balance')
        else:
            free_base = balances.get(info.base)
            if free_base is None or safe_retry.number(free_base) < amount:
                raise safe_retry.SafetyError('Insufficient available spot balance')

    def _bitget_extract_cid(self, order_dict):
        if not isinstance(order_dict, dict):
            return None
        info_d = order_dict.get('info')
        return (
            order_dict.get('clientOrderId')
            or order_dict.get('clientOid')
            or (info_d.get('clientOid') if isinstance(info_d, dict) else None)
        )

    def _normalize_bitget_order(self, order_dict):
        if not isinstance(order_dict, dict):
            return None
        out = dict(order_dict)
        raw_status = out.get('status')
        if not raw_status and isinstance(out.get('info'), dict):
            raw_status = out['info'].get('status') or out['info'].get('state')
        out['status'] = normalize_order_status(raw_status)
        if not out.get('clientOrderId'):
            cid = self._bitget_extract_cid(out)
            if cid:
                out['clientOrderId'] = cid
        return out

    def reconcile(self, row):
        if self.exchange != 'BITGET':
            return super().reconcile(row)
        symbol, cid = row['symbol'], row['client_id']
        order_id = row.get('order_id')
        observations = []
        if order_id:
            try:
                res = self.client.fetch_order(order_id, symbol)
                if isinstance(res, dict):
                    observations.append(res)
            except Exception:
                pass
        if cid:
            try:
                res = self.client.fetch_order(None, symbol, {'clientOid': cid})
                if isinstance(res, dict):
                    observations.append(res)
            except Exception:
                pass
            if hasattr(self.client, 'privateSpotGetV2SpotTradeOrderInfo'):
                try:
                    raw = self.client.privateSpotGetV2SpotTradeOrderInfo({'clientOid': cid})
                    data = raw.get('data') if isinstance(raw, dict) else None
                    item = data[0] if isinstance(data, list) and data else (data if isinstance(data, dict) else None)
                    if isinstance(item, dict):
                        parsed = self.client.parse_order(item) if hasattr(self.client, 'parse_order') else item
                        observations.append(parsed)
                except Exception:
                    pass
        for fn in ('fetch_open_orders', 'fetch_closed_orders', 'fetch_canceled_and_closed_orders'):
            if not hasattr(self.client, fn):
                continue
            try:
                vals = getattr(self.client, fn)(symbol)
                if isinstance(vals, list):
                    observations.extend(vals)
            except Exception:
                continue
        normalized = [self._normalize_bitget_order(o) for o in observations if isinstance(o, dict)]
        matches = [
            o for o in normalized
            if o and (
                (cid and o.get('clientOrderId') == cid)
                or (order_id and str(o.get('id') or '') == str(order_id))
            )
        ]
        if not matches:
            return None
        states = {o.get('status') for o in matches if o.get('status')}
        if len(states) != 1:
            return None
        return max(matches, key=lambda o: float(o.get('filled') or 0))


def execute_managed_bitget(manager, func, args, info, adapter):
    """Execute Bitget spot market order under Manager.mutex and Safe Retry store/lock invariants."""
    with manager.mutex:
        explicit = getattr(info, 'signal_id', None)
        exchange = 'BITGET'
        symbol = str(args[0] or getattr(info, 'unified_symbol', '')).upper()
        strategy_id = str(getattr(info, 'strategy_id', None) or 'default_strategy')
        raw_acct = getattr(info, 'account_id', None) or getattr(adapter.client, 'apiKey', None) or 'default_account'
        import hashlib
        account_hash = hashlib.sha256(str(raw_acct).encode()).hexdigest()[:12]
        if explicit:
            signal = hashlib.sha256(f'{exchange}:{account_hash}:{strategy_id}:{symbol}:{explicit}'.encode()).hexdigest()
            legacy_signal = hashlib.sha256(f'{exchange}:{explicit}'.encode()).hexdigest()
        else:
            signal = hashlib.sha256(f'{exchange}:{account_hash}:{strategy_id}:{symbol}:{uuid.uuid4().hex}'.encode()).hexdigest()
            legacy_signal = None

        cid = 'poa' + uuid.uuid4().hex[:29]
        now = manager.clock()
        reference = info.price or adapter.client.fetch_ticker(args[0])['last']
        row = dict(
            signal=signal,
            legacy_signal=legacy_signal,
            asset=f'{exchange}:{account_hash}:{args[0]}',
            state='RECEIVED',
            exchange=exchange,
            symbol=args[0],
            client_id=cid,
            order_id=None,
            created=getattr(info, 'signal_time', None) or now,
            reference=reference,
            target=str(safe_retry.number(args[3])),
            filled='0',
            remaining=str(safe_retry.number(args[3])),
            attempts=0,
            futures=False,
            side=info.side,
            close=bool(info.is_close),
        )
        row, fresh = manager.store.claim(row)
        if not fresh:
            manager.notify('DUPLICATE_BLOCKED', row)
            raise safe_retry.SafetyError('Signal already recorded; no order submitted')
        args = tuple(args[:5]) + (dict(args[5], clientOid=cid),)
        maximum = manager.cfg.attempts if explicit else 1
        for attempt in range(maximum):
            try:
                adapter.validate(args, row, manager.cfg, manager.clock())
            except Exception:
                state = 'EXPIRED' if manager.clock() - row['created'] > manager.cfg.ttl else 'FAILED'
                manager.store.save(row, state, release=True)
                manager.notify('POSITION_OR_RISK_BLOCKED', row)
                raise safe_retry.SafetyError('Order risk validation failed') from None
            manager.store.save(row, 'VALIDATED')
            manager.store.save(row, 'SUBMITTING', attempts=attempt + 1)
            if attempt:
                manager.notify('RETRY_EXECUTING', row)
            try:
                result = func(*args)
            except Exception as exc:
                kind = classify_venue_error(exchange, exc)
                if kind == 'unknown':
                    manager.store.save(row, 'UNKNOWN')
                    reconciled = adapter.reconcile(row)
                    if reconciled and manager.record(row, reconciled):
                        return reconciled
                    manager.notify('UNKNOWN', row)
                    raise safe_retry.SafetyError('Order status unknown; automatic resend blocked') from None
                manager.store.save(row, 'REJECTED')
                if kind == 'fatal' or attempt + 1 == maximum:
                    manager.store.save(row, 'FAILED', release=True)
                    manager.notify('FINAL_FAILURE', row)
                    raise safe_retry.SafetyError('Order rejected; retry stopped') from None
                try:
                    args = adapter.repair(kind, args)
                except Exception:
                    manager.store.save(row, 'FAILED', release=True)
                    raise safe_retry.SafetyError('Repair failed; retry stopped') from None
                manager.notify('RETRY_WAITING', row)
                delay = min(manager.cfg.max_delay, manager.cfg.base_delay * 2 ** attempt)
                manager.sleep(random.uniform(0, delay) if manager.cfg.jitter else delay)
                continue
            if not manager.record(row, result):
                manager.notify('UNKNOWN', row)
                raise safe_retry.SafetyError('Invalid order acknowledgement; resend blocked')
            if attempt:
                manager.notify('RETRY_ACCEPTED' if row['state'] != 'FILLED' else 'RETRY_FILLED', row)
            return result


def reconcile_bitget_row(manager, row, client, info_factory):
    """Query Bitget and update safe_orders if a terminal or open authoritative match is found."""
    from types import SimpleNamespace
    base, quote = row['symbol'].split('/')[0], row['symbol'].split('/')[1].split(':')[0]
    info = info_factory(
        exchange='BITGET', base=base, quote=quote,
        side=row['side'], type='market', amount=None,
    )
    bot = SimpleNamespace(client=client, position_mode='one-way')
    obs = ManagedSafeAdapter(bot, info).reconcile(row)
    if obs:
        with manager.mutex:
            if manager.record(row, obs):
                return obs
    return None


def _fetch_trades_for_order(client, exchange, oid, symbol):
    if (getattr(client, 'has', {}) or {}).get('fetchOrderTrades'):
        return client.fetch_order_trades(oid, symbol)
    if str(exchange).upper() == 'BITGET':
        try:
            return client.fetch_my_trades(symbol, params={'orderId': oid})
        except TypeError:
            return client.fetch_my_trades(symbol)
    return client.fetch_my_trades(symbol)


def fill_evidence_detail(client, row, base, quote=None):
    """Require terminal order and complete, explicitly fee-bearing matching trades.
    Computes base_fee, multi-currency fees dict, exact quote_total & avg_price when proven.
    """
    oid = str(row['order_id'])
    symbol = row['symbol']
    side = row['side']
    filled = quantity(row['filled'])
    exchange = str(row.get('exchange') or '').upper()
    if exchange == 'BYBIT':
        order = client.fetch_order(oid, symbol, {'acknowledged': True})
    else:
        order = client.fetch_order(oid, symbol)
    norm_status = normalize_order_status(order.get('status'))
    if (
        str(order.get('id')) != oid
        or order.get('symbol') != symbol
        or order.get('side') != side
        or norm_status not in ('closed', 'canceled', 'expired')
        or order.get('filled') is None
        or quantity(order['filled']) != filled
    ):
        raise ManagedError('ORDER_EVIDENCE_MISMATCH')
    if not filled:
        return {
            'order_id': oid,
            'filled': filled,
            'base_fee': Decimal(0),
            'fees': {},
            'quote_total': Decimal(0),
            'avg_price': None,
            'fill_timestamp': order.get('lastTradeTimestamp') or order.get('timestamp'),
            'trades_count': 0,
        }
    trades = _fetch_trades_for_order(client, exchange, oid, symbol)
    seen = set()
    total = Decimal(0)
    base_fee = Decimal(0)
    fees_by_ccy: dict[str, Decimal] = {}
    quote_total = Decimal(0)
    quote_verified = True
    latest_ts = None
    for trade in trades:
        if str(trade.get('order')) != oid:
            continue
        tid = str(trade.get('id') or '')
        if not tid or tid in seen or trade.get('symbol') != symbol or str(trade.get('side') or '').lower() != side:
            raise ManagedError('TRADE_EVIDENCE_MISMATCH')
        seen.add(tid)
        amt = quantity(trade['amount'])
        total += amt
        fees = trade.get('fees') or ([trade['fee']] if trade.get('fee') is not None else [])
        if not fees:
            raise ManagedError('FEE_EVIDENCE_MISSING')
        for fee in fees:
            if not fee.get('currency') or fee.get('cost') is None:
                raise ManagedError('FEE_EVIDENCE_MISSING')
            ccy = str(fee['currency']).upper()
            cost = quantity(fee['cost'])
            fees_by_ccy[ccy] = fees_by_ccy.get(ccy, Decimal(0)) + cost
            if ccy == base.upper():
                base_fee += cost
        px_raw = trade.get('price')
        cost_raw = trade.get('cost')
        if px_raw is not None:
            px = quantity(px_raw)
            if px <= 0:
                quote_verified = False
            else:
                expected_cost = px * amt
                if cost_raw is not None:
                    tc = quantity(cost_raw)
                    if abs(tc - expected_cost) > Decimal('0.0001'):
                        quote_verified = False
                quote_total += expected_cost
        elif cost_raw is not None:
            tc = quantity(cost_raw)
            if tc <= 0:
                quote_verified = False
            else:
                quote_total += tc
        else:
            quote_verified = False
        ts_val = trade.get('timestamp')
        if isinstance(ts_val, (int, float)) and ts_val > 0:
            ts_sec = float(ts_val) / 1000.0 if ts_val > 1e11 else float(ts_val)
            latest_ts = ts_sec if latest_ts is None else max(latest_ts, ts_sec)

    if total != filled:
        raise ManagedError('FILL_EVIDENCE_INCOMPLETE')
    avg_price = (quote_total / total) if (quote_verified and total > 0 and quote_total > 0) else None
    if not quote_verified:
        # Check order average only NOT as verified quote_total; keep unverified if trades lacked price/cost
        quote_total_out = None
    else:
        quote_total_out = quote_total
    return {
        'order_id': oid,
        'filled': filled,
        'base_fee': base_fee,
        'fees': {k: str(v.normalize()) if v else '0' for k, v in sorted(fees_by_ccy.items())},
        'quote_total': quote_total_out,
        'avg_price': avg_price,
        'fill_timestamp': latest_ts,
        'trades_count': len(seen),
    }
