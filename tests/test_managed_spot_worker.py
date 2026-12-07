"""No real exchange, API credentials, or operating DB used."""
from decimal import Decimal, ROUND_DOWN
from types import SimpleNamespace as NS
import hashlib, json, threading
import pytest
from harness import setup
setup()
from test_managed_spot import TestStore
from exchange.managed_spot import ManagedError
from exchange.managed_spot_worker import Worker, account_id, managed, fill_evidence


class Client:
    apiKey='mock-key'; has={'fetchOrderTrades': True}
    def __init__(self):
        self.orders={}; self.trades={}; self.calls=[]; self.defer=False; self.no_fee=False; self.min_cost=0
    def market(self,s): return {'spot':True,'limits':{'cost':{'min':self.min_cost}}}
    def amount_to_precision(self,s,q): return str(Decimal(str(q)).quantize(Decimal('.000001'),rounding=ROUND_DOWN))
    def fetch_ticker(self,s): return {'last':10000}
    def fetch_free_balance(self): return {'BTC':1,'USDT':100000,'KRW':100000000}
    def create_order(self,s,t,side,q,price,params):
        oid=str(len(self.calls)+1); self.calls.append((side,Decimal(str(q)),price,params))
        filled=Decimal(str(q)) if side=='sell' else Decimal('.0118')
        self.orders[oid]={'id':oid,'symbol':s,'side':side,'status':'open' if self.defer else 'closed','filled':str(filled)}
        self.trades[oid]=[{'id':oid+'trade','order':oid,'symbol':s,'side':side,'amount':str(filled),'fee':None if self.no_fee else {'currency':'BTC' if side=='buy' else 'USDT','cost':'.00001'}}]
        return self.orders[oid]
    def fetch_order(self,oid,s,*args): return self.orders[oid]
    def fetch_order_trades(self,oid,s): return self.trades[oid]


class Manager:
    """Mock Safe Retry submission and durable row contract (not the actual Manager)."""
    def __init__(self,store):
        self.store=store; self.mutex=threading.RLock()
        with store.connect() as c:
            c.execute('CREATE TABLE IF NOT EXISTS safe_orders (signal TEXT PRIMARY KEY,asset TEXT,state TEXT,data TEXT)')
            c.execute('CREATE TABLE IF NOT EXISTS safe_locks (asset TEXT PRIMARY KEY,signal TEXT UNIQUE)')
    def execute(self,func,args,info,adapter):
        account=account_id(adapter.client.apiKey); symbol=args[0]
        signal=hashlib.sha256(f'{info.exchange}:{account}:{info.strategy_id}:{symbol.upper()}:{info.signal_id}'.encode()).hexdigest()
        asset=f'{info.exchange}:{account}:{symbol}'
        row=dict(signal=signal,asset=asset,state='SUBMITTING',exchange=info.exchange,symbol=symbol,side=info.side,futures=False,target=str(args[3]),filled='0',order_id=None)
        with self.store.connect() as c:
            c.execute('INSERT INTO safe_orders VALUES (?,?,?,?)',(signal,asset,'SUBMITTING',json.dumps(row)))
            c.execute('INSERT INTO safe_locks VALUES (?,?)',(asset,signal))
        order=func(*args)
        row.update(state='PARTIALLY_FILLED' if order['status']=='open' else 'FILLED',filled=order['filled'],order_id=order['id'])
        self.save(row)
    def save(self,row):
        with self.store.connect() as c:
            c.execute('UPDATE safe_orders SET state=?,data=? WHERE signal=?',(row['state'],json.dumps(row),row['signal']))
            if row['state']=='FILLED': c.execute('DELETE FROM safe_locks WHERE signal=?',(row['signal'],))
    def finish(self,client):
        with self.store.connect() as c: rows=[json.loads(x[0]) for x in c.execute('SELECT data FROM safe_orders WHERE state=?',('PARTIALLY_FILLED',))]
        for row in rows:
            client.orders[row['order_id']]['status']='closed'; row['state']='FILLED'; self.save(row)


from datetime import datetime, timezone


def info(**kwargs): return NS(**dict({'is_spot':True,'is_crypto':True,'is_futures':False,'is_entry':False,'is_close':False,'unified_symbol':kwargs['base']+'/'+kwargs['quote']},**kwargs))


def request(reason='HL_ENTRY',qty='.012',cycle='1',strategy='DualLong|AUTO1|A',exchange='BINANCE',stage='ENTRY',signal_sent_at=None):
    life=strategy+'|HL|123|'+cycle
    sent_at = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ') if signal_sent_at is None else signal_sent_at
    return info(exchange=exchange,base='BTC',quote='KRW' if exchange=='UPBIT' else 'USDT',side='buy' if reason=='HL_ENTRY' else 'sell',type='market',amount=qty,strategy_id=strategy,position_lifecycle_id=life,signal_id=life+'|'+('SL|FULL' if reason=='HL_SL' else reason+'|'+stage),order_name=reason+'|'+life+'|'+stage,signal_sent_at=sent_at)


