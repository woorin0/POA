"""Opt-in managed spot execution. Safe Retry owns every submission and reconciliation.
Only one POA process/API key owns an account. Never import live clients in tests.
"""
import asyncio
from decimal import Decimal
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
from urllib.parse import quote as url_quote

from . import safe_retry
from .managed_spot import ENTRY, ManagedError, ManagedSpot, quantity
from .managed_spot_alerts import compute_position_realized_pnl, send_managed_alert
from .managed_spot_venues import (
    ManagedSafeAdapter,
    execute_managed_bitget,
    fill_evidence_detail,
    reconcile_bitget_row,
)

GATE = threading.RLock()
INTAKE_GATE = threading.Lock()
SUPPORTED = {'BINANCE', 'BYBIT', 'OKX', 'UPBIT', 'BITGET'}
PREFIX = 'DualLong|AUTO1|'
TERMINAL = {'FILLED', 'CANCELED', 'EXPIRED', 'FAILED'}


def managed(info):
    return bool(getattr(info, 'position_lifecycle_id', None)) or (getattr(info, 'strategy_id', None) or '').startswith(PREFIX)


def account_id(api_key):
    if not api_key:
        raise ManagedError('ACCOUNT_NOT_CONFIGURED')
    return hashlib.sha256(str(api_key).encode()).hexdigest()[:12]


def compute_safe_id(exchange, account, strategy, symbol, event, retry_seq=0):
    explicit = event if not retry_seq else f'{event}:r{retry_seq}'
    return hashlib.sha256(f'{exchange}:{account}:{strategy}:{symbol.upper()}:{explicit}'.encode()).hexdigest()


def fill_evidence(client, row, base):
    """Require terminal order and complete, explicitly fee-bearing matching trades."""
    detail = fill_evidence_detail(client, row, base)
    return detail['order_id'], detail['filled'], detail['base_fee']


def has_active_managed_positions(settings) -> bool:
    """Read-only check whether safe_orders.sqlite3 currently holds active managed positions."""
    db_path = getattr(settings, 'SAFE_RETRY_DB_PATH', None)
    if not isinstance(db_path, str) or not db_path:
        return False
    p = Path(db_path)
    if not p.is_file() or p.stat().st_size == 0:
        return False
    try:
        uri = 'file:' + url_quote(str(p.resolve()), safe='/:') + '?mode=ro'
        con = sqlite3.connect(uri, uri=True, timeout=2)
        try:
            exists = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='managed_spot_positions'"
            ).fetchone()
            if not exists:
                return False
            active = con.execute(
                "SELECT 1 FROM managed_spot_positions WHERE state NOT IN ('CLOSED','REJECTED','DUST') LIMIT 1"
            ).fetchone()
            return bool(active)
        finally:
            con.close()
    except sqlite3.Error:
        return False


