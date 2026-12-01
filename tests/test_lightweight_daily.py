import sys, json, copy
from pathlib import Path
import numpy as np
import pandas as pd
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
from update import preserve_research, SYMBOLS
from engine import analyze
from breadth import acquire_closes

def test_live_only_skips_research_and_preserves_scored_model(monkeypatch):
    import engine
    dates=pd.bdate_range('2024-01-01',periods=700)
    t=np.arange(len(dates))
    data=pd.DataFrame({k:100+0.02*(i+1)*t+2*np.sin(t/13+i) for i,k in enumerate(SYMBOLS)},index=dates)
    extra=pd.DataFrame({'SPX_BREADTH200':60+5*np.sin(t/13),'NDX_ADV':60+5*np.sin(t/12),'NDX_DECL':40-5*np.sin(t/12)},index=dates)
    full=analyze(data,extra,history_months=20)
    def fail(*a,**k):raise AssertionError('daily path rebuilt research')
    monkeypatch.setattr(engine,'historical_backtest',fail)
    short=analyze(data.iloc[-290:],extra,live_only=True)
    assert short['session']==full['session']
    assert len(short['history'])==15
    assert short['backtest']==short['validation_20w']=={}
    assert short['risk_policy']==full['risk_policy']
    assert all(short['signals'][k]['state']==v['state'] for k,v in full['signals'].items())
    for market in ('sp500','nasdaq100'):
        assert short['markets'][market]['score']==full['markets'][market]['score']

def test_archived_research_migration_and_later_refresh():
    before=json.loads((ROOT/'tests/fixtures/partial_20261130.json').read_text())
    frozen=copy.deepcopy(before)
    out=preserve_research(copy.deepcopy(before),before)
    assert out['research_as_of']=='2026-11-27'
    assert len(out['research_history'])==421
    assert all(r['sp_available']==r['nd_available']==16 for r in out['research_history'])
    for k in ('session','markets','signals','price_moves','market_insights_history'):
        assert out[k]==before[k]
    assert before==frozen
    next_day=copy.deepcopy(before); next_day['session']='2026-12-01'
    next_day['history']=[{'date':'2026-12-01'}]
    new=preserve_research(next_day,out)
    for k in ('research_history','research_as_of','validation_20w','backtest'):
        assert new[k]==out[k]
    assert new['history']==[{'date':'2026-12-01'}]

def test_constituent_download_window_is_explicit():
    dates=pd.bdate_range('2025-10-01',periods=290)
    calls=[]
    def fetch(**kw):
        calls.append(kw)
        return pd.DataFrame({'Close':np.arange(len(dates))+100.},index=dates)
    data,errors=acquire_closes(['ABC'],downloader=fetch,history_start='2025-09-30',history_end='2026-12-01')
    assert calls[0]['start']=='2025-09-30' and calls[0]['end']=='2026-12-01'
    assert calls[0]['auto_adjust'] is True
    assert len(data['ABC'])==290 and not errors
