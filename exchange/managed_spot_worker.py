"""Opt-in managed spot execution. Safe Retry owns every submission and reconciliation.
Only one POA process/API key owns an account. Never import live clients in tests.
"""
import asyncio
import hashlib
import json
import logging
import threading
from decimal import Decimal
from .managed_spot import ManagedSpot, ManagedError, quantity

GATE = threading.RLock()
INTAKE_GATE = threading.Lock()
SUPPORTED = {'BINANCE','BYBIT','OKX','UPBIT'}
PREFIX = 'DualLong|AUTO1|'
TERMINAL = {'FILLED','CANCELED','EXPIRED','FAILED'}


def managed(info):
    return bool(getattr(info,'position_lifecycle_id',None)) or (getattr(info,'strategy_id',None) or '').startswith(PREFIX)


def account_id(api_key):
    if not api_key:
        raise ManagedError('ACCOUNT_NOT_CONFIGURED')
    return hashlib.sha256(str(api_key).encode()).hexdigest()[:12]


def fill_evidence(client,row,base):
    """Require terminal order and complete, explicitly fee-bearing matching trades."""
    oid=str(row['order_id']); symbol=row['symbol']; side=row['side']; filled=quantity(row['filled'])
    order=client.fetch_order(oid,symbol,{'acknowledged':True}) if row.get('exchange')=='BYBIT' else client.fetch_order(oid,symbol)
    if (str(order.get('id'))!=oid or order.get('symbol')!=symbol or order.get('side')!=side
        or order.get('status') not in ('closed','canceled','expired') or order.get('filled') is None
        or quantity(order['filled'])!=filled):
        raise ManagedError('ORDER_EVIDENCE_MISMATCH')
    if not filled:
        return oid,filled,Decimal(0)
    if (getattr(client,'has',{}) or {}).get('fetchOrderTrades'):
        trades=client.fetch_order_trades(oid,symbol)
    else:
        trades=client.fetch_my_trades(symbol)
    seen=set(); total=Decimal(0); base_fee=Decimal(0)
    for trade in trades:
        if str(trade.get('order'))!=oid:
            continue
        tid=str(trade.get('id') or '')
        if not tid or tid in seen or trade.get('symbol')!=symbol or trade.get('side')!=side:
            raise ManagedError('TRADE_EVIDENCE_MISMATCH')
        seen.add(tid); total+=quantity(trade['amount'])
        fees=trade.get('fees') or ([trade['fee']] if trade.get('fee') is not None else [])
        if not fees:
            raise ManagedError('FEE_EVIDENCE_MISSING')
        for fee in fees:
            if not fee.get('currency') or fee.get('cost') is None:
                raise ManagedError('FEE_EVIDENCE_MISSING')
            cost=quantity(fee['cost'])
            if fee['currency'].upper()==base.upper():
                base_fee+=cost
    if total!=filled:
        raise ManagedError('FILL_EVIDENCE_INCOMPLETE')
    return oid,filled,base_fee