def legacy_asset_guard_from_settings(info, settings) -> None:
    """Protect active managed positions from Legacy orders even when MANAGED_SPOT_ENABLED=False."""
    if not getattr(info, 'is_crypto', False):
        return
    db_path = getattr(settings, 'SAFE_RETRY_DB_PATH', None)
    if not isinstance(db_path, str) or not db_path:
        return
    p = Path(db_path)
    if not p.is_file() or p.stat().st_size == 0:
        return
    try:
        uri = 'file:' + url_quote(str(p.resolve()), safe='/:') + '?mode=ro'
        con = sqlite3.connect(uri, uri=True, timeout=2)
        try:
            if not con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='managed_spot_routes'"
            ).fetchone():
                return
            rows = con.execute(
                "SELECT r.account, r.base FROM managed_spot_routes r "
                "JOIN managed_spot_positions p ON p.id=r.position "
                "WHERE r.exchange=? AND p.state NOT IN ('CLOSED','REJECTED','DUST')",
                (info.exchange,),
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return
    if not rows:
        return
    account = account_id(getattr(settings, f'{info.exchange}_KEY', None))
    if any(a != account or b in {info.base.upper(), info.quote.upper()} for a, b in rows):
        raise ManagedError('LEGACY_MANAGED_ASSET_CONFLICT')


class Worker:
    def __init__(
        self,
        manager,
        bot_factory,
        info_factory,
        adapter_factory,
        account_lookup,
        notify=None,
        upbit=False,
        bitget=False,
        signal_ttl=120.0,
        future_skew=30.0,
        allow_missing_signal_sent_at=False,
        quote_fee_buffer_pct=0.002,
        clock=time.time,
    ):
        self.manager = manager
        self.core = ManagedSpot(manager.store)
        self.bot_factory = bot_factory
        self.info_factory = info_factory
        self.adapter_factory = adapter_factory
        self.account_lookup = account_lookup
        self.notify = notify
        self.upbit = bool(upbit)
        self.bitget = bool(bitget)
        self.signal_ttl = float(signal_ttl)
        self.future_skew = float(future_skew)
        self.allow_missing_signal_sent_at = bool(allow_missing_signal_sent_at)
        self.quote_fee_buffer_pct = float(quote_fee_buffer_pct)
        self.clock = clock
        self.reported = set()
        self.stop = threading.Event()

    def report(self, code, event, detail=''):
        marker = (code, event)
        if marker in self.reported:
            return
        self.reported.add(marker)
        logging.getLogger(__name__).warning('MANAGED_SPOT %s %s %s', code, event[:12], detail)
        if self.notify:
            try:
                self.notify('[MANAGED SPOT] ' + code + ' | ' + event[:12] + (' | ' + detail if detail else ''))
            except Exception:
                pass

    def _supported(self, exchange):
        if exchange not in SUPPORTED:
            return False
        if exchange == 'UPBIT':
            return self.upbit
        if exchange == 'BITGET':
            return self.bitget
        return True

    def legacy_guard(self, info):
        if not getattr(info, 'is_crypto', False):
            return
        with self.manager.store.connect() as c:
            rows = c.execute(
                "SELECT r.account,r.base FROM managed_spot_routes r "
                "JOIN managed_spot_positions p ON p.id=r.position "
                "WHERE r.exchange=? AND p.state NOT IN ('CLOSED','REJECTED','DUST')",
                (info.exchange,),
            ).fetchall()
        if not rows:
            return
        account = self.account_lookup(info.exchange)
        if any(a != account or b in {info.base.upper(), info.quote.upper()} for a, b in rows):
            raise ManagedError('LEGACY_MANAGED_ASSET_CONFLICT')

    def enqueue(self, info):
        if (
            not self._supported(info.exchange)
            or not getattr(info, 'is_spot', False)
            or getattr(info, 'is_entry', False)
            or getattr(info, 'is_close', False)
            or info.side not in ('buy', 'sell')
            or info.type != 'market'
            or not (info.strategy_id or '').startswith(PREFIX)
            or any(
                getattr(info, k, None) is not None
                for k in ('percent', 'cost', 'amount_by_percent', 'price', 'leverage', 'stop_price', 'profit_price', 'margin_mode')
            )
        ):
            raise ManagedError('UNSUPPORTED_MANAGED_ORDER')
        account = self.account_lookup(info.exchange)
        with self.manager.store.connect() as c:
            # A managed quote must not simultaneously be another managed base.
            conflict = c.execute(
                "SELECT 1 FROM managed_spot_routes r JOIN managed_spot_positions p ON p.id=r.position "
                "WHERE r.exchange=? AND p.state NOT IN ('CLOSED','REJECTED','DUST') "
                "AND (r.account!=? OR r.base=? OR r.quote=?)",
                (info.exchange, account, info.quote.upper(), info.base.upper()),
            ).fetchone()
            if conflict:
                raise ManagedError('MANAGED_CROSS_ASSET_CONFLICT')
        event, state = self.core.enqueue(
            exchange=info.exchange,
            account=account,
            base=info.base,
            quote=info.quote,
            strategy_id=info.strategy_id,
            lifecycle=info.position_lifecycle_id,
            signal_id=info.signal_id,
            order_name=info.order_name,
            side=info.side,
            amount=info.amount,
            signal_sent_at=getattr(info, 'signal_sent_at', None),
            exit_type=getattr(info, 'exit_type', None),
            now=self.clock(),
            signal_ttl=self.signal_ttl,
            future_skew=self.future_skew,
            allow_missing_signal_sent_at=self.allow_missing_signal_sent_at,
        )
        if state == 'EXPIRED':
            send_managed_alert(
                self.manager.store,
                self.notify,
                dedup_key=f'SIGNAL_EXPIRED:{event}',
                code='SIGNAL_EXPIRED',
                event=event,
                exchange=info.exchange,
                base=info.base,
                quote=info.quote,
                strategy_id=info.strategy_id,
                reason=info.order_name.partition('|')[0],
                side=info.side,
                exit_type=getattr(info, 'exit_type', None),
                lifecycle=info.position_lifecycle_id,
                pos_state='REJECTED',
                detail='signal TTL exceeded at HTTP intake',
                timestamp=self.clock(),
            )
        return event, state

    def _rows(self, states):
        placeholders = ','.join('?' for _ in states)
        with self.manager.store.connect() as c:
            return c.execute(
                'SELECT e.id,e.asset,e.reason,e.requested,r.exchange,r.account,r.base,r.quote,r.strategy '
                'FROM managed_spot_events e JOIN managed_spot_routes r ON r.position=e.position '
                'WHERE e.state IN (' + placeholders + ') ORDER BY e.rowid',
                states,
            ).fetchall()

    def _event_context_meta(self, event):
        with self.manager.store.connect() as c:
            ev_row = c.execute('SELECT position FROM managed_spot_events WHERE id=?', (event,)).fetchone()
            meta_row = c.execute(
                'SELECT signal_sent_at, signal_sent_ts, exit_type, lifecycle FROM managed_spot_event_meta WHERE event=?',
                (event,),
            ).fetchone()
        return {
            'position': ev_row[0] if ev_row else None,
            'signal_sent_at': meta_row[0] if meta_row else None,
            'signal_sent_ts': meta_row[1] if meta_row else None,
            'exit_type': meta_row[2] if meta_row else None,
            'lifecycle': meta_row[3] if meta_row else None,
        }

    def _context(self, row, retry_seq=0):
        event, asset, reason, requested, exchange, account, base, quote, strategy = row
        if not self._supported(exchange) or self.account_lookup(exchange) != account:
            raise ManagedError('ACCOUNT_OR_VENUE_CHANGED')
        side = 'buy' if reason in ENTRY else 'sell'
        effective_sig = event if not retry_seq else f'{event}:r{retry_seq}'
        info = self.info_factory(
            exchange=exchange,
            base=base,
            quote=quote,
            side=side,
            type='market',
            amount=None,
            strategy_id=strategy,
            signal_id=effective_sig,
            order_name=reason,
        )
        bot = self.bot_factory(exchange, None)
        bot.init_info(info)
        client = bot.client
        if account_id(getattr(client, 'apiKey', None)) != account:
            raise ManagedError('ACCOUNT_OR_VENUE_CHANGED')
        symbol = info.unified_symbol
        market = client.market(symbol)
        if market.get('spot') is not True or market.get('contract'):
            raise ManagedError('NOT_SPOT_MARKET')
        safe_id = compute_safe_id(exchange, account, strategy, symbol, event, retry_seq=retry_seq)
        return info, bot, client, market, safe_id

    def _safe_row(self, safe_id):
        with self.manager.store.connect() as c:
            row = c.execute('SELECT data FROM safe_orders WHERE signal=?', (safe_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def _make_adapter(self, bot, info, *, exchange, account, quote, event, sent_ts, is_entry):
        if self.adapter_factory in (safe_retry.Adapter, ManagedSafeAdapter):
            with self.manager.store.connect() as c:
                reserved = self.core._other_reserved_quote(c, event, exchange, account, quote)
            return ManagedSafeAdapter(
                bot,
                info,
                signal_ttl=self.signal_ttl,
                future_skew=self.future_skew,
                quote_fee_buffer_pct=self.quote_fee_buffer_pct,
                other_reserved_quote=reserved,
                signal_sent_ts=sent_ts,
                is_managed_entry=is_entry,
            )
        return self.adapter_factory(bot, info)

    def _pending(self, row):
        event, _, reason, _, exchange, account, base, quote, strategy = row
        intent = self.core.get_intent(event)
        retry_seq = intent['retry_seq'] if intent else 0
        info, bot, client, market, safe_id = self._context(row, retry_seq=retry_seq)
        if intent and intent.get('safe_id'):
            safe_id = intent['safe_id']
        meta = self._event_context_meta(event)
        proof = self._safe_row(safe_id)
        if not proof:
            if intent and intent['stage'] == 'CLAIMED_PRE_SAFE':
                # Crash happened between Managed claim and safe_orders creation; exchange call proven unsent.
                self.core.requeue_proven_unsent(event)
                self.report('SAFE_REQUEUE', event, 'proven_unsent_no_safe_row')
                return
            self.core.unknown(event)
            send_managed_alert(
                self.manager.store,
                self.notify,
                dedup_key=f'REVIEW_NO_SAFE_ROW:{event}',
                code='REVIEW_NO_SAFE_ROW_UNPROVEN',
                event=event,
                exchange=exchange,
                base=base,
                quote=quote,
                strategy_id=strategy,
                reason=reason,
                side=info.side,
                exit_type=meta['exit_type'],
                lifecycle=meta['lifecycle'],
                pos_state='UNKNOWN',
                detail='safe_orders row missing after dispatch stage; manual verification required',
                timestamp=self.clock(),
            )
            return
        if exchange == 'BITGET' and proof['state'] not in TERMINAL:
            reconcile_bitget_row(self.manager, proof, client, self.info_factory)
            proof = self._safe_row(safe_id)
        if proof['state'] not in TERMINAL:
            if proof.get('order_id') and proof['state'] in ('ACCEPTED', 'PARTIALLY_FILLED'):
                self.core.mark_intent_stage(event, 'EXCHANGE_ACCEPTED', updated_at=self.clock())
            if proof['state'] == 'UNKNOWN':
                self.core.unknown(event)
            return
        with self.manager.store.connect() as c:
            target = c.execute('SELECT target FROM managed_spot_events WHERE id=?', (event,)).fetchone()[0]
        if (
            proof.get('symbol') != info.unified_symbol
            or proof.get('side') != info.side
            or proof.get('futures')
            or proof.get('exchange') != info.exchange
            or quantity(proof['target']) != quantity(target)
        ):
            raise ManagedError('SAFE_ORDER_BINDING')
        if not proof.get('order_id'):
            if (
                proof['state'] == 'FAILED'
                and int(proof.get('attempts') or 0) == 0
                and not quantity(proof['filled'])
                and intent
                and intent['stage'] == 'CLAIMED_PRE_SAFE'
            ):
                self.core.requeue_proven_unsent(event, increment_retry_seq=True)
                self.report('SAFE_REQUEUE', event, 'proven_unsent_pre_validation_crash')
                return
            if proof['state'] in ('FAILED', 'EXPIRED') and not quantity(proof['filled']):
                rej_state = 'EXPIRED' if proof['state'] == 'EXPIRED' else 'REJECTED'
                self.core.reject_terminal(event, state=rej_state)
                pos_row = None
                if meta['position']:
                    with self.manager.store.connect() as c:
                        pos_row = c.execute(
                            'SELECT state, remaining FROM managed_spot_positions WHERE id=?',
                            (meta['position'],),
                        ).fetchone()
                alert_code = 'SIGNAL_EXPIRED' if rej_state == 'EXPIRED' else 'ORDER_REJECTED'
                send_managed_alert(
                    self.manager.store,
                    self.notify,
                    dedup_key=f'{alert_code}:{event}',
                    code=alert_code,
                    event=event,
                    exchange=exchange,
                    base=base,
                    quote=quote,
                    strategy_id=strategy,
                    reason=reason,
                    side=info.side,
                    exit_type=meta['exit_type'],
                    lifecycle=meta['lifecycle'],
                    remaining_qty=quantity(pos_row[1]) if pos_row else None,
                    pos_state=pos_row[0] if pos_row else rej_state,
                    detail=f'safe_order={proof["state"]}',
                    timestamp=self.clock(),
                )
                return
            raise ManagedError('MISSING_ORDER_ID')

        detail = fill_evidence_detail(client, proof, base, quote)
        oid = detail['order_id']
        filled = detail['filled']
        fee = detail['base_fee']

        realized_pnl = None
        roi_pct = None
        cb_complete = None
        if info.side == 'sell' and meta['position']:
            realized_pnl, roi_pct, cb_complete = compute_position_realized_pnl(
                self.manager.store,
                meta['position'],
                quote=quote,
                base=base,
                sell_filled=filled,
                sell_base_fee=fee,
                sell_quote_total=detail['quote_total'],
                sell_fees=detail['fees'],
            )
        state = self.core.settle(
            event,
            order_id=oid,
            filled=filled,
            base_fee=fee,
            avg_price=detail['avg_price'],
            quote_cost=detail['quote_total'],
            fees=detail['fees'],
            cost_basis_complete=cb_complete if info.side == 'sell' else None,
            realized_pnl=realized_pnl,
            pnl_currency=quote.upper() if cb_complete else None,
            updated_at=self.clock(),
        )
        pos_row = None
        if meta['position']:
            with self.manager.store.connect() as c:
                pos_row = c.execute(
                    'SELECT state, remaining FROM managed_spot_positions WHERE id=?',
                    (meta['position'],),
                ).fetchone()
        code = 'FILL_' + state
        send_managed_alert(
            self.manager.store,
            self.notify,
            dedup_key=f'{code}:{event}',
            code=code,
            event=event,
            exchange=exchange,
            base=base,
            quote=quote,
            strategy_id=strategy,
            reason=reason,
            side=info.side,
            exit_type=meta['exit_type'],
            lifecycle=meta['lifecycle'],
            avg_price=detail['avg_price'],
            filled_qty=filled,
            quote_total=detail['quote_total'],
            fees=detail['fees'],
            remaining_qty=quantity(pos_row[1]) if pos_row else None,
            realized_pnl=realized_pnl,
            roi_pct=roi_pct,
            cost_basis_complete=cb_complete,
            pos_state=pos_row[0] if pos_row else None,
            detail='filled=' + str(filled) + ' base_fee=' + str(fee),
            timestamp=detail['fill_timestamp'] or self.clock(),
        )

    def _submit(self, row):
        event, asset, reason, _, exchange, account, base, quote, strategy = row
        intent = self.core.get_intent(event)
        retry_seq = intent['retry_seq'] if intent else 0
        meta = self._event_context_meta(event)
        is_entry = reason in ENTRY
        sent_ts = meta['signal_sent_ts']
        if is_entry and sent_ts is not None and (self.clock() - float(sent_ts)) > self.signal_ttl:
            if self.core.expire_queued_entry(event, updated_at=self.clock()):
                send_managed_alert(
                    self.manager.store,
                    self.notify,
                    dedup_key=f'SIGNAL_EXPIRED:{event}',
                    code='SIGNAL_EXPIRED',
                    event=event,
                    exchange=exchange,
                    base=base,
                    quote=quote,
                    strategy_id=strategy,
                    reason=reason,
                    side='buy',
                    exit_type=meta['exit_type'],
                    lifecycle=meta['lifecycle'],
                    pos_state='REJECTED',
                    detail='queued entry signal expired before submission',
                    timestamp=self.clock(),
                )
            return

        info, bot, client, market, safe_id = self._context(row, retry_seq=retry_seq)
        # Existing unresolved Legacy orders (including a different quote market) must finish first.
        with self.manager.store.connect() as c:
            pending = [json.loads(r[0]) for r in c.execute('SELECT o.data FROM safe_orders o JOIN safe_locks l ON o.signal=l.signal')]
        if any(p['asset'].startswith(exchange + ':' + account + ':') and {base, quote} & set(p['symbol'].split(':')[0].upper().split('/')) for p in pending):
            self.report('WAIT_SAFE_ORDER', event)
            return
        last = quantity(client.fetch_ticker(info.unified_symbol)['last'])
        if not last:
            raise ManagedError('INVALID_PRICE')
        balances = client.fetch_free_balance()
        available = quantity(balances.get(base, 0))

        def precision(q):
            limits = market.get('limits') or {}
            for name, value in [('amount', q), ('cost', q * last), ('market', q)]:
                lower = (limits.get(name) or {}).get('min')
                upper = (limits.get(name) or {}).get('max')
                if lower is not None and value < quantity(lower):
                    return Decimal(0)
                if upper is not None and value > quantity(upper):
                    return Decimal(0)
            result = quantity(client.amount_to_precision(info.unified_symbol, str(q)))
            for name, value in [('amount', result), ('cost', result * last), ('market', result)]:
                lower = (limits.get(name) or {}).get('min')
                upper = (limits.get(name) or {}).get('max')
                if lower is not None and value < quantity(lower):
                    return Decimal(0)
                if upper is not None and value > quantity(upper):
                    return Decimal(0)
            if is_entry and exchange in ('BYBIT', 'UPBIT', 'BITGET') and hasattr(client, 'cost_to_precision'):
                try:
                    c_prec = quantity(client.cost_to_precision(info.unified_symbol, str(result * last)))
                    if c_prec <= 0:
                        return Decimal(0)
                except Exception:
                    return Decimal(0)
            return result if quantity(float(result)) == result else Decimal(0)

        taker_raw = market.get('taker')
        taker_rate = Decimal(0)
        if taker_raw is not None:
            try:
                t_dec = quantity(taker_raw)
                if t_dec > 0:
                    taker_rate = t_dec
            except Exception:
                pass
        fee_buf = max(Decimal(str(self.quote_fee_buffer_pct)), taker_rate)

        claimed = self.core.claim(
            asset,
            precision,
            available,
            expected_event=event,
            safe_id_fn=lambda seq: compute_safe_id(exchange, account, strategy, info.unified_symbol, event, retry_seq=seq),
            now=self.clock(),
            signal_ttl=self.signal_ttl if is_entry else None,
            reserve_quote_fn=(lambda qty: qty * last * (Decimal(1) + fee_buf)) if is_entry else None,
        )
        if not claimed:
            self.report('WAIT_OR_MINIMUM', event)
            return
        _, side, target = claimed
        info.amount = float(target)
        # Preserve existing adapter conventions, avoiding OKX's second fee deduction on sells.
        price = float(last) if side == 'buy' and exchange in ('BYBIT', 'UPBIT', 'BITGET') else None
        params = {'tgtCcy': 'base_ccy'} if exchange == 'OKX' else {}
        args = (info.unified_symbol, 'market', side, float(target), price, params)
        adapter = self._make_adapter(
            bot,
            info,
            exchange=exchange,
            account=account,
            quote=quote,
            event=event,
            sent_ts=sent_ts,
            is_entry=is_entry,
        )

        def dispatch_order(*order_args):
            self.core.mark_intent_stage(event, 'DISPATCHING', updated_at=self.clock())
            return client.create_order(*order_args)

        try:
            if exchange == 'BITGET':
                execute_managed_bitget(self.manager, dispatch_order, args, info, adapter)
            else:
                self.manager.execute(dispatch_order, args, info, adapter)
        except Exception:
            proof = self._safe_row(safe_id)
            if (
                proof
                and proof.get('state') in ('FAILED', 'EXPIRED')
                and not proof.get('order_id')
                and not quantity(proof.get('filled') or 0)
            ):
                if int(proof.get('attempts') or 0) == 0:
                    self.core.mark_intent_stage(event, 'VALIDATION_REJECTED', updated_at=self.clock())
            else:
                self.core.unknown(event)
                send_managed_alert(
                    self.manager.store,
                    self.notify,
                    dedup_key=f'SUBMISSION_REVIEW:{event}',
                    code='SUBMISSION_REVIEW',
                    event=event,
                    exchange=exchange,
                    base=base,
                    quote=quote,
                    strategy_id=strategy,
                    reason=reason,
                    side=side,
                    exit_type=meta['exit_type'],
                    lifecycle=meta['lifecycle'],
                    pos_state='UNKNOWN',
                    detail='submission outcome uncertain; verify on exchange before resend',
                    timestamp=self.clock(),
                )
        self._pending(row)

    def step(self):
        # Same gate as the HTTP legacy route; Safe Retry's own mutex protects reconciliation.
        with GATE, self.manager.mutex:
            for row in self._rows(('SUBMITTING', 'UNKNOWN')):
                try:
                    self._pending(row)
                except Exception:
                    self.report('RECONCILIATION_REVIEW', row[0])
            seen = set()
            for row in self._rows(('QUEUED',)):
                if row[1] in seen:
                    continue
                seen.add(row[1])
                try:
                    self._submit(row)
                except Exception:
                    self.report('QUEUE_REVIEW', row[0])

    async def run(self):
        while not self.stop.is_set():
            try:
                await asyncio.to_thread(self.step)
            except Exception:
                self.report('WORKER_REVIEW', 'worker')
            await asyncio.sleep(1)


def route_request(info, worker):
    """Authenticated HTTP routing. Managed intake never waits on the exchange execution gate."""
    if managed(info):
        if worker is None:
            return 503, {'result': 'error', 'code': 'MANAGED_SPOT_DISABLED'}
        try:
            with INTAKE_GATE:
                event, state = worker.enqueue(info)
        except ManagedError as exc:
            return 409, {'result': 'error', 'code': str(exc)}
        return (
            202 if state in ('QUEUED', 'SUBMITTING', 'UNKNOWN') else 200 if state == 'SETTLED' else 409
        ), {'result': 'managed', 'event_id': event, 'state': state}
    if worker is not None:
        try:
            with INTAKE_GATE:
                worker.legacy_guard(info)
        except ManagedError as exc:
            return 409, {'result': 'error', 'code': str(exc)}
    return None