@pytest.fixture
def setup(tmp_path):
    client=Client(); manager=Manager(TestStore(tmp_path/'worker.sqlite3')); reports=[]
    bot=NS(client=client,init_info=lambda _:None)
    factory=lambda:Worker(manager,lambda *_:bot,info,lambda b,i:b,lambda _:account_id(client.apiKey),reports.append,upbit=True)
    return factory,client,manager,reports


@pytest.mark.parametrize('venue',['BINANCE','BYBIT','OKX','UPBIT'])
def test_buy_partial_stop(setup,venue):
    factory,c,m,reports=setup; w=factory(); r=request(exchange=venue)
    event,state=w.enqueue(r); assert state=='QUEUED'; assert managed(r)
    w.step(); assert w.enqueue(r)==(event,'SETTLED')
    w.enqueue(request('HL_TP_PARTIAL','.006',exchange=venue,stage='INITIAL'))
    w.enqueue(request('HL_SL','.006',exchange=venue,stage='STEP1'))
    w.step(); w.step()
    assert [(x[0],x[1]) for x in c.calls]==[('buy',Decimal('.012')),('sell',Decimal('.005895')),('sell',Decimal('.005895'))]
    assert c.calls[0][2]==(10000 if venue in ('BYBIT','UPBIT') else None)
    assert c.calls[2][3]==({'tgtCcy':'base_ccy'} if venue=='OKX' else {})
    with m.store.connect() as db: assert db.execute('SELECT state,remaining FROM managed_spot_positions').fetchone()==('CLOSED','0.000000')


def test_deferred_and_restart(setup):
    factory,c,m,_=setup; w=factory(); c.defer=True; w.enqueue(request()); w.step()
    w.enqueue(request('HL_SL')); w=factory(); w.step(); assert len(c.calls)==1
    m.finish(c); c.defer=False; w.step(); assert len(c.calls)==2
    w.step(); assert len(c.calls)==2


def test_missing_fee_blocks_sell(setup):
    factory,c,m,reports=setup; w=factory(); c.no_fee=True; w.enqueue(request()); w.step()
    w.enqueue(request('HL_SL')); w.step(); assert len(c.calls)==1
    assert any('RECONCILIATION_REVIEW' in x or 'QUEUE_REVIEW' in x for x in reports)
    c.trades['1'][0]['fee']={'currency':'BTC','cost':'.00001'}; w.step(); assert len(c.calls)==2


def test_legacy_guard(setup):
    factory,c,_,_=setup; w=factory(); w.enqueue(request()); w.step()
    legacy=info(exchange='BINANCE',base='BTC',quote='USDT',side='sell'); assert not managed(legacy)
    with pytest.raises(ManagedError,match='LEGACY_MANAGED_ASSET_CONFLICT'):w.legacy_guard(legacy)
    w.legacy_guard(info(exchange='BINANCE',base='ETH',quote='USDT',side='sell'))
    w.legacy_guard(info(exchange='BYBIT',base='BTC',quote='USDT',side='sell'))
    with pytest.raises(ManagedError):w.legacy_guard(info(exchange='BINANCE',base='ETH',quote='BTC',side='buy'))


def test_bitget_does_not_fall_back(setup):
    factory,c,_,_=setup; w=factory()
    with pytest.raises(ManagedError,match='UNSUPPORTED_MANAGED_ORDER'):w.enqueue(request(exchange='BITGET'))
    w.step(); assert not c.calls


def test_partial_dust_does_not_strand_stop(setup):
    factory,c,m,_=setup; w=factory();w.enqueue(request());w.step();c.min_cost=80
    w.enqueue(request('HL_TP_PARTIAL','.006',stage='INITIAL'));w.enqueue(request('HL_SL','.006',stage='STEP1'))
    w.step();w.step();assert c.calls[-1][:2]==('sell',Decimal('.011790'));assert len(c.calls)==2


def test_stale_lifecycle(setup):
    factory,c,_,_=setup;w=factory();w.enqueue(request());w.step();w.enqueue(request('HL_SL'));w.step()
    w.enqueue(request(cycle='2'));w.step(); assert len(c.calls)==3
    assert w.enqueue(request('HL_SL'))[1]=='SETTLED';w.step();assert len(c.calls)==3


def test_unproven_trade_total(setup):
    factory,c,m,_=setup;w=factory();w.enqueue(request());w.step()
    with m.store.connect() as db: row=json.loads(db.execute('SELECT data FROM safe_orders').fetchone()[0])
    c.trades['1'][0]['amount']='.001'
    with pytest.raises(ManagedError,match='FILL_EVIDENCE_INCOMPLETE'):fill_evidence(c,row,'BTC')


def test_http_dispatch_contract(setup):
    from exchange.managed_spot_worker import route_request
    factory,c,_,_=setup; w=factory(); r=request()
    assert route_request(r,None)[0]==503
    assert route_request(info(exchange='BINANCE',base='BTC',quote='USDT',side='sell'),None) is None
    status,body=route_request(r,w); assert status==202 and body['state']=='QUEUED'
    assert route_request(r,w)==(status,body)
    assert not c.calls
    w.step();assert route_request(r,w)[0]==200
    assert route_request(info(exchange='BINANCE',base='BTC',quote='USDT',side='sell'),w)[0]==409
    assert route_request(info(exchange='BINANCE',base='ETH',quote='USDT',side='sell'),w) is None


