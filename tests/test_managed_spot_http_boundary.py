"""Actual FastAPI order boundary + v1 DTOs + Safe Retry; no startup or external I/O."""
import ast
import json
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Literal
import pytest
from fastapi import FastAPI, Request, BackgroundTasks
from fastapi.responses import ORJSONResponse
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic.v1 import BaseModel, ValidationError, validator, root_validator
from pydantic.v1.fields import ModelField
from harness import setup
setup()
from exchange import safe_retry
from exchange.managed_spot_worker import Worker, account_id
from test_managed_spot_worker import Client, request

ROOT=Path(__file__).resolve().parents[1]


def load_nodes(path, names, ns):
    tree=ast.parse(path.read_text(encoding='utf-8'))
    nodes=[]
    for node in tree.body:
        name=getattr(node,'name',None)
        if isinstance(node,ast.Assign) and len(node.targets)==1 and isinstance(node.targets[0],ast.Name):
            name=node.targets[0].id
        if name in names:
            nodes.append(node)
    assert len(nodes)==len(names)
    exec(compile(ast.Module(body=nodes,type_ignores=[]),str(path),'exec'),ns)


@pytest.fixture(scope='module')
def dto():
    ns=dict(__name__=__name__,BaseModel=BaseModel,Literal=Literal,validator=validator,root_validator=root_validator,
            Settings=lambda:NS(PASSWORD='synthetic-test-only'))
    load_nodes(ROOT/'exchange/model/schemas.py',{'EXCHANGE_LITERAL','QUOTE_LITERAL','SIDE_LITERAL','CRYPTO_EXCHANGES','STOCK_EXCHANGES','crypto_futures_code','get_extra_order_info','parse_side','parse_quote','OrderRequest','OrderBase','MarketOrder'},ns)
    return ns


@pytest.fixture
def boundary(tmp_path,monkeypatch,dto):
    c=Client(); m=safe_retry.Manager(safe_retry.Store(tmp_path/'http-safe.sqlite3')); calls=[]
    bot=NS(client=c,init_info=lambda _:None,position_mode='one-way')
    worker=Worker(m,lambda *_:bot,dto['OrderRequest'],safe_retry.Adapter,lambda _:account_id(c.apiKey),upbit=True)
    class Legacy:
        def init_info(self,i): self.order_info=i
        def record(self,i): calls.append((i.exchange,i.side,i.amount)); return {'id':'legacy-mock'}
        market_buy=market_sell=market_entry=market_close=record
    app=FastAPI(default_response_class=ORJSONResponse)
    settings=NS(SAFE_RETRY_ENABLED=False,VERIFIED_DISCORD_ALERTS=False,MANAGED_SPOT_ENABLED=False,UPBIT_SAFE_RETRY_ENABLED=True)
    ns=dict(app=app,Request=Request,BackgroundTasks=BackgroundTasks,MarketOrder=dto['MarketOrder'],
            ORJSONResponse=ORJSONResponse,RequestValidationError=RequestValidationError,ModelField=ModelField,
            ValidationError=ValidationError,json=json,settings=settings,get_bot=lambda *_:Legacy(),schedule_order_log=lambda *_:None)
    load_nodes(ROOT/'main.py',{'_v1_request','_order_http','order'},ns)
    monkeypatch.setattr(safe_retry,'get_manager',lambda *_:m,raising=False)
    with TestClient(app,raise_server_exceptions=False) as client:
        yield client,settings,app,worker,c,calls


def payload(reason='HL_ENTRY',qty='.012',stage='ENTRY'):
    req=request(reason,qty,stage=stage)
    fields=('exchange','base','quote','side','type','amount','strategy_id','position_lifecycle_id','signal_id','order_name','signal_sent_at')
    return dict(password='synthetic-test-only',**{name:getattr(req,name) for name in fields})


def enable(settings,app,worker):
    settings.MANAGED_SPOT_ENABLED=True;settings.SAFE_RETRY_ENABLED=True;app.state.managed_worker=worker


def test_http_legacy_both_routes(boundary):
    http,settings,app,w,c,calls=boundary
    p=dict(password='synthetic-test-only',exchange='BINANCE',base='BTC',quote='USDT',side='buy',amount='.012')
    for url in ('/','/order'):
        r=http.post(url,json=p);assert r.status_code==200 and r.json()=={'result':'success'}
    assert calls==[('BINANCE','buy',.012)]*2 and not c.calls


def test_http_disabled_or_not_ready(boundary):
    http,settings,app,w,c,calls=boundary
    assert http.post('/order',json=payload()).status_code==503
    settings.MANAGED_SPOT_ENABLED=True
    assert http.post('/',json=payload()).status_code==503
    assert not calls and not c.calls


def test_http_authenticated_managed_roundtrip(boundary):
    http,settings,app,w,c,calls=boundary;enable(settings,app,w)
    p=payload();r=http.post('/order',json=p);assert r.status_code==202
    assert http.post('/',json=p).json()==r.json() and not c.calls
    w.step();assert http.post('/order',json=p).status_code==200
    assert http.post('/order',json=payload('HL_TP_PARTIAL','.006','INITIAL')).status_code==202
    assert http.post('/order',json=payload('HL_SL','.006','STEP1')).status_code==202
    w.step();w.step()
    assert len(c.calls)==3 and str(c.calls[2][1])=='0.005895' and not calls


def test_http_auth_and_invalid_managed_never_reach_engine(boundary):
    http,settings,app,w,c,calls=boundary;enable(settings,app,w)
    assert http.post('/order',json=dict(payload(),password='wrong')).status_code==422
    assert http.post('/order',json=dict(payload(),strategy_id='legacy',position_lifecycle_id='bad')).status_code==409
    assert http.post('/order',json=dict(payload(),exchange='BITGET')).status_code==409
    w.step();assert not c.calls and not calls


def test_http_legacy_conflict_and_other_market(boundary):
    http,settings,app,w,c,calls=boundary;enable(settings,app,w)
    assert http.post('/order',json=payload()).status_code==202;w.step()
    p=dict(password='synthetic-test-only',exchange='BINANCE',base='BTC',quote='USDT',side='sell',amount='.001')
    assert http.post('/order',json=p).status_code==409
    assert http.post('/order',json=dict(p,base='ETH')).json()=={'result':'success'}
    assert calls==[('BINANCE','sell',.001)]
