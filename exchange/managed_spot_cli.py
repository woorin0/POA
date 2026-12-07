"""Local SQLite + Exchange Admin CLI for Managed Spot recovery (P0-4).

Read-only inspection and recovery planning never mutate databases or place orders.
Mutations (reconcile, cleanup-sell, track-dust, handover) require --execute,
enforce terminal exchange evidence / idempotency keys, and never close blindly
or sell account-wide balances.
"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import sys
import time
from types import SimpleNamespace

from . import safe_retry
from .managed_spot import ENTRY, FINAL, ManagedError, ManagedSpot, key as spot_key, quantity
from .managed_spot_alerts import compute_position_realized_pnl, deliver_managed_alerts, queue_managed_alert, send_managed_alert
from .managed_spot_venues import (
    ManagedSafeAdapter,
    execute_managed_bitget,
    fill_evidence_detail,
    reconcile_bitget_row,
)
from .managed_spot_worker import TERMINAL, account_id, compute_safe_id


class ReadOnlyStore(safe_retry.Store):
    def __init__(self, path):
        self.path = str(Path(path).resolve())

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(Path(self.path).as_uri() + '?mode=ro', uri=True, timeout=5)) as connection:
            yield connection


def _load_runtime(db_path: str | None = None, *, execute=False):
    from . import get_bot
    from .model import OrderRequest
    from .utility import log_message, settings

    if db_path:
        settings = settings.copy(update={'SAFE_RETRY_DB_PATH': str(db_path)})
    if execute:
        # This CLI process owns the ledger until it exits, just like the service.
        # Enable Safe Retry's safety prerequisites for the explicit recovery command.
        cli_settings = settings.copy(update={
            'SAFE_RETRY_ENABLED': True,
            'ORDER_RECONCILIATION_ENABLED': True,
            'DUPLICATE_SIGNAL_PROTECTION': True,
            'PERSIST_ORDER_STATE': True,
            'RETRY_DISCORD_ALERTS': False,
        })
        manager = safe_retry.get_manager(cli_settings)
        store = manager.store
    else:
        store = ReadOnlyStore(settings.SAFE_RETRY_DB_PATH)
        manager = safe_retry.Manager(store)
    return store, manager, get_bot, OrderRequest, log_message, settings


def inspect_ledger(store: safe_retry.Store) -> dict:
    with store.connect() as c:
        positions = [
            {
                'position': r[0], 'scope': r[1], 'asset': r[2], 'state': r[3],
                'tv_remaining': r[4], 'remaining': r[5],
                'exchange': r[6], 'account': r[7], 'base': r[8], 'quote': r[9], 'strategy': r[10],
            }
            for r in c.execute(
                'SELECT p.id, p.scope, p.asset, p.state, p.tv_remaining, p.remaining, '
                'r.exchange, r.account, r.base, r.quote, r.strategy '
                'FROM managed_spot_positions p LEFT JOIN managed_spot_routes r ON r.position=p.id '
                'ORDER BY p.rowid'
            ).fetchall()
        ]
        events = [
            {
                'event': r[0], 'position': r[1], 'asset': r[2], 'reason': r[3],
                'requested': r[4], 'state': r[5], 'target': r[6], 'evidence': r[7],
                'intent_stage': r[8], 'safe_id': r[9], 'retry_seq': r[10],
            }
            for r in c.execute(
                'SELECT e.id, e.position, e.asset, e.reason, e.requested, e.state, e.target, e.evidence, '
                'i.stage, i.safe_id, i.retry_seq '
                'FROM managed_spot_events e LEFT JOIN managed_spot_submission_intents i ON i.event=e.id '
                'ORDER BY e.rowid'
            ).fetchall()
        ]
        dust = [
            {
                'dust_id': r[0], 'position': r[1], 'exchange': r[2], 'account': r[3],
                'base': r[4], 'quote': r[5], 'strategy': r[6], 'dust_qty': r[7],
                'reason': r[8], 'status': r[9],
            }
            for r in c.execute(
                'SELECT id, position, exchange, account, base, quote, strategy, dust_qty, reason, status '
                'FROM managed_spot_dust ORDER BY rowid'
            ).fetchall()
        ]
    safe_pending = store.pending()
    needs_attention = [p for p in positions if p['state'] in ('REVIEW', 'PENDING') or quantity(p['remaining']) > 0]
    unresolved_events = [e for e in events if e['state'] in ('QUEUED', 'SUBMITTING', 'UNKNOWN', 'REVIEW')]
    return {
        'positions': positions,
        'needs_attention': needs_attention,
        'unresolved_events': unresolved_events,
        'dust': dust,
        'safe_pending': safe_pending,
    }


def _symbol_bot_client(bot_factory, info_factory, *, exchange: str, base: str, quote: str, side: str, amount: float | None = None, strategy: str = 'DualLong|AUTO1|CLI'):
    info = info_factory(
        exchange=exchange, base=base, quote=quote, side=side, type='market',
        amount=amount, strategy_id=strategy,
    )
    bot = bot_factory(exchange, None)
    bot.init_info(info)
    return info, bot, bot.client


def _sell_rounding(client, market: dict, symbol: str, qty: Decimal, last: Decimal) -> tuple[Decimal, str]:
    limits = market.get('limits') or {}
    for name, value in [('amount', qty), ('cost', qty * last), ('market', qty)]:
        lower = (limits.get(name) or {}).get('min')
        upper = (limits.get(name) or {}).get('max')
        if lower is not None and value < quantity(lower):
            return Decimal(0), f'BELOW_MIN_{name.upper()}'
        if upper is not None and value > quantity(upper):
            return Decimal(0), f'ABOVE_MAX_{name.upper()}'
    rounded = quantity(client.amount_to_precision(symbol, str(qty)))
    for name, value in [('amount', rounded), ('cost', rounded * last), ('market', rounded)]:
        lower = (limits.get(name) or {}).get('min')
        upper = (limits.get(name) or {}).get('max')
        if lower is not None and value < quantity(lower):
            return Decimal(0), f'BELOW_MIN_{name.upper()}_AFTER_PRECISION'
        if upper is not None and value > quantity(upper):
            return Decimal(0), f'ABOVE_MAX_{name.upper()}_AFTER_PRECISION'
    if rounded <= 0 or quantity(float(rounded)) != rounded:
        return Decimal(0), 'PRECISION_ZERO'
    return rounded, 'SELLABLE'


def audit_balances(store: safe_retry.Store, bot_factory, info_factory, settings) -> list[dict]:
    with store.connect() as c:
        rows = c.execute(
            "SELECT p.asset, r.exchange, r.account, r.base, r.quote, p.state, p.remaining "
            "FROM managed_spot_positions p JOIN managed_spot_routes r ON r.position=p.id"
        ).fetchall()
        dust_rows = c.execute(
            "SELECT asset, exchange, account, base, quote, dust_qty FROM managed_spot_dust WHERE status='TRACKED'"
        ).fetchall()

    grouped: dict[str, dict] = {}
    for asset, ex, acct, base, quote, st, rem_s in rows:
        g = grouped.setdefault(asset, {
            'asset': asset, 'exchange': ex, 'account': acct, 'base': base, 'quote': quote,
            'active_owned': Decimal(0), 'dust_tracked': Decimal(0), 'positions': 0,
        })
        if st not in ('CLOSED', 'REJECTED', 'DUST'):
            g['active_owned'] += quantity(rem_s)
            g['positions'] += 1
    for asset, ex, acct, base, quote, dq in dust_rows:
        g = grouped.setdefault(asset, {
            'asset': asset, 'exchange': ex, 'account': acct, 'base': base, 'quote': quote,
            'active_owned': Decimal(0), 'dust_tracked': Decimal(0), 'positions': 0,
        })
        g['dust_tracked'] += quantity(dq)

    results = []
    for asset, g in sorted(grouped.items()):
        _, _, client = _symbol_bot_client(bot_factory, info_factory, exchange=g['exchange'], base=g['base'], quote=g['quote'], side='sell')
        free_map = client.fetch_free_balance()
        free_qty = quantity(free_map.get(g['base'], 0))
        expected = g['active_owned'] + g['dust_tracked']
        delta = free_qty - expected
        if free_qty < g['active_owned']:
            status = 'SHORTFALL'
        elif delta < 0:
            status = 'DUST_SHORTFALL'
        elif delta > 0:
            status = 'SURPLUS_EXTERNAL_OR_MANUAL'
        else:
            status = 'MATCH'
        results.append({
            'asset': asset,
            'exchange': g['exchange'],
            'base': g['base'],
            'active_owned': str(g['active_owned']),
            'dust_tracked': str(g['dust_tracked']),
            'expected_wallet': str(expected),
            'exchange_free': str(free_qty),
            'delta': str(delta),
            'status': status,
        })
    return results


def plan_recovery(store: safe_retry.Store, bot_factory, info_factory, settings) -> dict:
    """Pure read-only analysis of REVIEW, UNKNOWN, SUBMITTING, and wallet mismatches."""
    snap = inspect_ledger(store)
    bal_map = {b['asset']: b for b in audit_balances(store, bot_factory, info_factory, settings)}
    actions = []
    for ev in snap['unresolved_events']:
        if ev['state'] not in ('SUBMITTING', 'UNKNOWN'):
            continue
        pos = next((p for p in snap['positions'] if p['position'] == ev['position']), None)
        if not pos:
            continue
        ex, acct, base, quote, strat = pos['exchange'], pos['account'], pos['base'], pos['quote'], pos['strategy']
        safe_id = ev['safe_id'] or compute_safe_id(ex, acct, strat, f'{base}/{quote}', ev['event'], retry_seq=int(ev['retry_seq'] or 0))
        with store.connect() as c:
            sr = c.execute('SELECT data FROM safe_orders WHERE signal=?', (safe_id,)).fetchone()
        proof = json.loads(sr[0]) if sr else None
        if not proof:
            if ev['intent_stage'] == 'CLAIMED_PRE_SAFE':
                actions.append({'kind': 'EVENT', 'event': ev['event'], 'action': 'SAFE_REQUEUE', 'reason': 'PROVEN_UNSENT_NO_SAFE_ROW'})
            else:
                actions.append({'kind': 'EVENT', 'event': ev['event'], 'action': 'MANUAL_EXCHANGE_CHECK_REQUIRED', 'reason': 'MISSING_SAFE_ROW_POST_DISPATCH'})
        elif proof['state'] not in TERMINAL:
            actions.append({'kind': 'EVENT', 'event': ev['event'], 'action': 'RECONCILE_POLL', 'safe_state': proof['state']})
        else:
            actions.append({'kind': 'EVENT', 'event': ev['event'], 'action': 'RECONCILE_SETTLE', 'safe_state': proof['state'], 'order_id': proof.get('order_id')})

    for pos in snap['positions']:
        if pos['state'] != 'REVIEW':
            continue
        rem = quantity(pos['remaining'])
        if rem <= 0:
            actions.append({'kind': 'POSITION', 'position': pos['position'], 'action': 'RECONCILE_CHECK', 'remaining': str(rem)})
            continue
        bal = bal_map.get(pos['asset'], {})
        if bal.get('status') == 'SHORTFALL':
            actions.append({
                'kind': 'POSITION', 'position': pos['position'], 'exchange': pos['exchange'],
                'symbol': f"{pos['base']}/{pos['quote']}", 'remaining': str(rem),
                'action': 'MANUAL_BALANCE_SHORTFALL_BLOCKED', 'wallet_free': bal.get('exchange_free'),
            })
            continue
        info, bot, client = _symbol_bot_client(bot_factory, info_factory, exchange=pos['exchange'], base=pos['base'], quote=pos['quote'], side='sell', strategy=pos['strategy'])
        market = client.market(info.unified_symbol)
        last = quantity(client.fetch_ticker(info.unified_symbol)['last'])
        rounded, reason_code = _sell_rounding(client, market, info.unified_symbol, rem, last)
        if rounded <= 0:
            actions.append({
                'kind': 'POSITION', 'position': pos['position'], 'exchange': pos['exchange'],
                'symbol': info.unified_symbol, 'remaining': str(rem),
                'action': 'TRACK_DUST', 'reason': reason_code,
            })
        else:
            actions.append({
                'kind': 'POSITION', 'position': pos['position'], 'exchange': pos['exchange'],
                'symbol': info.unified_symbol, 'remaining': str(rem), 'target': str(rounded),
                'action': 'CLEANUP_SELL', 'reason': 'SELLABLE_REVIEW_REMAINDER',
            })
    return {'balances': list(bal_map.values()), 'actions': actions}


def reconcile_events(manager: safe_retry.Manager, bot_factory, info_factory, settings, *, notify=None, execute: bool = False) -> dict:
    core = ManagedSpot(manager.store) if execute else None
    snap = inspect_ledger(manager.store)
    results = []
    for ev in snap['unresolved_events']:
        if ev['state'] not in ('SUBMITTING', 'UNKNOWN'):
            continue
        pos = next((p for p in snap['positions'] if p['position'] == ev['position']), None)
        if not pos:
            continue
        ex, acct, base, quote, strat = pos['exchange'], pos['account'], pos['base'], pos['quote'], pos['strategy']
        retry_seq = int(ev['retry_seq'] or 0)
        safe_id = ev['safe_id'] or compute_safe_id(ex, acct, strat, f'{base}/{quote}', ev['event'], retry_seq=retry_seq)
        with manager.store.connect() as c:
            sr = c.execute('SELECT data FROM safe_orders WHERE signal=?', (safe_id,)).fetchone()
        proof = json.loads(sr[0]) if sr else None
        if not proof:
            if ev['intent_stage'] == 'CLAIMED_PRE_SAFE':
                item = {'event': ev['event'], 'action': 'SAFE_REQUEUE', 'executed': execute}
                if execute:
                    core.requeue_proven_unsent(ev['event'])
                    core.record_audit('RECONCILE_REQUEUE', pos['position'], {'event': ev['event']})
                results.append(item)
            else:
                results.append({'event': ev['event'], 'action': 'UNPROVEN_UNKNOWN_HELD', 'executed': False})
            continue
        info, bot, client = _symbol_bot_client(bot_factory, info_factory, exchange=ex, base=base, quote=quote, side='buy' if ev['reason'] in ENTRY else 'sell', strategy=strat)
        if proof['state'] not in TERMINAL:
            if not execute:
                results.append({'event': ev['event'], 'action': 'WOULD_POLL_EXCHANGE', 'safe_state': proof['state'], 'executed': False})
                continue
            if ex == 'BITGET':
                reconcile_bitget_row(manager, proof, client, info_factory)
            else:
                obs = ManagedSafeAdapter(bot, info).reconcile(proof)
                if obs:
                    with manager.mutex:
                        manager.record(proof, obs)
            with manager.store.connect() as c:
                sr = c.execute('SELECT data FROM safe_orders WHERE signal=?', (safe_id,)).fetchone()
            proof = json.loads(sr[0])
        if proof['state'] not in TERMINAL:
            results.append({'event': ev['event'], 'action': 'STILL_NON_TERMINAL', 'safe_state': proof['state'], 'executed': False})
            continue
        if not proof.get('order_id'):
            if proof['state'] == 'FAILED' and int(proof.get('attempts') or 0) == 0 and not quantity(proof['filled']) and ev['intent_stage'] == 'CLAIMED_PRE_SAFE':
                if execute:
                    core.requeue_proven_unsent(ev['event'], increment_retry_seq=True)
                    core.record_audit('RECONCILE_REQUEUE_PRE_VAL', pos['position'], {'event': ev['event']})
                results.append({'event': ev['event'], 'action': 'SAFE_REQUEUE_PRE_VALIDATION', 'executed': execute})
                continue
            if proof['state'] in ('FAILED', 'EXPIRED') and not quantity(proof['filled']):
                if execute:
                    core.reject_terminal(ev['event'], state='EXPIRED' if proof['state'] == 'EXPIRED' else 'REJECTED')
                    core.record_audit('RECONCILE_REJECT', pos['position'], {'event': ev['event'], 'safe_state': proof['state']})
                results.append({'event': ev['event'], 'action': 'REJECT_TERMINAL', 'safe_state': proof['state'], 'executed': execute})
                continue
            results.append({'event': ev['event'], 'action': 'MISSING_ORDER_ID_BLOCKED', 'executed': False})
            continue
        detail = fill_evidence_detail(client, proof, base, quote)
        if not execute:
            results.append({'event': ev['event'], 'action': 'WOULD_SETTLE', 'order_id': detail['order_id'], 'filled': str(detail['filled']), 'executed': False})
            continue
        cb_ok = None
        rpnl = None
        roi = None
        if info.side == 'sell':
            rpnl, roi, cb_ok = compute_position_realized_pnl(
                manager.store, pos['position'], quote=quote, base=base,
                sell_filled=detail['filled'], sell_base_fee=detail['base_fee'],
                sell_quote_total=detail['quote_total'], sell_fees=detail['fees'],
            )
        def record_fill(c, state, pos_state, remaining):
            queue_managed_alert(
                c,
                dedup_key=f'RECOVERY_RECONCILED:{ev["event"]}:{state}',
                code='RECOVERY_RECONCILED', event=ev['event'], exchange=ex, base=base, quote=quote,
                strategy_id=strat, reason=ev['reason'], side=info.side, avg_price=detail['avg_price'],
                filled_qty=detail['filled'], quote_total=detail['quote_total'], fees=detail['fees'],
                remaining_qty=remaining, realized_pnl=rpnl, roi_pct=roi,
                cost_basis_complete=cb_ok, pos_state=pos_state,
                detail=f'CLI reconcile order={detail["order_id"]}', timestamp=time.time(),
            )

        st = core.settle(
            ev['event'], order_id=detail['order_id'], filled=detail['filled'], base_fee=detail['base_fee'],
            avg_price=detail['avg_price'], quote_cost=detail['quote_total'], fees=detail['fees'],
            cost_basis_complete=cb_ok, realized_pnl=rpnl, pnl_currency=quote.upper() if cb_ok else None,
            notification=record_fill,
        )
        core.record_audit('RECONCILE_SETTLE', pos['position'], {'event': ev['event'], 'order_id': detail['order_id'], 'state': st})
        deliver_managed_alerts(manager.store, notify)
        results.append({'event': ev['event'], 'action': 'SETTLED', 'state': st, 'executed': True})
    return {'results': results}


def cleanup_sell_position(
    manager: safe_retry.Manager,
    bot_factory,
    info_factory,
    settings,
    *,
    position: str,
    cleanup_id: str,
    notify=None,
    execute: bool = False,
    allow_open: bool = False,
) -> dict:
    if not cleanup_id or not isinstance(cleanup_id, str):
        raise ManagedError('CLEANUP_ID_REQUIRED')
    core = ManagedSpot(manager.store) if execute else None
    with manager.store.connect() as c:
        p = c.execute('SELECT scope, asset, state, remaining FROM managed_spot_positions WHERE id=?', (position,)).fetchone()
        if not p:
            raise ManagedError('UNKNOWN_POSITION')
        scope, asset, state, rem_s = p
        cleanup_event = spot_key(scope, f'CLI_CLEANUP|{position}|{cleanup_id}')
        prior = c.execute('SELECT state, target, evidence FROM managed_spot_events WHERE id=?', (cleanup_event,)).fetchone()
        if prior and prior[0] in ('SETTLED', 'REVIEW'):
            return {'action': 'CLEANUP_SELL', 'status': f'ALREADY_{prior[0]}', 'event': cleanup_event, 'executed': False}
        if prior:
            return {'action': 'CLEANUP_SELL', 'status': f'PENDING_{prior[0]}', 'event': cleanup_event, 'executed': False}
        r = c.execute('SELECT exchange, account, base, quote, strategy FROM managed_spot_routes WHERE position=?', (position,)).fetchone()
        if not r:
            raise ManagedError('MISSING_POSITION_ROUTE')
        ex, acct, base, quote, strat = r
        in_flight = c.execute(
            "SELECT 1 FROM managed_spot_events WHERE position=? AND state IN ('QUEUED','SUBMITTING','UNKNOWN')",
            (position,),
        ).fetchone()
    if state not in (('REVIEW', 'OPEN') if allow_open else ('REVIEW',)):
        raise ManagedError('POSITION_NOT_ELIGIBLE_FOR_CLEANUP')
    if in_flight:
        with manager.store.connect() as c:
            if c.execute(
                """SELECT 1 FROM managed_spot_events e
                   LEFT JOIN managed_spot_submission_intents i ON i.event=e.id
                   WHERE e.position=? AND (e.state IN ('SUBMITTING','UNKNOWN') OR
                   (e.state='QUEUED' AND (e.evidence IS NOT NULL OR
                    i.stage NOT IN ('REQUEUED_UNSENT'))))""", (position,),
            ).fetchone():
                raise ManagedError('IN_FLIGHT_EVENTS_PRESENT')
    rem = quantity(rem_s)
    if rem <= 0:
        raise ManagedError('NO_REMAINING_TO_SELL')

    if account_id(getattr(settings, f'{ex}_KEY', None)) != acct:
        raise ManagedError('ACCOUNT_OR_VENUE_CHANGED')
    with manager.store.connect() as c:
        pending = [json.loads(x[0]) for x in c.execute('SELECT o.data FROM safe_orders o JOIN safe_locks l ON o.signal=l.signal')]
        if any(p['asset'].startswith(ex + ':' + acct + ':') and {base, quote} & set(p['symbol'].split(':')[0].upper().split('/')) for p in pending):
            raise ManagedError('PENDING_SAFE_ORDER_PRESENT')
        owned_active = sum(
            (quantity(x[0]) for x in c.execute("SELECT remaining FROM managed_spot_positions WHERE asset=? AND state NOT IN ('CLOSED','REJECTED','DUST')", (asset,)).fetchall()),
            Decimal(0),
        )
        owned_active += sum(
            (quantity(row[0]) for row in c.execute(
                "SELECT dust_qty FROM managed_spot_dust WHERE asset=? AND status='TRACKED'", (asset,),
            )), Decimal(0),
        )

    info, bot, client = _symbol_bot_client(bot_factory, info_factory, exchange=ex, base=base, quote=quote, side='sell', strategy=strat)
    market = client.market(info.unified_symbol)
    last = quantity(client.fetch_ticker(info.unified_symbol)['last'])
    free_base = quantity(client.fetch_free_balance().get(base, 0))
    if free_base < owned_active:
        raise ManagedError('MANUAL_BALANCE_SHORTFALL_BLOCKED')
    rounded, code = _sell_rounding(client, market, info.unified_symbol, rem, last)
    if rounded <= 0:
        raise ManagedError(f'CLEANUP_UNSELLABLE_{code}_USE_TRACK_DUST')

    if not execute:
        return {
            'action': 'CLEANUP_SELL_DRY_RUN',
            'position': position,
            'exchange': ex,
            'symbol': info.unified_symbol,
            'position_remaining': str(rem),
            'sell_target': str(rounded),
            'wallet_free': str(free_base),
            'executed': False,
        }

    exec_sig = f'{cleanup_event}:cli'
    exec_info = info_factory(
        exchange=ex, base=base, quote=quote, side='sell', type='market',
        amount=float(rounded), strategy_id=strat, signal_id=exec_sig, order_name='CLI_CLEANUP_SELL',
    )
    bot.init_info(exec_info)
    safe_id = compute_safe_id(ex, acct, strat, exec_info.unified_symbol, exec_sig)
    with manager.store.connect() as c:
        core.discard_queued(c, position)
        if c.execute(
            "SELECT 1 FROM managed_spot_events WHERE position=? AND state IN ('QUEUED','SUBMITTING','UNKNOWN')",
            (position,),
        ).fetchone():
            raise ManagedError('IN_FLIGHT_EVENTS_PRESENT')
        c.execute(
            'INSERT INTO managed_spot_events (id, position, asset, reason, requested, state, target, evidence) VALUES (?,?,?,?,?,?,?,?)',
            (cleanup_event, position, asset, 'HL_EXIT', str(rem), 'SUBMITTING', str(rounded), None),
        )
        c.execute(
            'INSERT OR REPLACE INTO managed_spot_submission_intents (event, safe_id, stage, retry_seq, reserved_quote, updated_at) VALUES (?,?,?,0,"0",?)',
            (cleanup_event, safe_id, 'CLAIMED_PRE_SAFE', time.time()),
        )
    params = {'tgtCcy': 'base_ccy'} if ex == 'OKX' else {}
    args = (exec_info.unified_symbol, 'market', 'sell', float(rounded), None, params)
    adapter = ManagedSafeAdapter(bot, exec_info, is_managed_entry=False)

    def dispatch_cleanup(*order_args):
        core.mark_intent_stage(cleanup_event, 'DISPATCHING')
        return client.create_order(*order_args)

    try:
        if ex == 'BITGET':
            execute_managed_bitget(manager, dispatch_cleanup, args, exec_info, adapter)
        else:
            manager.execute(dispatch_cleanup, args, exec_info, adapter)
    except Exception:
        core.unknown(cleanup_event)
        raise

    with manager.store.connect() as c:
        sr = c.execute('SELECT data FROM safe_orders WHERE signal=?', (safe_id,)).fetchone()
    proof = json.loads(sr[0])
    if proof['state'] not in TERMINAL:
        if proof.get('order_id') and proof['state'] in ('ACCEPTED', 'PARTIALLY_FILLED'):
            core.mark_intent_stage(cleanup_event, 'EXCHANGE_ACCEPTED')
        else:
            core.unknown(cleanup_event)
        return {
            'action': 'CLEANUP_SELL_PENDING_RECONCILE',
            'position': position,
            'event': cleanup_event,
            'safe_state': proof['state'],
            'order_id': proof.get('order_id'),
            'executed': True,
        }
    detail = fill_evidence_detail(client, proof, base, quote)
    rpnl, roi, cb_ok = compute_position_realized_pnl(
        manager.store, position, quote=quote, base=base,
        sell_filled=detail['filled'], sell_base_fee=detail['base_fee'],
        sell_quote_total=detail['quote_total'], sell_fees=detail['fees'],
    )
    def record_fill(c, state, pos_state, remaining):
        queue_managed_alert(
            c,
            dedup_key=f'RECOVERY_CLEANUP_SELL:{cleanup_event}',
            code='RECOVERY_CLEANUP_SELL', event=cleanup_event, exchange=ex, base=base, quote=quote,
            strategy_id=strat, reason='CLI_CLEANUP_SELL', side='sell', avg_price=detail['avg_price'],
            filled_qty=detail['filled'], quote_total=detail['quote_total'], fees=detail['fees'],
            remaining_qty=remaining, realized_pnl=rpnl, roi_pct=roi,
            cost_basis_complete=cb_ok, pos_state=pos_state, detail=f'cleanup_id={cleanup_id}', timestamp=time.time(),
        )

    core.settle(
        cleanup_event, order_id=detail['order_id'], filled=detail['filled'], base_fee=detail['base_fee'],
        avg_price=detail['avg_price'], quote_cost=detail['quote_total'], fees=detail['fees'],
        cost_basis_complete=cb_ok, realized_pnl=rpnl, pnl_currency=quote.upper() if cb_ok else None,
        notification=record_fill,
    )
    with manager.store.connect() as c:
        p_after = c.execute('SELECT state, remaining FROM managed_spot_positions WHERE id=?', (position,)).fetchone()
    core.record_audit('CLEANUP_SELL', position, {
        'cleanup_id': cleanup_id, 'order_id': detail['order_id'], 'filled': str(detail['filled']),
        'post_state': p_after[0], 'post_remaining': p_after[1],
    })
    deliver_managed_alerts(manager.store, notify)
    return {
        'action': 'CLEANUP_SELL',
        'position': position,
        'order_id': detail['order_id'],
        'filled': str(detail['filled']),
        'post_state': p_after[0],
        'post_remaining': p_after[1],
        'executed': True,
    }


def track_dust_position(
    store: safe_retry.Store,
    bot_factory,
    info_factory,
    *,
    position: str,
    notify=None,
    execute: bool = False,
) -> dict:
    core = ManagedSpot(store) if execute else None
    with store.connect() as c:
        p = c.execute('SELECT state, remaining FROM managed_spot_positions WHERE id=?', (position,)).fetchone()
        if not p:
            raise ManagedError('UNKNOWN_POSITION')
        r = c.execute('SELECT exchange, account, base, quote, strategy FROM managed_spot_routes WHERE position=?', (position,)).fetchone()
        if not r:
            raise ManagedError('MISSING_POSITION_ROUTE')
    state, rem_s = p
    ex, _, base, quote, strat = r
    rem = quantity(rem_s)
    if state != 'REVIEW' or rem <= 0:
        raise ManagedError('INVALID_DUST_STATE')
    info, _, client = _symbol_bot_client(bot_factory, info_factory, exchange=ex, base=base, quote=quote, side='sell', strategy=strat)
    market = client.market(info.unified_symbol)
    last = quantity(client.fetch_ticker(info.unified_symbol)['last'])
    rounded, code = _sell_rounding(client, market, info.unified_symbol, rem, last)
    if rounded > 0:
        raise ManagedError('POSITION_IS_SELLABLE_USE_CLEANUP_SELL')
    if not execute:
        return {'action': 'TRACK_DUST_DRY_RUN', 'position': position, 'dust_qty': str(rem), 'reason': code, 'executed': False}
    dust_id, dq = core.track_dust(position, reason=code)
    send_managed_alert(
        store, notify,
        dedup_key=f'RECOVERY_DUST_TRACKED:{dust_id}',
        code='RECOVERY_DUST_TRACKED', event=dust_id, exchange=ex, base=base, quote=quote,
        strategy_id=strat, reason='CLI_TRACK_DUST', side=None, remaining_qty=Decimal(0),
        dust_qty=dq, pos_state='DUST', detail=code, timestamp=time.time(),
    )
    return {'action': 'TRACK_DUST', 'position': position, 'dust_id': dust_id, 'dust_qty': str(dq), 'reason': code, 'executed': True}


def handover_position(
    manager: safe_retry.Manager,
    bot_factory,
    info_factory,
    settings,
    *,
    position: str,
    to_strategy_id: str | None = None,
    close_with_sell: bool = False,
    cleanup_id: str | None = None,
    notify=None,
    execute: bool = False,
) -> dict:
    if bool(to_strategy_id) == bool(close_with_sell):
        raise ManagedError('SPECIFY_EXACTLY_ONE_HANDOVER_MODE')
    if to_strategy_id:
        raise ManagedError('HANDOVER_REQUIRES_VERIFIED_CLOSE')
    return cleanup_sell_position(
        manager, bot_factory, info_factory, settings,
        position=position, cleanup_id=cleanup_id or '', notify=notify, execute=execute, allow_open=True,
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='POA Managed Spot Local Admin Recovery CLI')
    parser.add_argument('--db', default=None, help='Override SAFE_RETRY_DB_PATH')
    sub = parser.add_subparsers(dest='cmd', required=True)
    sub.add_parser('inspect', help='Read-only ledger inspection')
    sub.add_parser('balance-audit', help='Read-only balance reconciliation against exchange')
    sub.add_parser('plan', help='Read-only recovery plan')
    rec = sub.add_parser('reconcile', help='Reconcile UNKNOWN/SUBMITTING orders with exchange')
    rec.add_argument('--execute', action='store_true')
    cs = sub.add_parser('cleanup-sell', help='Sell verified remainder of a single REVIEW position')
    cs.add_argument('--position', required=True)
    cs.add_argument('--cleanup-id', required=True)
    cs.add_argument('--execute', action='store_true')
    td = sub.add_parser('track-dust', help='Isolate provably sub-minimum remainder as DUST')
    td.add_argument('--position', required=True)
    td.add_argument('--execute', action='store_true')
    ho = sub.add_parser('handover', help='Transfer or close an existing position on alert recreation / instance change')
    ho.add_argument('--position', required=True)
    ho.add_argument('--to-strategy-id', default=None)
    ho.add_argument('--close-with-sell', action='store_true')
    ho.add_argument('--cleanup-id', default=None)
    ho.add_argument('--execute', action='store_true')

    args = parser.parse_args(argv)
    execute = getattr(args, 'execute', False)
    try:
        return _run_command(args, execute)
    except (ManagedError, OSError, sqlite3.Error, safe_retry.SafetyError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _run_command(args, execute):
    store, manager, bot_factory, info_factory, log_msg, settings = _load_runtime(args.db, execute=execute)
    if args.cmd == 'inspect':
        out = inspect_ledger(store)
    elif args.cmd == 'balance-audit':
        out = {'balances': audit_balances(store, bot_factory, info_factory, settings)}
    elif args.cmd == 'plan':
        out = plan_recovery(store, bot_factory, info_factory, settings)
    elif args.cmd == 'reconcile':
        out = reconcile_events(manager, bot_factory, info_factory, settings, notify=log_msg, execute=args.execute)
    elif args.cmd == 'cleanup-sell':
        out = cleanup_sell_position(manager, bot_factory, info_factory, settings, position=args.position, cleanup_id=args.cleanup_id, notify=log_msg, execute=args.execute)
    elif args.cmd == 'track-dust':
        out = track_dust_position(store, bot_factory, info_factory, position=args.position, notify=log_msg, execute=args.execute)
    else:
        out = handover_position(manager, bot_factory, info_factory, settings, position=args.position, to_strategy_id=args.to_strategy_id, close_with_sell=args.close_with_sell, cleanup_id=args.cleanup_id, notify=log_msg, execute=args.execute)
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
