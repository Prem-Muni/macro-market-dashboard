"""Read-only threshold sensitivity using frozen published reconstructed scores.
No production writes. Price series must match saved archive anchors and control returns.
"""
import json, math, sys
from pathlib import Path
import pandas as pd
import yfinance as yf
from eod_freshness import is_regular_session
from validation_20w import _stats, _nonoverlap

ROOT=Path(__file__).resolve().parents[1]
def valid(v):
    return pd.notna(v) and math.isfinite(float(v)) and float(v)>0
def stats(rows,h):
    s=_stats(rows,h)
    return {k:s[k] for k in ('n','positive_pct','mean_pct','median_pct','p10_pct','worst_pct','nonoverlap_n','nonoverlap_positive_pct','nonoverlap_median_pct')} | {'adverse_mean_pct':round(sum(r['adverse_pct'] for r in rows)/len(rows),3) if rows else None}
def study(snapshot, closes):
    end=pd.Timestamp(snapshot['session'])
    history=snapshot['history']
    start=pd.Timestamp(history[0]['date'])
    days=pd.DatetimeIndex([x for x in pd.date_range(start,end) if is_regular_session(x.date())])
    scores={pd.Timestamp(r['date']):r for r in history}
    prices=closes.reindex(days)
    result={}
    for key,symbol in [('sp','SPY'),('nd','QQQ')]:
        s=prices[symbol]
        if not all(valid(s.get(x)) for x in days):
            raise ValueError(symbol+' incomplete price dates: '+str([str(x.date()) for x in days if not valid(s.get(x))][:20]))
        for rec in snapshot['market_insights_history']['entries']:
            m=rec[symbol.lower()]
            expected=m.get('close')
            actual=s.get(pd.Timestamp(rec['session']))
            if valid(expected) and (not valid(actual) or abs(float(expected)-float(actual))>.025):
                raise ValueError(f'{symbol} close anchor mismatch {rec["session"]}: archive={expected}, vendor={actual}')
        result[symbol]={}
        for label,first in [('20w',end-pd.Timedelta(weeks=20)),('20m',end-pd.DateOffset(months=20))]:
            eligible=[]
            for i,day in enumerate(days):
                rec=scores.get(day,{})
                if day<first or rec.get(key+'_available')!=16:continue
                health=16-rec[key]
                prev=scores.get(days[i-5],{}) if i>=5 else {}
                improvement=health-(16-prev[key]) if prev.get(key+'_available')==16 else None
                eligible.append({'index':i,'health':health,'improvement':improvement})
            rules={'A_11':lambda r:r['health']>=11,'B_10':lambda r:r['health']>=10,'C_9':lambda r:r['health']>=9,'D_8':lambda r:r['health']>=8,'E_8_improving':lambda r:r['health']>=8 and r['improvement'] is not None and r['improvement']>=2,'early_8_10':lambda r:8<=r['health']<=10,'all':lambda r:True,'risk_off':lambda r:r['health']<=5}
            out={'start':str(first.date()),'end':str(end.date()),'eligible':len(eligible),'counts':{name:sum(rule(r) for r in eligible) for name,rule in rules.items()},'horizons':{}}
            for h in (1,5,10):
                primary=[]; paired=[]; delayed=[]
                for r in eligible:
                    i=r['index']
                    if i+h>=len(days):continue
                    def trade(entry):
                        vals=s.iloc[entry:entry+h+1].tolist()
                        returns=[100*(v/vals[0]-1) for v in vals]
                        return {**r,'return_pct':returns[-1],'adverse_pct':min(returns)}
                    a=trade(i);primary.append(a)
                    if i+h+1<len(days):paired.append(a);delayed.append(trade(i+1))
                independent=_nonoverlap(primary,h)
                independent_delayed=_nonoverlap(delayed,h)
                out['horizons'][str(h)]={name:{'signal_close':stats([r for r in primary if rule(r)],h),'paired_signal':stats([r for r in paired if rule(r)],h),'next_close':stats([r for r in delayed if rule(r)],h),'matched_nonoverlap':stats([r for r in independent if rule(r)],h),'matched_next_nonoverlap':stats([r for r in independent_delayed if rule(r)],h)} for name,rule in rules.items()}
            result[symbol][label]=out
        # Check control backtest against prior publication: excludes immature Nov 27 VXN repair, so matured returns must agree.
        k=key
        for h in ('1','5','10'):
            old=snapshot['validation_20w']['markets'][k]['regimes']['RISK-ON']['horizons'][h]
            new=result[symbol]['20w']['horizons'][h]['A_11']['signal_close']
            if old['n']!=new['n'] or abs(old['mean_pct']-new['mean_pct'])>.015 or abs(old['positive_pct']-new['positive_pct'])>.015:
                raise ValueError(f'{symbol} control mismatch horizon {h}: old {old["n"]}/{old["mean_pct"]}/{old["positive_pct"]} new {new["n"]}/{new["mean_pct"]}/{new["positive_pct"]}')
    return result
def main():
    snapshot=json.loads((ROOT/'docs/data/latest.json').read_text())
    start=snapshot['history'][0]['date'];end=str((pd.Timestamp(snapshot['session'])+pd.Timedelta(days=1)).date())
    series={}
    for symbol in ('SPY','QQQ'):
        for attempt in range(3):
            df=yf.download(symbol,start=start,end=end,interval='1d',auto_adjust=False,threads=False,progress=False,timeout=25)
            if not df.empty:break
        if df.empty:raise RuntimeError('Yahoo historical data unavailable for '+symbol)
        col=df['Close']
        if isinstance(col,pd.DataFrame):col=col.iloc[:,0]
        col.index=pd.DatetimeIndex(col.index).tz_localize(None).normalize()
        series[symbol]=col
    result=study(snapshot,pd.DataFrame(series))
    print('THRESHOLD_RESEARCH_JSON='+json.dumps(result,separators=(',',':'),allow_nan=False))
if __name__=='__main__':main()
