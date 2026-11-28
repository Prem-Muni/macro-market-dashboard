"""Isolated four-year research. No publication or production data mutations."""
import json
from pathlib import Path
import pandas as pd
import yfinance as yf
import pandas_market_calendars as mcal
import update, breadth
from engine import build_frames, build_day, score_of, SHARED, SP, ND, safe
from validation_20w import _stats, _nonoverlap

ROOT=Path(__file__).resolve().parents[1]
def main():
    frozen=json.loads((ROOT/'docs/data/latest.json').read_text())
    end=pd.Timestamp(frozen['session']); start=end-pd.DateOffset(months=48)
    warm=start-pd.DateOffset(months=14)
    update.HISTORY_START=str(warm.date())
    print('Downloading macro and ETF history from',warm.date(),flush=True)
    prices,sources,errors=update.download_yahoo()
    cb,cs,ce=update.official_cboe()
    for k,v in cb.items():prices[k]=v.combine_first(prices.get(k,pd.Series(dtype=float)))
    missing=set(update.SYMBOLS)-set(prices)
    if missing:print('Missing inputs',sorted(missing),flush=True)
    days=mcal.get_calendar('NYSE').schedule(start_date=warm,end_date=end).index.normalize().tz_localize(None)
    df=pd.DataFrame(prices).reindex(days)
    for sym in ['SPY','QQQ']:
        if not df[sym].loc[start:].notna().all():raise ValueError(sym+' missing dated closes')
        for rec in frozen['market_insights_history']['entries']:
            expected=rec[sym.lower()].get('close'); actual=df.loc[rec['session'],sym]
            if expected is not None and abs(expected-actual)>.025:raise ValueError(f'{sym} close anchor mismatch {rec["session"]} {expected} {actual}')
    print('Downloading constituent history',flush=True)
    def download(**kw):
        kw['start']=str(warm.date());kw['end']=str((end+pd.Timedelta(days=1)).date())
        return yf.download(**kw)
    membership=breadth.load_membership()
    names=sorted(set(membership['SP500'])|set(membership['NDX100']))
    closes,fail=breadth.acquire_closes(names,downloader=download,batch_size=40,max_seconds=420)
    extra,coverage,notes=breadth.calculate_breadth(days,membership,closes)
    print('Breadth coverage',coverage,'names retrieved',len(closes),'notes',notes,flush=True)
    f=build_frames(df,extra)
    records={}
    for i,day in enumerate(days):
        if day<start-pd.Timedelta(days=14):continue
        _,sigs=build_day(f,i,sources)
        records[i]={k:score_of(sigs,SHARED+keys) for k,keys in [('sp',SP),('nd',ND)]}
    out={'start':str(start.date()),'end':str(end.date()),'coverage':coverage,'constituents':len(closes),'markets':{}}
    for key,sym,vol,brcol,brthreshold in [('sp','SPY','VIX','breadth_5d',2),('nd','QQQ','VXN','nd_5d_delta',5)]:
        eligible=[]; total=0
        for i,day in enumerate(days):
            if day<start:continue
            total+=1
            rec=records[i][key]
            if not rec['complete']:continue
            old=records.get(i-5,{}).get(key,{})
            delta=rec['health']-old['health'] if old.get('complete') else None
            def compare(col,reverse=False):
                a,b=safe(f[col].iloc[i]),safe(f[col].iloc[i-5])
                return None if a is None or b is None else a<b if reverse else a>b
            br=safe(f[brcol].iloc[i])
            conf=[compare(vol,True),compare('credit_ratio'),None if br is None else br>=brthreshold,compare(sym)]
            eligible.append({'index':i,'date':day,'health':rec['health'],'delta':delta,'conf':sum(v is True for v in conf) if all(v is not None for v in conf) else None})
        old_by_date={pd.Timestamp(r['date']):r for r in frozen['history']}
        matches=[(r['health'],16-old_by_date[r['date']][key]) for r in eligible if r['date'] in old_by_date and old_by_date[r['date']][key+'_available']==16]
        rules={'control11':lambda r:r['health']>=11,'min10':lambda r:r['health']>=10,'min9':lambda r:r['health']>=9,'min8':lambda r:r['health']>=8,
          'min8_improving':lambda r:r['health']>=8 and r['delta'] is not None and r['delta']>=2,
          'early':lambda r:8<=r['health']<=10,
          'early_improving':lambda r:8<=r['health']<=10 and r['delta'] is not None and r['delta']>=2,
          'early_not_improving':lambda r:8<=r['health']<=10 and r['delta'] is not None and r['delta']<2,
          'early_confirmed':lambda r:8<=r['health']<=10 and r['conf'] is not None and r['conf']>=3,
          'conditional_combined':lambda r:r['health']>=11 or (8<=r['health']<=10 and r['delta'] is not None and r['delta']>=2),
          'all':lambda r:True,'risk_off':lambda r:r['health']<=5}
        s=f[sym]; periods={}
        def compact(rows,h):
            v=_stats(rows,h)
            return {k:v[k] for k in ('n','positive_pct','mean_pct','median_pct','p10_pct','worst_pct')}
        for label,first,last in [('48m',start,end),('older28m',start,end-pd.DateOffset(months=20)-pd.Timedelta(days=1)),('20m',end-pd.DateOffset(months=20),end),('20w',end-pd.Timedelta(weeks=20),end)]:
            subset=[r for r in eligible if first<=r['date']<=last]
            horizon={}
            for h in (1,5,10):
                obs=[]; delayed=[]; paired=[]
                for r in subset:
                    i=r['index']
                    if i+h>=len(days) or days[i+h]>last:continue
                    a={**r,'return_pct':100*(s.iloc[i+h]/s.iloc[i]-1)}
                    obs.append(a)
                    if i+h+1<len(days) and days[i+h+1]<=last:
                        paired.append(a);delayed.append({**r,'return_pct':100*(s.iloc[i+h+1]/s.iloc[i+1]-1)})
                common=_nonoverlap(delayed,h)
                horizon[str(h)]={name:{'close':compact([r for r in obs if rule(r)],h),'next':compact([r for r in delayed if rule(r)],h),'nonoverlap_next':compact([r for r in common if rule(r)],h)} for name,rule in rules.items()}
            periods[label]={'eligible':len(subset),'expected':sum(first<=x<=last for x in days),'counts':{n:sum(rule(r) for r in subset) for n,rule in rules.items()},'horizons':horizon}
        out['markets'][sym]={'total':total,'eligible':len(eligible),'overlap_n':len(matches),'overlap_same':sum(a==b for a,b in matches),'overlap_mean_abs_diff':round(sum(abs(a-b) for a,b in matches)/len(matches),3) if matches else None,'first_complete':str(eligible[0]['date'].date()) if eligible else None,'periods':periods}
    print('RESEARCH48_JSON='+json.dumps(out,separators=(',',':'),allow_nan=False),flush=True)
if __name__=='__main__':main()
