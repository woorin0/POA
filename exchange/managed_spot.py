"""Durable managed-spot accounting core. Uses Safe Retry Store.connect().
No exchange I/O: callers must submit once and reconcile terminal execution evidence.
Only a single execution owner may use an account/base across managed and legacy routes.
"""
from decimal import Decimal
import hashlib
import json


class ManagedError(ValueError):
    pass


def quantity(value):
    try:
        q = Decimal(str(value))
        if q.is_finite() and q >= 0:
            return q
    except Exception:
        pass
    raise ManagedError('INVALID_QUANTITY')


def key(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()


ENTRY = {'HL_ENTRY', 'LL_ENTRY'}
PARTIAL = {'HL_TP_PARTIAL'}
FINAL = {'HL_TP_FINAL', 'HL_SL', 'HL_SL_GUARD', 'HL_SL_REMAINDER', 'TR HL',
         'HL_INVALID_RISK', 'HL_EXIT', 'LL_TP', 'LL_SL', 'LL_SL_GUARD',
         'LL_INVALID_RISK', 'LL_EXIT'}


class ManagedSpot:
    def __init__(self, store):
        self.store = store
        with store.connect() as c:
            c.execute('CREATE TABLE IF NOT EXISTS managed_spot_positions (id TEXT PRIMARY KEY, scope TEXT NOT NULL, asset TEXT NOT NULL, state TEXT NOT NULL, tv_remaining TEXT NOT NULL, remaining TEXT NOT NULL)')
            c.execute('CREATE TABLE IF NOT EXISTS managed_spot_events (id TEXT PRIMARY KEY, position TEXT NOT NULL, asset TEXT NOT NULL, reason TEXT NOT NULL, requested TEXT NOT NULL, state TEXT NOT NULL, target TEXT, evidence TEXT)')
            c.execute('CREATE INDEX IF NOT EXISTS managed_spot_queue ON managed_spot_events(asset,state)')
            c.execute('CREATE TABLE IF NOT EXISTS managed_spot_routes (position TEXT PRIMARY KEY, exchange TEXT NOT NULL, account TEXT NOT NULL, base TEXT NOT NULL, quote TEXT NOT NULL, strategy TEXT NOT NULL)')

    def enqueue(self, *, exchange, account, base, quote, strategy_id, lifecycle, signal_id, order_name, side, amount):
        """Authenticated spot requests only; account must be server-derived, not caller supplied."""
        q = quantity(amount)
        if not all(isinstance(v, str) and v for v in (exchange, account, base, quote, strategy_id, lifecycle, signal_id, order_name)) or q <= 0:
            raise ManagedError('INVALID_SIGNAL')
        prefix = strategy_id + '|'
        if not lifecycle.startswith(prefix):
            raise ManagedError('INVALID_LIFECYCLE')
        leg = lifecycle[len(prefix):].split('|')[0]
        if leg not in ('HL', 'LL'):
            raise ManagedError('INVALID_LIFECYCLE')
        reason, sep, suffix = order_name.partition('|')
        if not sep or not suffix.startswith(lifecycle + '|'):
            raise ManagedError('INVALID_ORDER_NAME')
        stage = suffix[len(lifecycle)+1:]
        valid_ids = {lifecycle + '|' + reason + '|' + stage}
        if reason in {'HL_SL','HL_SL_GUARD','LL_SL','LL_SL_GUARD'}:
            valid_ids.add(lifecycle + '|SL|FULL')
        if signal_id not in valid_ids or not stage:
            raise ManagedError('INVALID_SIGNAL_BINDING')
        if reason not in ENTRY | PARTIAL | FINAL or (reason in ENTRY) != (side == 'buy') or side not in ('buy','sell'):
            raise ManagedError('INVALID_REASON')
        if reason != 'TR HL' and not reason.startswith(leg + '_') or reason == 'TR HL' and leg != 'HL':
            raise ManagedError('INVALID_LEG')
        asset = key(exchange.upper(), account, base.upper())
        scope = key(asset, quote.upper(), strategy_id)
        pos = key(scope, lifecycle)
        event = key(scope, signal_id)
        with self.store.connect() as c:
            old = c.execute('SELECT position,reason,requested,state FROM managed_spot_events WHERE id=?',(event,)).fetchone()
            if old:
                if old[:3] != (pos,reason,str(q)) and (old[0]!=pos or old[1]!=reason or quantity(old[2])!=q):
                    raise ManagedError('SIGNAL_CONFLICT')
                return event, old[3]
            p = c.execute('SELECT state FROM managed_spot_positions WHERE id=?',(pos,)).fetchone()
            c.execute('INSERT OR IGNORE INTO managed_spot_routes VALUES (?,?,?,?,?,?)',(pos,exchange.upper(),account,base.upper(),quote.upper(),strategy_id))
            if reason in ENTRY:
                if p or c.execute("SELECT 1 FROM managed_spot_positions WHERE scope=? AND state NOT IN ('CLOSED','REJECTED')",(scope,)).fetchone():
                    raise ManagedError('ACTIVE_OR_OLD_LIFECYCLE')
                c.execute('INSERT INTO managed_spot_positions VALUES (?,?,?,?,?,?)',(pos,scope,asset,'PENDING',str(q),'0'))
            elif not p:
                # Tombstone: an exit seen before its entry must never allow a later stale buy.
                c.execute('INSERT INTO managed_spot_positions VALUES (?,?,?,?,?,?)',(pos,scope,asset,'REJECTED','0','0'))
                c.execute('INSERT INTO managed_spot_events VALUES (?,?,?,?,?,?,?,?)',(event,pos,asset,reason,str(q),'REJECTED',None,None))
                return event,'REJECTED'
            elif reason in FINAL and p[0] == 'PENDING' and c.execute("SELECT 1 FROM managed_spot_events WHERE position=? AND reason IN ('HL_ENTRY','LL_ENTRY') AND state='QUEUED'",(pos,)).fetchone():
                # TradingView already exited; do not submit a never-sent stale buy.
                c.execute("UPDATE managed_spot_events SET state='REJECTED' WHERE position=? AND state='QUEUED'",(pos,))
                c.execute("UPDATE managed_spot_positions SET state='REJECTED',tv_remaining='0' WHERE id=?",(pos,))
                c.execute('INSERT INTO managed_spot_events VALUES (?,?,?,?,?,?,?,?)',(event,pos,asset,reason,str(q),'REJECTED',None,None))
                return event,'REJECTED'
            elif p[0] in ('CLOSED','REJECTED'):
                c.execute('INSERT INTO managed_spot_events VALUES (?,?,?,?,?,?,?,?)',(event,pos,asset,reason,str(q),'REJECTED',None,None))
                return event,'REJECTED'
            c.execute('INSERT INTO managed_spot_events VALUES (?,?,?,?,?,?,?,?)',(event,pos,asset,reason,str(q),'QUEUED',None,None))
        return event,'QUEUED'

    def claim(self, asset, precision, available, expected_event=None):
        """Return (event, side, target) once. precision must round down in base units.
        Never call exchange if claim returns None; SUBMITTING survives a crash.
        """
        with self.store.connect() as c:
            if c.execute("SELECT 1 FROM managed_spot_events WHERE asset=? AND state IN ('SUBMITTING','UNKNOWN')",(asset,)).fetchone():
                return None
            while True:
                row = c.execute("SELECT id,position,reason,requested FROM managed_spot_events WHERE asset=? AND state='QUEUED' ORDER BY rowid LIMIT 1",(asset,)).fetchone()
                if not row:
                    return None
                event,pos,reason,requested = row
                if expected_event is not None and event != expected_event:
                    return None
                state,tv,remaining = c.execute('SELECT state,tv_remaining,remaining FROM managed_spot_positions WHERE id=?',(pos,)).fetchone()
                if state in ('CLOSED','REJECTED'):
                    c.execute("UPDATE managed_spot_events SET state='REJECTED' WHERE id=?",(event,))
                    continue
                if state == 'REVIEW':
                    return None
                q,tv,remaining = map(quantity,(requested,tv,remaining))
                if reason in ENTRY:
                    target = q
                else:
                    if state != 'OPEN' or not tv or not remaining:
                        return None
                    if reason in PARTIAL and q >= tv:
                        # Invalid partial quantity must not strand a later protective exit.
                        # Do not subtract an untrusted quantity from the TV ledger.
                        c.execute("UPDATE managed_spot_events SET state='REJECTED' WHERE id=?",(event,))
                        if expected_event is not None:
                            return None
                        continue
                    if q > tv:
                        return None
                    target = remaining * q / tv if reason in PARTIAL else remaining
                    # Do not consume other managed allocations when exchange inventory is short.
                    owned = sum((quantity(r[0]) for r in c.execute("SELECT remaining FROM managed_spot_positions WHERE asset=?",(asset,))),Decimal(0))
                    if quantity(available) < owned:
                        return None
                rounded = quantity(precision(target))
                if rounded > target:
                    return None
                if not rounded:
                    # Known dust/minimum failure: do not strand a later protective exit.
                    self._reject(c,event,pos,reason,q,tv,remaining)
                    if expected_event is not None:
                        return None
                    continue
                c.execute("UPDATE managed_spot_events SET state='SUBMITTING',target=? WHERE id=?",(str(rounded),event))
                return event, 'buy' if reason in ENTRY else 'sell', rounded

    def unknown(self, event):
        with self.store.connect() as c:
            c.execute("UPDATE managed_spot_events SET state='UNKNOWN' WHERE id=? AND state='SUBMITTING'",(event,))

    def settle(self, event, *, order_id, filled, base_fee):
        """Only terminal verified exchange evidence; base_fee is explicit, zero if proven.
        No estimates, no automatic resend, no implicit account-wide liquidation.
        """
        if not isinstance(order_id,str) or not order_id:
            raise ManagedError('MISSING_ORDER_ID')
        f,fee = quantity(filled),quantity(base_fee)
        proof = json.dumps([order_id,str(f.normalize()),str(fee.normalize())])
        with self.store.connect() as c:
            row = c.execute('SELECT position,reason,requested,state,target,evidence,asset FROM managed_spot_events WHERE id=?',(event,)).fetchone()
            if not row:
                raise ManagedError('UNKNOWN_EVENT')
            pos,reason,requested,state,target,prior,asset = row
            if prior:
                if prior != proof:
                    raise ManagedError('EVIDENCE_CONFLICT')
                return state
            if state not in ('SUBMITTING','UNKNOWN') or f > quantity(target) or (f == 0 and fee):
                raise ManagedError('INVALID_SETTLEMENT')
            # Exchange order IDs can be market-local. Preserve account/base isolation
            # but compare the quote market too (including historical rows without a route).
            for other, in c.execute('SELECT e.evidence FROM managed_spot_events e LEFT JOIN managed_spot_routes r ON r.position=e.position WHERE e.asset=? AND e.evidence IS NOT NULL AND (r.quote IS NULL OR r.quote=(SELECT quote FROM managed_spot_routes WHERE position=?))',(asset,pos)):
                if json.loads(other)[0] == order_id:
                    raise ManagedError('ORDER_ALREADY_ALLOCATED')
            pstate,tv,remaining = c.execute('SELECT state,tv_remaining,remaining FROM managed_spot_positions WHERE id=?',(pos,)).fetchone()
            tv,remaining = quantity(tv),quantity(remaining)
            if reason in ENTRY:
                if fee > f or pstate != 'PENDING':
                    raise ManagedError('INVALID_ENTRY_FILL')
                remaining = f-fee
                pstate = 'OPEN' if remaining else 'REJECTED'
            else:
                if pstate != 'OPEN' or f+fee > remaining:
                    raise ManagedError('OVERSELL_EVIDENCE')
                remaining -= f+fee
                tv = tv-quantity(requested) if reason in PARTIAL else Decimal(0)
                # Incomplete terminal sells need explicit reconciliation, never blind retries.
                pstate = 'CLOSED' if not remaining else 'REVIEW' if reason in FINAL or not tv else 'OPEN'
            c.execute('UPDATE managed_spot_positions SET state=?,tv_remaining=?,remaining=? WHERE id=?',(pstate,str(tv),str(remaining),pos))
            state = 'REVIEW' if pstate == 'REVIEW' or (reason in PARTIAL and f < quantity(target)) else 'SETTLED'
            c.execute('UPDATE managed_spot_events SET state=?,evidence=? WHERE id=?',(state,proof,event))
            return state

    def _reject(self,c,event,pos,reason,q,tv,remaining):
        state = 'REJECTED' if reason in ENTRY else 'REVIEW' if reason in FINAL else 'OPEN'
        if reason in PARTIAL:
            tv -= q
        c.execute('UPDATE managed_spot_positions SET state=?,tv_remaining=? WHERE id=?',(state,str(tv),pos))
        c.execute("UPDATE managed_spot_events SET state='REJECTED' WHERE id=?",(event,))

    def reject_terminal(self,event):
        """Caller has durable Safe Retry evidence of definite zero-fill rejection."""
        with self.store.connect() as c:
            row=c.execute('SELECT position,reason,requested,state FROM managed_spot_events WHERE id=?',(event,)).fetchone()
            if not row or row[3] not in ('SUBMITTING','UNKNOWN'):
                raise ManagedError('INVALID_REJECTION')
            pos,reason,q,_=row
            tv,remaining=c.execute('SELECT tv_remaining,remaining FROM managed_spot_positions WHERE id=?',(pos,)).fetchone()
            self._reject(c,event,pos,reason,quantity(q),quantity(tv),quantity(remaining))
