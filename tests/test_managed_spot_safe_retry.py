"""Exercise actual Safe Retry Store/Manager/Adapter with in-memory venue doubles."""
from decimal import Decimal
from types import SimpleNamespace as NS
import json
import pytest
from harness import setup
setup()
from exchange.safe_retry import Store, Manager, Adapter
from exchange.managed_spot_worker import Worker, account_id
from test_managed_spot_worker import Client, request, info


def actual_info(**kwargs):
    return info(**dict({'price':None,'is_coinm':False,'stop_price':None,'profit_price':None,'is_buy':kwargs['side']=='buy'},**kwargs))


def build(tmp_path,client):
    manager=Manager(Store(tmp_path/'actual_safe.sqlite3'))
    bot=NS(client=client,init_info=lambda _:None,position_mode='one-way')
    worker=Worker(manager,lambda *_:bot,actual_info,Adapter,lambda _:account_id(client.apiKey),upbit=True)
    return worker,manager,bot


@pytest.mark.parametrize('venue',['BINANCE','BYBIT','OKX','UPBIT'])
def test_real_manager_partial_buy_then_tp_stop(tmp_path,venue):
    c=Client();w,m,_=build(tmp_path,c); r=request(exchange=venue)
    event,_=w.enqueue(r); w.step(); assert w.enqueue(r)==(event,'SETTLED')
    w.enqueue(request('HL_TP_PARTIAL','.006',exchange=venue,stage='INITIAL'))
    w.enqueue(request('HL_SL','.006',exchange=venue,stage='STEP1'))
    w.step();w.step()
    assert [x[1] for x in c.calls]==[Decimal('.012'),Decimal('.005895'),Decimal('.005895')]
    client_key={'BINANCE':'newClientOrderId','BYBIT':'orderLinkId','OKX':'clOrdId','UPBIT':'identifier'}[venue]
    assert len({x[3][client_key] for x in c.calls})==3
    with m.store.connect() as db:
        assert db.execute('SELECT state,remaining FROM managed_spot_positions').fetchone()==('CLOSED','0.000000')
        assert db.execute('SELECT state FROM safe_orders ORDER BY rowid').fetchall()==[('CANCELED',),('FILLED',),('FILLED',)]
        assert not db.execute('SELECT * FROM safe_locks').fetchall()


def test_real_manager_restore_and_reconcile(tmp_path):
    c=Client();w,m,bot=build(tmp_path,c); c.defer=True
    w.enqueue(request()); w.step(); assert len(m.store.pending())==1
    w.enqueue(request('HL_SL'));w,m,bot=build(tmp_path,c)
    pending=m.store.recover();assert pending[0]['state']=='UNKNOWN'
    w.step();assert len(c.calls)==1
    row=m.store.pending()[0]; c.orders[row['order_id']]['status']='closed'
    observation=Adapter(bot,actual_info(exchange='BINANCE',base='BTC',quote='USDT',side='buy')).reconcile(row)
    assert observation and m.record(row,observation)
    c.defer=False;w.step();assert len(c.calls)==2
    w.step();assert len(c.calls)==2 and not m.store.pending()


def test_real_manager_definite_rejection(tmp_path):
    c=Client();w,m,_=build(tmp_path,c);c.fetch_free_balance=lambda:{'BTC':1,'USDT':0}
    event,_=w.enqueue(request());w.step();assert not c.calls
    assert w.enqueue(request())==(event,'REJECTED')
    with m.store.connect() as db:
        assert db.execute('SELECT state FROM safe_orders').fetchone()==('FAILED',)
        assert db.execute('SELECT state FROM managed_spot_positions').fetchone()==('REJECTED',)
    assert not m.store.pending()
