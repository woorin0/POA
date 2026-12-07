"""Durable managed-spot accounting core. Uses Safe Retry Store.connect().
No exchange I/O: callers must submit once and reconcile terminal execution evidence.
Only a single execution owner may use an account/base across managed and legacy routes.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import re
import time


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


_UTC_ISO_RE = re.compile(
    r'^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})$'
)


def parse_utc_iso8601(value) -> float:
    """Parse strict UTC ISO-8601 timestamp string into epoch seconds."""
    if not isinstance(value, str):
        raise ManagedError('INVALID_SIGNAL_SENT_AT')
    text = value.strip()
    m = _UTC_ISO_RE.match(text)
    if not m:
        raise ManagedError('INVALID_SIGNAL_SENT_AT')
    year, month, day, hour, minute, second, frac, tz_str = m.groups()
    micro = int((frac or '')[:6].ljust(6, '0'))
    if tz_str == 'Z':
        offset = timedelta(0)
    else:
        raw_tz = tz_str.replace(':', '')
        sign = 1 if raw_tz[0] == '+' else -1
        tz_h, tz_m = int(raw_tz[1:3]), int(raw_tz[3:5])
        if tz_h > 23 or tz_m > 59:
            raise ManagedError('INVALID_SIGNAL_SENT_AT')
        offset = timedelta(hours=sign * tz_h, minutes=sign * tz_m)
    if offset != timedelta(0):
        raise ManagedError('INVALID_SIGNAL_SENT_AT')
    try:
        dt = datetime(
            int(year), int(month), int(day),
            int(hour), int(minute), int(second), micro,
            tzinfo=timezone.utc,
        )
    except ValueError as exc:
        raise ManagedError('INVALID_SIGNAL_SENT_AT') from exc
    return dt.timestamp()


def parse_strategy_metadata(strategy_id: str, lifecycle: str | None = None) -> dict:
    parts = [p for p in str(strategy_id or '').split('|') if p != '']
    instance_id = None
    percent_mode = None
    base_parts = []
    for p in parts:
        if p.startswith('instance='):
            val = p[len('instance='):]
            if val:
                instance_id = val
            continue
        if p.startswith('percent_mode='):
            val = p[len('percent_mode='):]
            if val:
                percent_mode = val
        base_parts.append(p)
    leg = None
    if lifecycle and strategy_id and lifecycle.startswith(strategy_id + '|'):
        cand = lifecycle[len(strategy_id) + 1:].split('|')[0]
        if cand in ('HL', 'LL'):
            leg = cand
    return {
        'strategy_id': strategy_id,
        'base_strategy': '|'.join(base_parts),
        'instance_id': instance_id,
        'percent_mode': percent_mode,
        'leg': leg,
    }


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
            c.execute(
                'CREATE TABLE IF NOT EXISTS managed_spot_submission_intents ('
                'event TEXT PRIMARY KEY, safe_id TEXT NOT NULL, stage TEXT NOT NULL, '
                'retry_seq INTEGER NOT NULL DEFAULT 0, reserved_quote TEXT NOT NULL DEFAULT "0", '
                'updated_at REAL NOT NULL)'
            )
            c.execute(
                'CREATE TABLE IF NOT EXISTS managed_spot_event_meta ('
                'event TEXT PRIMARY KEY, signal_sent_at TEXT, signal_sent_ts REAL, '
                'exit_type TEXT, lifecycle TEXT, instance_id TEXT, fill_price TEXT, '
                'quote_cost TEXT, fees_json TEXT, realized_pnl TEXT, pnl_currency TEXT, '
                'cost_basis_complete INTEGER, updated_at REAL)'
            )
            c.execute(
                'CREATE TABLE IF NOT EXISTS managed_spot_dust ('
                'id TEXT PRIMARY KEY, position TEXT NOT NULL, scope TEXT NOT NULL, asset TEXT NOT NULL, '
                'exchange TEXT NOT NULL, account TEXT NOT NULL, base TEXT NOT NULL, quote TEXT NOT NULL, '
                'strategy TEXT NOT NULL, dust_qty TEXT NOT NULL, reason TEXT NOT NULL, '
                'recorded_at REAL NOT NULL, status TEXT NOT NULL DEFAULT "TRACKED")'
            )
            c.execute('CREATE INDEX IF NOT EXISTS managed_spot_dust_asset ON managed_spot_dust(asset,status)')
            c.execute(
                'CREATE TABLE IF NOT EXISTS managed_spot_notifications ('
                'dedup_key TEXT PRIMARY KEY, event TEXT, kind TEXT NOT NULL, state TEXT NOT NULL, '
                'payload_json TEXT NOT NULL, created_at REAL NOT NULL, sent_at REAL)'
            )
            columns = {row[1] for row in c.execute('PRAGMA table_info(managed_spot_notifications)')}
            if 'attempts' not in columns:
                c.execute('ALTER TABLE managed_spot_notifications ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0')
            if 'next_attempt_at' not in columns:
                c.execute('ALTER TABLE managed_spot_notifications ADD COLUMN next_attempt_at REAL NOT NULL DEFAULT 0')
            c.execute(
                'CREATE TABLE IF NOT EXISTS managed_spot_admin_audit ('
                'id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL, position TEXT, '
                'detail_json TEXT NOT NULL, created_at REAL NOT NULL)'
            )

    def enqueue(self, *, exchange, account, base, quote, strategy_id, lifecycle, signal_id, order_name, side, amount,
                signal_sent_at=None, exit_type=None, now=None, signal_ttl=None, future_skew=None,
                allow_missing_signal_sent_at=True):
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
        stage = suffix[len(lifecycle) + 1:]
        valid_ids = {lifecycle + '|' + reason + '|' + stage}
        if reason in {'HL_SL', 'HL_SL_GUARD', 'LL_SL', 'LL_SL_GUARD'}:
            valid_ids.add(lifecycle + '|SL|FULL')
        if signal_id not in valid_ids or not stage:
            raise ManagedError('INVALID_SIGNAL_BINDING')
        if reason not in ENTRY | PARTIAL | FINAL or (reason in ENTRY) != (side == 'buy') or side not in ('buy', 'sell'):
            raise ManagedError('INVALID_REASON')
        if reason != 'TR HL' and not reason.startswith(leg + '_') or reason == 'TR HL' and leg != 'HL':
            raise ManagedError('INVALID_LEG')
        now_ts = time.time() if now is None else float(now)
        sent_ts = None
        if reason in ENTRY:
            if signal_sent_at is None:
                if not allow_missing_signal_sent_at:
                    raise ManagedError('SIGNAL_SENT_AT_REQUIRED')
            else:
                sent_ts = parse_utc_iso8601(signal_sent_at)
                if future_skew is not None and (sent_ts - now_ts) > float(future_skew):
                    raise ManagedError('SIGNAL_FUTURE_DATED')
        elif signal_sent_at is not None:
            try:
                sent_ts = parse_utc_iso8601(signal_sent_at)
            except ManagedError:
                sent_ts = None

        meta = parse_strategy_metadata(strategy_id, lifecycle)
        asset = key(exchange.upper(), account, base.upper())
        scope = key(asset, quote.upper(), strategy_id)
        pos = key(scope, lifecycle)
        event = key(scope, signal_id)
        raw_sent_str = signal_sent_at if isinstance(signal_sent_at, str) else None
        raw_exit_type = exit_type if isinstance(exit_type, str) and exit_type else None

        with self.store.connect() as c:
            old = c.execute('SELECT position,reason,requested,state FROM managed_spot_events WHERE id=?', (event,)).fetchone()
            if old:
                if old[:3] != (pos, reason, str(q)) and (old[0] != pos or old[1] != reason or quantity(old[2]) != q):
                    raise ManagedError('SIGNAL_CONFLICT')
                return event, old[3]
            p = c.execute('SELECT state FROM managed_spot_positions WHERE id=?', (pos,)).fetchone()
            c.execute('INSERT OR IGNORE INTO managed_spot_routes VALUES (?,?,?,?,?,?)',
                      (pos, exchange.upper(), account, base.upper(), quote.upper(), strategy_id))
            if reason in ENTRY:
                if p or c.execute("SELECT 1 FROM managed_spot_positions WHERE scope=? AND state NOT IN ('CLOSED','REJECTED','DUST')", (scope,)).fetchone():
                    raise ManagedError('ACTIVE_OR_OLD_LIFECYCLE')
                if signal_ttl is not None and sent_ts is not None and (now_ts - sent_ts) > float(signal_ttl):
                    c.execute('INSERT INTO managed_spot_positions VALUES (?,?,?,?,?,?)', (pos, scope, asset, 'REJECTED', '0', '0'))
                    c.execute('INSERT INTO managed_spot_events VALUES (?,?,?,?,?,?,?,?)', (event, pos, asset, reason, str(q), 'EXPIRED', None, None))
                    self._upsert_meta(c, event, raw_sent_str, sent_ts, raw_exit_type, lifecycle, meta['instance_id'], now_ts)
                    return event, 'EXPIRED'
                c.execute('INSERT INTO managed_spot_positions VALUES (?,?,?,?,?,?)', (pos, scope, asset, 'PENDING', str(q), '0'))
            elif not p:
                # Tombstone: an exit seen before its entry must never allow a later stale buy.
                c.execute('INSERT INTO managed_spot_positions VALUES (?,?,?,?,?,?)', (pos, scope, asset, 'REJECTED', '0', '0'))
                c.execute('INSERT INTO managed_spot_events VALUES (?,?,?,?,?,?,?,?)', (event, pos, asset, reason, str(q), 'REJECTED', None, None))
                self._upsert_meta(c, event, raw_sent_str, sent_ts, raw_exit_type, lifecycle, meta['instance_id'], now_ts)
                return event, 'REJECTED'
            elif reason in FINAL and p[0] == 'PENDING' and c.execute("SELECT 1 FROM managed_spot_events WHERE position=? AND reason IN ('HL_ENTRY','LL_ENTRY') AND state='QUEUED'", (pos,)).fetchone():
                # TradingView already exited; do not submit a never-sent stale buy.
                c.execute("UPDATE managed_spot_events SET state='REJECTED' WHERE position=? AND state='QUEUED'", (pos,))
                c.execute("UPDATE managed_spot_positions SET state='REJECTED',tv_remaining='0' WHERE id=?", (pos,))
                c.execute('INSERT INTO managed_spot_events VALUES (?,?,?,?,?,?,?,?)', (event, pos, asset, reason, str(q), 'REJECTED', None, None))
                self._upsert_meta(c, event, raw_sent_str, sent_ts, raw_exit_type, lifecycle, meta['instance_id'], now_ts)
                return event, 'REJECTED'
            elif p[0] in ('CLOSED', 'REJECTED', 'DUST'):
                c.execute('INSERT INTO managed_spot_events VALUES (?,?,?,?,?,?,?,?)', (event, pos, asset, reason, str(q), 'REJECTED', None, None))
                self._upsert_meta(c, event, raw_sent_str, sent_ts, raw_exit_type, lifecycle, meta['instance_id'], now_ts)
                return event, 'REJECTED'
            c.execute('INSERT INTO managed_spot_events VALUES (?,?,?,?,?,?,?,?)', (event, pos, asset, reason, str(q), 'QUEUED', None, None))
            self._upsert_meta(c, event, raw_sent_str, sent_ts, raw_exit_type, lifecycle, meta['instance_id'], now_ts)
        return event, 'QUEUED'

    def _upsert_meta(self, c, event, signal_sent_at, signal_sent_ts, exit_type, lifecycle, instance_id, updated_at):
        c.execute(
            'INSERT OR IGNORE INTO managed_spot_event_meta '
            '(event, signal_sent_at, signal_sent_ts, exit_type, lifecycle, instance_id, updated_at) '
            'VALUES (?,?,?,?,?,?,?)',
            (event, signal_sent_at, signal_sent_ts, exit_type, lifecycle, instance_id, updated_at),
        )

    def _other_reserved_quote(self, c, event, exchange, account, quote):
        rows = c.execute(
            "SELECT i.reserved_quote FROM managed_spot_submission_intents i "
            "JOIN managed_spot_events e ON e.id=i.event "
            "JOIN managed_spot_routes r ON r.position=e.position "
            "WHERE i.event!=? AND e.state IN ('SUBMITTING','UNKNOWN') AND i.stage IN ('CLAIMED_PRE_SAFE','DISPATCHING') "
            "AND r.exchange=? AND r.account=? AND r.quote=?",
            (event, exchange, account, quote),
        ).fetchall()
        return sum((quantity(r[0]) for r in rows), Decimal(0))

    def claim(self, asset, precision, available, expected_event=None, *,
              safe_id_fn=None, now=None, signal_ttl=None, quote_available=None,
              quote_required_fn=None, reserve_quote_fn=None):
        """Return (event, side, target) once. precision must round down in base units.
        Never call exchange if claim returns None; SUBMITTING survives a crash.
        """
        now_ts = time.time() if now is None else float(now)
        with self.store.connect() as c:
            if c.execute("SELECT 1 FROM managed_spot_events WHERE asset=? AND state IN ('SUBMITTING','UNKNOWN')", (asset,)).fetchone():
                return None
            while True:
                row = c.execute("SELECT id,position,reason,requested FROM managed_spot_events WHERE asset=? AND state='QUEUED' ORDER BY rowid LIMIT 1", (asset,)).fetchone()
                if not row:
                    return None
                event, pos, reason, requested = row
                if expected_event is not None and event != expected_event:
                    return None
                state, tv, remaining = c.execute('SELECT state,tv_remaining,remaining FROM managed_spot_positions WHERE id=?', (pos,)).fetchone()
                if state in ('CLOSED', 'REJECTED', 'DUST'):
                    c.execute("UPDATE managed_spot_events SET state='REJECTED' WHERE id=?", (event,))
                    continue
                if state == 'REVIEW':
                    return None
                q, tv, remaining = map(quantity, (requested, tv, remaining))
                if reason in ENTRY:
                    if signal_ttl is not None:
                        meta_row = c.execute('SELECT signal_sent_ts FROM managed_spot_event_meta WHERE event=?', (event,)).fetchone()
                        if meta_row and meta_row[0] is not None and (now_ts - float(meta_row[0])) > float(signal_ttl):
                            c.execute("UPDATE managed_spot_positions SET state='REJECTED',tv_remaining='0' WHERE id=?", (pos,))
                            c.execute("UPDATE managed_spot_events SET state='EXPIRED' WHERE id=?", (event,))
                            if expected_event is not None:
                                return None
                            continue
                    target = q
                else:
                    if state != 'OPEN' or not remaining or (reason in PARTIAL and not tv):
                        return None
                    if reason in PARTIAL and q >= tv:
                        # Invalid partial quantity must not strand a later protective exit.
                        # Do not subtract an untrusted quantity from the TV ledger.
                        c.execute("UPDATE managed_spot_events SET state='REJECTED' WHERE id=?", (event,))
                        if expected_event is not None:
                            return None
                        continue
                    target = remaining * q / tv if reason in PARTIAL else remaining
                    # Do not consume other managed allocations when exchange inventory is short.
                    owned = sum((quantity(r[0]) for r in c.execute("SELECT remaining FROM managed_spot_positions WHERE asset=? AND state NOT IN ('CLOSED','REJECTED','DUST')", (asset,))), Decimal(0))
                    if quantity(available) < owned:
                        return None
                rounded = quantity(precision(target))
                if rounded > target:
                    return None
                if not rounded:
                    # Known dust/minimum failure: do not strand a later protective exit.
                    self._reject(c, event, pos, reason, q, tv, remaining)
                    if expected_event is not None:
                        return None
                    continue
                reserved_quote = Decimal(0)
                if reason in ENTRY and quote_available is not None and quote_required_fn is not None:
                    req_quote = quantity(quote_required_fn(rounded))
                    route = c.execute('SELECT exchange,account,quote FROM managed_spot_routes WHERE position=?', (pos,)).fetchone()
                    prior_reserved = self._other_reserved_quote(c, event, *route) if route else Decimal(0)
                    effective_quote = quantity(quote_available) - prior_reserved
                    if effective_quote < req_quote:
                        # Insufficient balance on entry: reject cleanly, never shrink quantity.
                        self._reject(c, event, pos, reason, q, tv, remaining)
                        if expected_event is not None:
                            return None
                        continue
                    reserved_quote = req_quote
                elif reason in ENTRY and reserve_quote_fn is not None:
                    reserved_quote = quantity(reserve_quote_fn(rounded))
                intent_row = c.execute('SELECT retry_seq FROM managed_spot_submission_intents WHERE event=?', (event,)).fetchone()
                retry_seq = int(intent_row[0]) if intent_row else 0
                safe_id = safe_id_fn(retry_seq) if safe_id_fn is not None else event
                c.execute(
                    'INSERT OR REPLACE INTO managed_spot_submission_intents (event, safe_id, stage, retry_seq, reserved_quote, updated_at) '
                    'VALUES (?,?,?,?,?,?)',
                    (event, safe_id, 'CLAIMED_PRE_SAFE', retry_seq, str(reserved_quote), now_ts),
                )
                c.execute("UPDATE managed_spot_events SET state='SUBMITTING',target=? WHERE id=?", (str(rounded), event))
                return event, 'buy' if reason in ENTRY else 'sell', rounded

    def mark_intent_stage(self, event, stage, *, updated_at=None):
        now_ts = time.time() if updated_at is None else float(updated_at)
        with self.store.connect() as c:
            c.execute(
                'UPDATE managed_spot_submission_intents SET stage=?, updated_at=? WHERE event=?',
                (stage, now_ts, event),
            )

    def get_intent(self, event):
        with self.store.connect() as c:
            row = c.execute(
                'SELECT safe_id, stage, retry_seq, reserved_quote FROM managed_spot_submission_intents WHERE event=?',
                (event,),
            ).fetchone()
        if not row:
            return None
        return {
            'safe_id': row[0],
            'stage': row[1],
            'retry_seq': int(row[2]),
            'reserved_quote': row[3],
        }

    def discard_queued(self, c, position):
        """Reject waiting events only when no exchange submission is possible."""
        c.execute(
            """UPDATE managed_spot_events SET state='REJECTED', target=NULL
               WHERE position=? AND state='QUEUED' AND evidence IS NULL
               AND NOT EXISTS (
                   SELECT 1 FROM managed_spot_submission_intents i
                   WHERE i.event=managed_spot_events.id AND i.stage!='REQUEUED_UNSENT'
               )""", (position,),
        )

    def requeue_proven_unsent(self, event, *, increment_retry_seq=False, updated_at=None):
        """Safely return an event to QUEUED only when proven not submitted to exchange."""
        now_ts = time.time() if updated_at is None else float(updated_at)
        with self.store.connect() as c:
            ev = c.execute('SELECT state, evidence, position, reason FROM managed_spot_events WHERE id=?', (event,)).fetchone()
            intent = c.execute('SELECT stage, retry_seq FROM managed_spot_submission_intents WHERE event=?', (event,)).fetchone()
            if not ev or ev[0] != 'SUBMITTING' or ev[1] is not None:
                raise ManagedError('UNPROVEN_REQUEUE_BLOCKED')
            if not intent or intent[0] != 'CLAIMED_PRE_SAFE':
                raise ManagedError('UNPROVEN_REQUEUE_BLOCKED')
            position, reason = ev[2:]
            pstate, remaining = c.execute(
                'SELECT state,remaining FROM managed_spot_positions WHERE id=?', (position,),
            ).fetchone()
            final_received = any(
                row[0] in FINAL for row in c.execute(
                    'SELECT reason FROM managed_spot_events WHERE position=?', (position,),
                )
            )
            if reason in ENTRY and (pstate != 'PENDING' or final_received):
                c.execute("UPDATE managed_spot_events SET state='REJECTED',target=NULL WHERE id=?", (event,))
                c.execute(
                    "UPDATE managed_spot_submission_intents SET stage='CANCELLED_UNSENT',reserved_quote='0',updated_at=? WHERE event=?",
                    (now_ts, event),
                )
                if pstate == 'PENDING' and not quantity(remaining):
                    c.execute("UPDATE managed_spot_positions SET state='REJECTED',tv_remaining='0' WHERE id=?", (position,))
                if pstate in ('PENDING', 'CLOSED', 'REJECTED', 'DUST'):
                    self.discard_queued(c, position)
                return None
            new_seq = int(intent[1]) + (1 if increment_retry_seq else 0)
            c.execute("UPDATE managed_spot_events SET state='QUEUED', target=NULL WHERE id=?", (event,))
            c.execute(
                "UPDATE managed_spot_submission_intents SET stage='REQUEUED_UNSENT', retry_seq=?, reserved_quote='0', updated_at=? WHERE event=?",
                (new_seq, now_ts, event),
            )
            return new_seq

    def expire_queued_entry(self, event, *, updated_at=None):
        now_ts = time.time() if updated_at is None else float(updated_at)
        with self.store.connect() as c:
            row = c.execute('SELECT position, reason, state FROM managed_spot_events WHERE id=?', (event,)).fetchone()
            if not row or row[1] not in ENTRY or row[2] != 'QUEUED':
                return False
            c.execute("UPDATE managed_spot_positions SET state='REJECTED', tv_remaining='0' WHERE id=? AND state='PENDING'", (row[0],))
            c.execute("UPDATE managed_spot_events SET state='EXPIRED' WHERE id=?", (event,))
            c.execute('UPDATE managed_spot_event_meta SET updated_at=? WHERE event=?', (now_ts, event))
            return True

    def unknown(self, event):
        with self.store.connect() as c:
            c.execute("UPDATE managed_spot_events SET state='UNKNOWN' WHERE id=? AND state='SUBMITTING'", (event,))

    def settle(self, event, *, order_id, filled, base_fee,
               avg_price=None, quote_cost=None, fees=None,
               cost_basis_complete=None, realized_pnl=None, pnl_currency=None, updated_at=None, notification=None):
        """Only terminal verified exchange evidence; base_fee is explicit, zero if proven.
        No estimates, no automatic resend, no implicit account-wide liquidation.
        """
        if not isinstance(order_id, str) or not order_id:
            raise ManagedError('MISSING_ORDER_ID')
        f, fee = quantity(filled), quantity(base_fee)
        proof = json.dumps([order_id, str(f.normalize()), str(fee.normalize())])
        now_ts = time.time() if updated_at is None else float(updated_at)
        with self.store.connect() as c:
            row = c.execute('SELECT position,reason,requested,state,target,evidence,asset FROM managed_spot_events WHERE id=?', (event,)).fetchone()
            if not row:
                raise ManagedError('UNKNOWN_EVENT')
            pos, reason, requested, state, target, prior, asset = row
            if prior:
                if prior != proof:
                    raise ManagedError('EVIDENCE_CONFLICT')
                return state
            if state not in ('SUBMITTING', 'UNKNOWN') or f > quantity(target) or (f == 0 and fee):
                raise ManagedError('INVALID_SETTLEMENT')
            # Exchange order IDs can be market-local. Preserve account/base isolation
            # but compare the quote market too (including historical rows without a route).
            for other, in c.execute('SELECT e.evidence FROM managed_spot_events e LEFT JOIN managed_spot_routes r ON r.position=e.position WHERE e.asset=? AND e.evidence IS NOT NULL AND (r.quote IS NULL OR r.quote=(SELECT quote FROM managed_spot_routes WHERE position=?))', (asset, pos)):
                if json.loads(other)[0] == order_id:
                    raise ManagedError('ORDER_ALREADY_ALLOCATED')
            pstate, tv, remaining = c.execute('SELECT state,tv_remaining,remaining FROM managed_spot_positions WHERE id=?', (pos,)).fetchone()
            tv, remaining = quantity(tv), quantity(remaining)
            if reason in ENTRY:
                if fee > f or pstate != 'PENDING':
                    raise ManagedError('INVALID_ENTRY_FILL')
                remaining = f - fee
                pstate = 'OPEN' if remaining else 'REJECTED'
            else:
                if pstate not in ('OPEN', 'REVIEW') or f + fee > remaining:
                    raise ManagedError('OVERSELL_EVIDENCE')
                remaining -= f + fee
                tv = max(Decimal(0), tv - quantity(requested)) if reason in PARTIAL else Decimal(0)
                # Incomplete terminal sells need explicit reconciliation, never blind retries.
                pstate = 'CLOSED' if not remaining else 'REVIEW' if reason in FINAL or not tv else 'OPEN'
            c.execute('UPDATE managed_spot_positions SET state=?,tv_remaining=?,remaining=? WHERE id=?', (pstate, str(tv), str(remaining), pos))
            state = 'REVIEW' if pstate == 'REVIEW' or (reason in PARTIAL and f < quantity(target)) else 'SETTLED'
            c.execute('UPDATE managed_spot_events SET state=?,evidence=? WHERE id=?', (state, proof, event))
            c.execute(
                'UPDATE managed_spot_submission_intents SET stage=?, reserved_quote="0", updated_at=? WHERE event=?',
                ('SETTLED' if state == 'SETTLED' else 'REVIEW', now_ts, event),
            )
            c.execute(
                'INSERT OR IGNORE INTO managed_spot_event_meta (event, updated_at) VALUES (?,?)',
                (event, now_ts),
            )
            c.execute(
                'UPDATE managed_spot_event_meta SET '
                'fill_price=COALESCE(?, fill_price), '
                'quote_cost=COALESCE(?, quote_cost), '
                'fees_json=COALESCE(?, fees_json), '
                'realized_pnl=COALESCE(?, realized_pnl), '
                'pnl_currency=COALESCE(?, pnl_currency), '
                'cost_basis_complete=COALESCE(?, cost_basis_complete), '
                'updated_at=? WHERE event=?',
                (
                    str(avg_price) if avg_price is not None else None,
                    str(quote_cost) if quote_cost is not None else None,
                    json.dumps(fees, ensure_ascii=True, sort_keys=True) if fees is not None else None,
                    str(realized_pnl) if realized_pnl is not None else None,
                    str(pnl_currency) if pnl_currency is not None else None,
                    (1 if cost_basis_complete else 0) if cost_basis_complete is not None else None,
                    now_ts,
                    event,
                ),
            )
            if notification is not None:
                notification(c, state, pstate, remaining)
            return state

    def _reject(self, c, event, pos, reason, q, tv, remaining, *, reject_state='REJECTED'):
        state = 'REJECTED' if reason in ENTRY else 'REVIEW' if reason in FINAL else 'OPEN'
        if reason in PARTIAL:
            tv = max(Decimal(0), tv - q)
        c.execute('UPDATE managed_spot_positions SET state=?,tv_remaining=? WHERE id=?', (state, str(tv), pos))
        c.execute('UPDATE managed_spot_events SET state=? WHERE id=?', (reject_state, event))
        c.execute(
            'UPDATE managed_spot_submission_intents SET stage=?, reserved_quote="0", updated_at=? WHERE event=?',
            ('REJECTED', time.time(), event),
        )

    def reject_terminal(self, event, *, state='REJECTED'):
        """Caller has durable Safe Retry evidence of definite zero-fill rejection."""
        if state not in ('REJECTED', 'EXPIRED'):
            raise ManagedError('INVALID_REJECTION')
        with self.store.connect() as c:
            row = c.execute('SELECT position,reason,requested,state FROM managed_spot_events WHERE id=?', (event,)).fetchone()
            if not row or row[3] not in ('SUBMITTING', 'UNKNOWN'):
                raise ManagedError('INVALID_REJECTION')
            pos, reason, q, _ = row
            tv, remaining = c.execute('SELECT tv_remaining,remaining FROM managed_spot_positions WHERE id=?', (pos,)).fetchone()
            self._reject(c, event, pos, reason, quantity(q), quantity(tv), quantity(remaining), reject_state=state)

    def track_dust(self, position, *, reason, recorded_at=None):
        """Isolate verified below-minimum REVIEW remainder as DUST without closing silently or mixing strategies."""
        now_ts = time.time() if recorded_at is None else float(recorded_at)
        with self.store.connect() as c:
            p = c.execute('SELECT scope, asset, state, remaining FROM managed_spot_positions WHERE id=?', (position,)).fetchone()
            if not p:
                raise ManagedError('UNKNOWN_POSITION')
            scope, asset, state, remaining_raw = p
            rem = quantity(remaining_raw)
            if state != 'REVIEW' or rem <= 0:
                raise ManagedError('INVALID_DUST_STATE')
            self.discard_queued(c, position)
            if c.execute("SELECT 1 FROM managed_spot_events WHERE position=? AND state IN ('QUEUED','SUBMITTING','UNKNOWN')", (position,)).fetchone():
                raise ManagedError('IN_FLIGHT_EVENTS_PRESENT')
            r = c.execute('SELECT exchange, account, base, quote, strategy FROM managed_spot_routes WHERE position=?', (position,)).fetchone()
            if not r:
                raise ManagedError('MISSING_POSITION_ROUTE')
            exch, acct, base, quote, strat = r
            dust_id = key('DUST', position, str(rem))
            c.execute(
                'INSERT OR REPLACE INTO managed_spot_dust '
                '(id, position, scope, asset, exchange, account, base, quote, strategy, dust_qty, reason, recorded_at, status) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,"TRACKED")',
                (dust_id, position, scope, asset, exch, acct, base, quote, strat, str(rem), str(reason), now_ts),
            )
            c.execute("UPDATE managed_spot_positions SET state='DUST', tv_remaining='0', remaining='0' WHERE id=?", (position,))
            c.execute(
                'INSERT INTO managed_spot_admin_audit (action, position, detail_json, created_at) VALUES (?,?,?,?)',
                ('TRACK_DUST', position, json.dumps({'dust_id': dust_id, 'dust_qty': str(rem), 'reason': str(reason)}), now_ts),
            )
            return dust_id, rem

    def handover_position(self, position, new_strategy_id: str, *, recorded_at=None):
        """Dual Long resets its simulated position when an alert is recreated."""
        raise ManagedError('HANDOVER_REQUIRES_VERIFIED_CLOSE')

    def record_audit(self, action: str, position: str | None, detail: dict, *, created_at=None):
        now_ts = time.time() if created_at is None else float(created_at)
        with self.store.connect() as c:
            c.execute(
                'INSERT INTO managed_spot_admin_audit (action, position, detail_json, created_at) VALUES (?,?,?,?)',
                (action, position, json.dumps(detail, ensure_ascii=True, sort_keys=True), now_ts),
            )
