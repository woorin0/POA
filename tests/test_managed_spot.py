from contextlib import contextmanager
from decimal import Decimal, ROUND_DOWN
import sqlite3
import pytest
from harness import setup
setup()
from exchange.managed_spot import ManagedSpot, ManagedError, key


class TestStore:
    __test__ = False
    def __init__(self,path): self.path=path
    @contextmanager
    def connect(self):
        c=sqlite3.connect(self.path,timeout=5)
        try:
            c.execute('BEGIN IMMEDIATE'); yield c; c.commit()
        except BaseException:
            c.rollback(); raise
        finally: c.close()


@pytest.fixture
def engine(tmp_path): return ManagedSpot(TestStore(tmp_path/'safe.sqlite3'))


def send(e, reason='HL_ENTRY', strategy='DualLong|AUTO1|A', cycle='1', qty='0.012', stage='ENTRY'):
    life=strategy+'|HL|123|'+cycle
    sig=life+'|'+reason+'|'+stage
    if reason=='HL_SL': sig=life+'|SL|FULL'
    return e.enqueue(exchange='BINANCE',account='local',base='BTC',quote='USDT',strategy_id=strategy,lifecycle=life,signal_id=sig,order_name=reason+'|'+life+'|'+stage,side='buy' if reason=='HL_ENTRY' else 'sell',amount=qty)


ASSET=key('BINANCE','local','BTC')
def precision(q): return q.quantize(Decimal('.000001'),rounding=ROUND_DOWN)
def claim(e,available='1'): return e.claim(ASSET,precision,available)
def buy(e, strategy='DualLong|AUTO1|A', fee='0.00001'):
    event,_=send(e,strategy=strategy); assert claim(e)==(event,'buy',Decimal('.012'))
    e.settle(event,order_id=event,filled='.0118',base_fee=fee)
    return event


def test_partial_then_stop(engine):
    buy(engine)
    p,_=send(engine,'HL_TP_PARTIAL',qty='.006',stage='INITIAL')
    s,_=send(engine,'HL_SL',qty='.006',stage='STEP1')
    assert claim(engine)==(p,'sell',Decimal('.005895'))
    assert claim(engine) is None
    engine.settle(p,order_id='p',filled='.005895',base_fee=0)
    assert claim(engine)==(s,'sell',Decimal('.005895'))
    assert engine.settle(s,order_id='s',filled='.005895',base_fee=0)=='SETTLED'
    assert claim(engine) is None


def test_duplicate_and_conflict(engine):
    event=buy(engine)
    assert send(engine)==(event,'SETTLED')
    with pytest.raises(ManagedError): send(engine,qty='.013')
    assert claim(engine) is None


def test_unknown_survives_restart(engine):
    event,_=send(engine); claim(engine); engine.unknown(event)
    other,_=send(engine,'HL_SL',qty='.012',stage='INITIAL')
    restored=ManagedSpot(engine.store); assert claim(restored) is None
    restored.settle(event,order_id='b',filled='.012',base_fee=0)
    assert claim(restored)==(other,'sell',Decimal('.012'))


def test_stale_exit_and_exit_before_entry(engine):
    event,state=send(engine,'HL_SL',cycle='old',stage='INITIAL')
    assert state=='REJECTED'
    with pytest.raises(ManagedError): send(engine,cycle='old')
    buy(engine)
    assert send(engine,'HL_SL',cycle='old',stage='INITIAL')==(event,'REJECTED')


def test_other_strategy_inventory(engine):
    buy(engine); buy(engine,'DualLong|AUTO1|B')
    s,_=send(engine,'HL_SL',stage='INITIAL')
    assert claim(engine,available='.020') is None
    assert claim(engine,available='.02358')==(s,'sell',Decimal('.011790'))
    engine.settle(s,order_id='s',filled='.011790',base_fee=0)
    with engine.store.connect() as c:
        assert sorted(Decimal(x[0]) for x in c.execute('SELECT remaining FROM managed_spot_positions'))==[Decimal(0),Decimal('.01179')]


def test_terminal_partial_sell_review(engine):
    buy(engine); s,_=send(engine,'HL_SL',stage='INITIAL'); claim(engine)
    assert engine.settle(s,order_id='s',filled='.004',base_fee=0)=='REVIEW'
    assert claim(engine) is None
    with pytest.raises(ManagedError): send(engine,cycle='new')


def test_settlement_replay_and_conflict(engine):
    event=buy(engine)
    assert engine.settle(event,order_id=event,filled='.0118',base_fee='.00001')=='SETTLED'
    with pytest.raises(ManagedError): engine.settle(event,order_id=event,filled='.0117',base_fee='.00001')


def test_legacy_tables_preserved(engine):
    with engine.store.connect() as c:
        c.execute('CREATE TABLE legacy (value TEXT)'); c.execute("INSERT INTO legacy VALUES ('keep')")
    ManagedSpot(engine.store); buy(engine)
    with engine.store.connect() as c: assert c.execute('SELECT value FROM legacy').fetchone()==('keep',)


def test_final_exit_not_stranded_when_q_exceeds_tv_or_tv_zero(engine):
    buy(engine)
    # Reject two partials via terminal rejection so tv drops to 0.004 while remaining is still 0.01179
    p1, _ = send(engine, 'HL_TP_PARTIAL', qty='.004', stage='P1')
    assert claim(engine) == (p1, 'sell', Decimal('.003930'))
    engine.reject_terminal(p1)
    p2, _ = send(engine, 'HL_TP_PARTIAL', qty='.004', stage='P2')
    assert claim(engine) == (p2, 'sell', Decimal('.005895'))
    engine.reject_terminal(p2)
    # Invalid partial >= tv (0.004 >= 0.004) is skipped, and protective FINAL exit (.012 > tv=0.004) STILL executes!
    p3, _ = send(engine, 'HL_TP_PARTIAL', qty='.004', stage='P3')
    s, _ = send(engine, 'HL_SL', qty='.012', stage='STEP1')
    assert claim(engine) == (s, 'sell', Decimal('.011790'))
    assert engine.settle(s, order_id='s-final', filled='.011790', base_fee=0) == 'SETTLED'
    with engine.store.connect() as c:
        assert c.execute('SELECT state, remaining FROM managed_spot_positions').fetchone() == ('CLOSED', '0.000000')
        assert c.execute('SELECT state FROM managed_spot_events WHERE id=?', (p3,)).fetchone() == ('REJECTED',)