class Worker:
    def __init__(self,manager,bot_factory,info_factory,adapter_factory,account_lookup,notify=None,upbit=False):
        self.manager=manager; self.core=ManagedSpot(manager.store)
        self.bot_factory=bot_factory; self.info_factory=info_factory; self.adapter_factory=adapter_factory
        self.account_lookup=account_lookup; self.notify=notify; self.upbit=upbit; self.reported=set(); self.stop=threading.Event()

    def report(self,code,event,detail=""):
        marker=(code,event)
        if marker in self.reported:
            return
        self.reported.add(marker)
        logging.getLogger(__name__).warning('MANAGED_SPOT %s %s %s',code,event[:12],detail)
        if self.notify:
            try: self.notify('[MANAGED SPOT] '+code+' | '+event[:12]+(' | '+detail if detail else ''))
            except Exception: pass

    def _supported(self,exchange):
        return exchange in SUPPORTED and (exchange!='UPBIT' or self.upbit)

    def legacy_guard(self,info):
        if not getattr(info,'is_crypto',False): return
        with self.manager.store.connect() as c:
            rows=c.execute("SELECT r.account,r.base FROM managed_spot_routes r JOIN managed_spot_positions p ON p.id=r.position WHERE r.exchange=? AND p.state NOT IN ('CLOSED','REJECTED')",(info.exchange,)).fetchall()
        if not rows:
            return
        account=self.account_lookup(info.exchange)
        if any(a!=account or b in {info.base.upper(),info.quote.upper()} for a,b in rows):
            raise ManagedError('LEGACY_MANAGED_ASSET_CONFLICT')

    def enqueue(self,info):
        if (not self._supported(info.exchange) or not getattr(info,'is_spot',False) or getattr(info,'is_entry',False) or getattr(info,'is_close',False)
            or info.side not in ('buy','sell') or info.type!='market' or not (info.strategy_id or '').startswith(PREFIX)
            or any(getattr(info,k,None) is not None for k in ('percent','cost','amount_by_percent','price','leverage','stop_price','profit_price','margin_mode'))):
            raise ManagedError('UNSUPPORTED_MANAGED_ORDER')
        account=self.account_lookup(info.exchange)
        with self.manager.store.connect() as c:
            # A managed quote must not simultaneously be another managed base.
            conflict=c.execute("SELECT 1 FROM managed_spot_routes r JOIN managed_spot_positions p ON p.id=r.position WHERE r.exchange=? AND p.state NOT IN ('CLOSED','REJECTED') AND (r.account!=? OR r.base=? OR r.quote=?)",(info.exchange,account,info.quote.upper(),info.base.upper())).fetchone()
            if conflict: raise ManagedError('MANAGED_CROSS_ASSET_CONFLICT')
        return self.core.enqueue(exchange=info.exchange,account=account,base=info.base,quote=info.quote,strategy_id=info.strategy_id,lifecycle=info.position_lifecycle_id,signal_id=info.signal_id,order_name=info.order_name,side=info.side,amount=info.amount)

    def _rows(self,states):
        placeholders=','.join('?' for _ in states)
        with self.manager.store.connect() as c:
            return c.execute('SELECT e.id,e.asset,e.reason,e.requested,r.exchange,r.account,r.base,r.quote,r.strategy FROM managed_spot_events e JOIN managed_spot_routes r ON r.position=e.position WHERE e.state IN ('+placeholders+') ORDER BY e.rowid',states).fetchall()

    def _context(self,row):
        event,asset,reason,requested,exchange,account,base,quote,strategy=row
        if not self._supported(exchange) or self.account_lookup(exchange)!=account:
            raise ManagedError('ACCOUNT_OR_VENUE_CHANGED')
        side='buy' if reason.endswith('_ENTRY') else 'sell'
        info=self.info_factory(exchange=exchange,base=base,quote=quote,side=side,type='market',amount=None,strategy_id=strategy,signal_id=event,order_name=reason)
        bot=self.bot_factory(exchange,None); bot.init_info(info); client=bot.client
        if account_id(getattr(client,'apiKey',None))!=account:
            raise ManagedError('ACCOUNT_OR_VENUE_CHANGED')
        symbol=info.unified_symbol; market=client.market(symbol)
        if market.get('spot') is not True or market.get('contract'):
            raise ManagedError('NOT_SPOT_MARKET')
        safe_id=hashlib.sha256(f'{exchange}:{account}:{strategy}:{symbol.upper()}:{event}'.encode()).hexdigest()
        return info,bot,client,market,safe_id

    def _safe_row(self,safe_id):
        with self.manager.store.connect() as c:
            row=c.execute('SELECT data FROM safe_orders WHERE signal=?',(safe_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def _pending(self,row):
        event=row[0]; info,bot,client,market,safe_id=self._context(row)
        proof=self._safe_row(safe_id)
        if not proof:
            self.report('REVIEW_NO_SAFE_ROW',event); return
        if proof['state'] not in TERMINAL: return
        with self.manager.store.connect() as c:
            target=c.execute('SELECT target FROM managed_spot_events WHERE id=?',(event,)).fetchone()[0]
        if (proof.get('symbol')!=info.unified_symbol or proof.get('side')!=info.side or proof.get('futures')
            or proof.get('exchange')!=info.exchange or quantity(proof['target'])!=quantity(target)):
            raise ManagedError('SAFE_ORDER_BINDING')
        if not proof.get('order_id'):
            if proof['state'] in ('FAILED','EXPIRED') and not quantity(proof['filled']):
                self.core.reject_terminal(event); self.report('ORDER_REJECTED',event); return
            raise ManagedError('MISSING_ORDER_ID')
        oid,filled,fee=fill_evidence(client,proof,row[6])
        state=self.core.settle(event,order_id=oid,filled=filled,base_fee=fee)
        self.report('FILL_'+state,event,'filled='+str(filled)+' base_fee='+str(fee))

    def _submit(self,row):
        event,asset,reason,_,exchange,account,base,quote,_=row
        info,bot,client,market,safe_id=self._context(row)
        # Existing unresolved Legacy orders (including a different quote market) must finish first.
        with self.manager.store.connect() as c:
            pending=[json.loads(r[0]) for r in c.execute('SELECT o.data FROM safe_orders o JOIN safe_locks l ON o.signal=l.signal')]
        if any(p['asset'].startswith(exchange+':'+account+':') and {base,quote}&set(p['symbol'].split(':')[0].upper().split('/')) for p in pending):
            self.report('WAIT_SAFE_ORDER',event); return
        last=quantity(client.fetch_ticker(info.unified_symbol)['last'])
        if not last: raise ManagedError('INVALID_PRICE')
        balances=client.fetch_free_balance()
        available=quantity(balances.get(base,0))
        def precision(q):
            limits=market.get('limits') or {}
            for name,value in [('amount',q),('cost',q*last)]:
                lower=(limits.get(name) or {}).get('min')
                if lower is not None and value<quantity(lower): return Decimal(0)
            result=quantity(client.amount_to_precision(info.unified_symbol,str(q)))
            for name,value in [('amount',result),('cost',result*last)]:
                lower=(limits.get(name) or {}).get('min')
                if lower is not None and value<quantity(lower): return Decimal(0)
            return result if quantity(float(result))==result else Decimal(0)
        claimed=self.core.claim(asset,precision,available,expected_event=event)
        if not claimed:
            self.report('WAIT_OR_MINIMUM',event); return
        _,side,target=claimed
        info.amount=float(target)
        # Preserve existing adapter conventions, avoiding OKX's second fee deduction on sells.
        price=float(last) if side=='buy' and exchange in ('BYBIT','UPBIT') else None
        params={'tgtCcy':'base_ccy'} if exchange=='OKX' else {}
        args=(info.unified_symbol,'market',side,float(target),price,params)
        try:
            self.manager.execute(client.create_order,args,info,self.adapter_factory(bot,info))
        except Exception:
            self.core.unknown(event); self.report('SUBMISSION_REVIEW',event)
        self._pending(row)

    def step(self):
        # Same gate as the HTTP legacy route; Safe Retry's own mutex protects reconciliation.
        with GATE,self.manager.mutex:
            for row in self._rows(('SUBMITTING','UNKNOWN')):
                try: self._pending(row)
                except Exception: self.report('RECONCILIATION_REVIEW',row[0])
            seen=set()
            for row in self._rows(('QUEUED',)):
                if row[1] in seen: continue
                seen.add(row[1])
                try: self._submit(row)
                except Exception: self.report('QUEUE_REVIEW',row[0])

    async def run(self):
        while not self.stop.is_set():
            try: await asyncio.to_thread(self.step)
            except Exception: self.report('WORKER_REVIEW','worker')
            await asyncio.sleep(1)


def route_request(info,worker):
    """Authenticated HTTP routing. Managed intake never waits on the exchange execution gate."""
    if managed(info):
        if worker is None:
            return 503,{'result':'error','code':'MANAGED_SPOT_DISABLED'}
        try:
            with INTAKE_GATE:
                event,state=worker.enqueue(info)
        except ManagedError as exc:
            return 409,{'result':'error','code':str(exc)}
        return (202 if state in ('QUEUED','SUBMITTING','UNKNOWN') else 200 if state=='SETTLED' else 409),{'result':'managed','event_id':event,'state':state}
    if worker is not None:
        try: worker.legacy_guard(info)
        except ManagedError as exc: return 409,{'result':'error','code':str(exc)}
    return None
