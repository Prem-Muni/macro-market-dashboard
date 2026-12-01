import sys
from pathlib import Path
from datetime import datetime, timezone, date
import pandas as pd
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
from sip_backup import bars, recover_etfs, recover_breadth, authorized

def setup(monkeypatch):
    monkeypatch.setenv('ALPACA_DERIVED_DATA_ALLOWED','true')
    monkeypatch.setenv('ALPACA_KEY_ID','mock')
    monkeypatch.setenv('ALPACA_SECRET_KEY','mock')

def test_disabled_without_permission(monkeypatch):
    setup(monkeypatch)
    monkeypatch.delenv('ALPACA_DERIVED_DATA_ALLOWED')
    assert not authorized()
    assert bars(['QQQE'],date(2026,11,30),adjustment='raw',get=lambda *a,**k:1/0)=={}

def test_paged_sip_daily_exchange_dates(monkeypatch):
    setup(monkeypatch)
    calls=[]
    class Resp:
        def __init__(self,data):self.data=data
        def raise_for_status(self):pass
        def json(self):return self.data
    def get(url,params,headers,timeout):
        assert params['feed']=='sip' and params['adjustment']=='all'
        calls.append(dict(params))
        if not params.get('page_token'):
            return Resp({'bars':{'BRK.B':[{'t':'2026-11-27T05:00:00Z','c':100}]},'next_page_token':'a'})
        return Resp({'bars':{'BRK.B':[{'t':'2026-11-30T05:00:00Z','c':101},{'t':'2026-12-01T05:00:00Z','c':102}]},'next_page_token':None})
    out=bars(['BRK-B'],date(2026,11,30),adjustment='all',get=get,now=datetime(2026,12,1,1,0,tzinfo=timezone.utc))
    assert len(calls)==2 and out['BRK-B'].tolist()==[100,101]
    assert out['BRK-B'].index[-1]==pd.Timestamp('2026-11-30')

def test_etf_recovery_rejects_incompatible_history(monkeypatch):
    setup(monkeypatch)
    ds=pd.bdate_range('2026-11-20',periods=7)
    old=pd.Series([100.]*6,index=ds[:-1]);new=pd.Series([100.]*6+[101.],index=ds)
    prices={'QQQE':old}; sources={}
    assert recover_etfs(prices,sources,[],ds[-1].date(),fetch=lambda *a,**kw:{'QQQE':new*2})['QQQE']=='date or overlap mismatch'
    assert prices['QQQE'].equals(old)
    assert recover_etfs(prices,sources,[],ds[-1].date(),fetch=lambda *a,**kw:{'QQQE':new})['QQQE']=='recovered'
    assert prices['QQQE'].iloc[-1]==101

def test_breadth_adjusted_overlap(monkeypatch):
    setup(monkeypatch)
    ds=pd.bdate_range('2025-01-01',periods=220)
    closes={'ABC':pd.Series([100.]*219,index=ds[:-1])}
    def get(symbols,day,adjustment):
        assert adjustment=='all'
        return {'ABC':pd.Series([100.]*44+[101.],index=ds[-45:])}
    out,notes=recover_breadth(ds,{'SP500':['ABC'],'NDX100':['ABC']},closes,fetch=get)
    assert out['ABC'].iloc[-1]==101 and '1/1' in notes[0]