def test_final_before_unsent_entry(setup):
    factory,c,_,_=setup;w=factory();r=request();w.enqueue(r)
    assert w.enqueue(request('HL_SL'))[1]=='REJECTED'
    w.step();assert not c.calls and w.enqueue(r)[1]=='REJECTED'


def test_protective_intake_during_submission(setup):
    from exchange.managed_spot_worker import route_request
    factory,c,_,_=setup;w=factory();w.enqueue(request());entered=threading.Event();release=threading.Event()
    original=c.create_order
    def slow(*a):
        entered.set(); assert release.wait(5);return original(*a)
    c.create_order=slow
    t=threading.Thread(target=w.step);t.start()
    try:
        assert entered.wait(2)
        assert route_request(request('HL_SL'),w)[0]==202
    finally:
        release.set();t.join(5)
    assert not t.is_alive()
    c.create_order=original;w.step();assert len(c.calls)==2


def test_invalid_partial_cannot_block_protective_exit(setup):
    factory,c,_,_=setup; w=factory(); w.enqueue(request()); w.step()
    partial,_=w.enqueue(request('HL_TP_PARTIAL','.012',stage='INITIAL'))
    w.enqueue(request('HL_SL','.012',stage='STEP1'))
    w.step(); w.step()
    assert len(c.calls)==2 and c.calls[-1][:2]==('sell',Decimal('.011790'))
    with w.manager.store.connect() as db:
        assert db.execute('SELECT state FROM managed_spot_events WHERE id=?',(partial,)).fetchone()==('REJECTED',)


def test_cross_market_order_id_is_scoped_to_symbol(setup):
    factory,c,_,_=setup; w=factory(); w.enqueue(request()); w.step()
    second=request(strategy='DualLong|AUTO1|B'); second.quote='USD'; second.unified_symbol='BTC/USD'
    # Venue order IDs may be unique only within each market.
    c.calls.clear()
    event,_=w.enqueue(second); w.step()
    assert w.enqueue(second)==(event,'SETTLED')


def test_legacy_without_managed_asset_does_not_require_new_account_lookup(setup):
    factory,_,_,_=setup;w=factory()
    def missing(_): raise ManagedError('ACCOUNT_NOT_CONFIGURED')
    w.account_lookup=missing
    w.legacy_guard(info(exchange='BYBIT',base='BTC',quote='USDT',side='sell'))


def test_lifecycle_metadata_never_falls_through_to_legacy(setup):
    from exchange.managed_spot_worker import route_request
    factory,c,_,_=setup;w=factory();r=request();r.strategy_id='other';r.position_lifecycle_id='bad-lifecycle'
    assert route_request(r,w)[0]==409
    assert not c.calls


def test_restart_rejects_proven_unsent_entry_after_final(setup):
    factory, client, manager, _ = setup
    worker = factory()
    entry, _ = worker.enqueue(request())
    asset = worker._rows(("QUEUED",))[0][1]
    assert worker.core.claim(asset, lambda qty: qty, Decimal(1), expected_event=entry)
    partial, _ = worker.enqueue(request("HL_TP_PARTIAL", ".006", stage="INITIAL"))
    final, _ = worker.enqueue(request("HL_SL", stage="SL1"))
    factory().step()
    assert not client.calls
    with manager.store.connect() as c:
        for event in (entry, partial, final):
            assert c.execute("SELECT state FROM managed_spot_events WHERE id=?", (event,)).fetchone() == ("REJECTED",)


def test_fill_outbox_recovers_after_commit_and_discord_failure(setup):
    from exchange.managed_spot_alerts import deliver_managed_alerts

    factory, client, manager, reports = setup
    worker = factory()
    attempts = []

    def discord_down(message, **kwargs):
        attempts.append(message)
        raise OSError("Discord unavailable")

    worker.notify = None  # Stop after commit, before delivery.
    event, _ = worker.enqueue(request())
    worker.step()
    with manager.store.connect() as c:
        assert c.execute("SELECT state FROM managed_spot_events WHERE id=?", (event,)).fetchone() == ("SETTLED",)
        assert c.execute("SELECT attempts,sent_at FROM managed_spot_notifications WHERE event=?", (event,)).fetchone() == (0, None)
    assert not deliver_managed_alerts(manager.store, discord_down)
    assert not deliver_managed_alerts(manager.store, discord_down)
    assert len(attempts) == 1
    with manager.store.connect() as c:
        c.execute("UPDATE managed_spot_notifications SET next_attempt_at=0 WHERE event=?", (event,))
    restarted = factory()
    restarted.step()
    restarted.step()
    assert len(client.calls) == 1
    assert len([message for message in reports if "FILL_SETTLED" in message]) == 1
    with manager.store.connect() as c:
        assert c.execute("SELECT attempts,sent_at IS NOT NULL FROM managed_spot_notifications WHERE event=?", (event,)).fetchone() == (2, 1)
