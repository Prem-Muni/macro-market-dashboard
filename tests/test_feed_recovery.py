import sys, json, copy
from pathlib import Path
from datetime import date, datetime
from zoneinfo import ZoneInfo
import pandas as pd
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
from feed_recovery import DEPENDENCIES, merge_verified, recover_raw, recover_constituents
from engine import SHARED,SP,ND
from update import merge_missing_eod,SYMBOLS
from schedule_gate import eligible

def test_registry_covers_every_score_and_raw_input():
    assert set(SHARED+SP+ND)<=set(DEPENDENCIES)
    assert set().union(*map(set,DEPENDENCIES.values()))==set(SYMBOLS)|{'SPX_BREADTH200','NDX_ADV','NDX_DECL'}

def test_exact_date_overlap_guard():
    dates=pd.date_range('2026-11-20',periods=6)
    old=pd.Series([100.]*5,index=dates[:-1])
    fresh=pd.Series([100.]*5+[101.],index=dates)
    result,ok=merge_verified(old,fresh,dates[-1],min_overlap=5)
    assert ok and result.iloc[-1]==101
    pd.testing.assert_series_equal(result.iloc[:-1],old,check_freq=False)
    assert not merge_verified(old,fresh*2,dates[-1])[1]
    assert not merge_verified(old,fresh,dates[-1]+pd.Timedelta(days=1))[1]

def test_same_symbol_requests_use_actual_provider_ticker():
    dates=pd.date_range('2026-11-20',periods=6)
    old=pd.Series([80.]*5,index=dates[:-1])
    seen=[]
    class T:
        def history(self,**kwargs):
            assert kwargs['auto_adjust'] is False
            return pd.DataFrame({'Close':[80.]*5+[81.]},index=dates)
    def ticker(symbol):seen.append(symbol);return T()
    prices={'OIL':old}; sources={}
    result=recover_raw(prices,sources,[],dates[-1].date(),{'OIL':'CL=F'},'2024-01-01',ticker_factory=ticker,download=lambda **kw:None)
    assert seen==['CL=F'] and result['OIL']=='recovered' and prices['OIL'].iloc[-1]==81
    assert prices['OIL'].iloc[:-1].tolist()==old.tolist()

def test_constituent_alt_recovery_preserves_adjusted_history():
    dates=pd.bdate_range('2025-01-01',periods=220)
    prior=pd.Series([100.]*219,index=dates[:-1])
    class T:
        def history(self,**kw):return pd.DataFrame()
    closes={'AAA':prior}
    result,notes=recover_constituents(dates,{'SP500':['AAA'],'NDX100':['AAA']},closes,ticker_factory=lambda _:T(),alternate=lambda k,d:pd.Series([100.]*44+[101.],index=dates[-45:]))
    assert result['AAA'].iloc[-1]==101 and result['AAA'].iloc[:-1].tolist()==prior.tolist()

def test_generic_signal_repair_preserves_other_signals():
    prev=json.loads((ROOT/'tests/fixtures/partial_20261130.json').read_text())
    # Simulate missing additional raw input; leave fixture scores consistent.
    prev['signals']['oil']={'state':'na','label':'N/A','value':None,'note':'fixture','source':''}
    for m in prev['markets'].values():
        s=m['score']; s['available']-=1;s['missing']+=1;s['health']-=1
        s['possible_max']+=1;s['complete']=False
    fresh=copy.deepcopy(prev)
    fresh['signals']['oil']={'state':'bull','label':'BULLISH','value':None,'note':'fixture','source':'fixture'}
    fresh['signals']['vxn']['value']=999
    d=date.fromisoformat(prev['session'])
    result=merge_missing_eod(prev,fresh,d)
    assert result is not None
    assert result['signals']['oil']['state']=='bull' and result['signals']['vxn']==prev['signals']['vxn']
    assert result['markets']['sp500']['score']['available']==15
    assert result['markets']['nasdaq100']['score']['available']==14
    assert result['price_moves']==prev['price_moves']

def test_after_midnight_repair_is_for_latest_completed_session_only():
    ct=ZoneInfo('America/Chicago');now=datetime(2026,12,1,0,30,tzinfo=ct)
    assert eligible('schedule','late',now,{'session':'2026-11-30'},False)
    assert not eligible('schedule','late',now,{'session':'2026-11-27'},False)
    assert not eligible('schedule','late',now,{'session':'2026-11-30'},True)
