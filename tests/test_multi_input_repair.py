import sys, json, copy
from pathlib import Path
from datetime import date
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
from update import merge_missing_eod
def test_fill_only_missing_with_same_date_sources():
    before=json.loads((ROOT/'tests/fixtures/partial_20261130.json').read_text())
    fresh=copy.deepcopy(before)
    date_s=before['session']
    fresh['signals']['vxn']['value']=999
    fresh['signals']['qqqe_qqq']={'state':'bull','label':'BULLISH','value':0.5,'note':'test fixture','source':'fixture'}
    fresh['source_audit']['observations']['QQQE'].update(observation_session=date_s,status='same_date_observation')
    fresh['signals']['sp_breadth1d']={'state':'bear','label':'CONTRACTING','value':-2,'note':'test fixture','source':'fixture'}
    fresh['source_audit']['observations']['SPX_BREADTH200'].update(observation_session='2026-11-27',status='missing_for_session')
    result=merge_missing_eod(before,fresh,date.fromisoformat(date_s))
    assert result['signals']['vxn']==before['signals']['vxn']
    assert result['signals']['sp_breadth1d']==before['signals']['sp_breadth1d']
    assert result['markets']['nasdaq100']['score']['available']==15
    assert result['price_moves']==before['price_moves']
    assert result['history'][:-1]==before['history'][:-1]
    assert result['market_insights_history']['entries'][:-1]==before['market_insights_history']['entries'][:-1]
    assert result['validation_20w']==before['validation_20w']
    assert result['repair_metadata']['filled_signals']==['qqqe_qqq']
    assert before['signals']['qqqe_qqq']['state']=='na'
    assert merge_missing_eod(before,before,date.fromisoformat(date_s)) is None
