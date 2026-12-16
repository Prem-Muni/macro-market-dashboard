"""Read-only data availability audit; never writes a dashboard snapshot."""
import sys,json,math
from pathlib import Path
from datetime import datetime,timezone
from zoneinfo import ZoneInfo
import pandas as pd
import yfinance as yf
import requests
sys.path.insert(0,str(Path(__file__).resolve().parent))
from breadth import load_membership,acquire_closes,calculate_breadth
from eod_freshness import is_regular_session
from eod_recovery import _close_series
from public_eod import fetch_public_daily
from feed_recovery import stooq_daily
target=pd.Timestamp("2026-11-30"); friday=pd.Timestamp("2026-11-27")
start="2025-09-30";end="2026-12-01"
dates=pd.DatetimeIndex([d for d in pd.date_range(start,target) if is_regular_session(d.date())])
membership=load_membership()
names=sorted(set().union(*map(set,membership.values())))
closes,notes=acquire_closes(names,history_start=start,history_end=end,max_seconds=350)
out={"membership":{k:len(v) for k,v in membership.items()},"acquired":len(closes),"notes":notes,"yf_version":yf.__version__,"date":str(target.date())}
# Show which calendar dates actually fail the fixed universe tests, not just counts.
for cutoff in (friday,target):
    ds=dates[dates<=cutoff]
    _,coverage,msg=calculate_breadth(ds,membership,{k:s[s.index<=cutoff] for k,s in closes.items()})
    info={}
    for index,universe in membership.items():
        needed=ds[-210:] if index=="SP500" else ds[-17:]
        gaps={}; categories={"no_history":[],"target_only":[],"older_only":[],"both":[]}
        for symbol in universe:
            s=closes.get(symbol)
            if s is None:
                categories["no_history"].append(symbol);continue
            missing=needed.difference(s.dropna().index)
            if not len(missing):continue
            for day in missing: gaps[str(day.date())]=gaps.get(str(day.date()),0)+1
            category="target_only" if len(missing)==1 and cutoff in missing else "both" if cutoff in missing else "older_only"
            categories[category].append(symbol)
        info[index]={"coverage":coverage.get(index),"counts":{k:len(v) for k,v in categories.items()},"symbols":categories,"most_missing_dates":sorted(gaps.items(),key=lambda kv:-kv[1])[:15]}
    out[str(cutoff.date())]=info
# Targeted, bounded probes: QQQE and a handful of actual failed constituents.
samp=[]
for index in ("NDX100","SP500"):
    for category in ("target_only","both","older_only","no_history"):
        for sym in out[str(target.date())][index]["symbols"][category][:2]:
            if sym not in samp:samp.append(sym)
samp=samp[:8]
def audit_daily(sym,**kw):
    try:
        frame=yf.Ticker(sym).history(interval="1d",actions=False,timeout=15,**kw)
        series=_close_series(frame,sym)
        return {"target_present":target in series.index,"last_date":str(series.index[-1].date()) if len(series) else None,"target_value_present":bool(target in series.index and math.isfinite(float(series.loc[target]))),"rows":len(series),"prior_present":friday in series.index}
    except Exception as exc:return {"error":type(exc).__name__,"detail":str(exc)[:120]}
out["targeted"]={}
for sym in ["QQQE","QQQ","SPY"]+samp:
    adj=sym not in ("QQQE","QQQ","SPY")
    info={"normal":audit_daily(sym,start="2026-11-20",end=end,auto_adjust=adj),
          "one_day":audit_daily(sym,start="2026-11-30",end=end,auto_adjust=adj),
          "repair":audit_daily(sym,start="2026-11-20",end=end,auto_adjust=adj,repair=True)}
    try:
        f=yf.Ticker(sym).history(start="2026-11-30",end=end,interval="5m",prepost=False,auto_adjust=False,actions=False,timeout=15)
        if len(f):
            idx=pd.DatetimeIndex(f.index);idx=idx.tz_convert("America/New_York") if idx.tz is not None else idx
            info["intraday"]={"rows":len(f),"last":str(idx[-1]),"has_1555":any(x.hour==15 and x.minute==55 for x in idx),"last_close_finite":bool(pd.notna(f["Close"].iloc[-1]))}
        else:info["intraday"]={"rows":0}
    except Exception as exc:info["intraday"]={"error":type(exc).__name__}
    if sym=="QQQE":
        for name,fn in (("nasdaq",fetch_public_daily),("stooq",stooq_daily)):
            try:
                s=fn(sym,target.date())
                info[name]={"rows":len(s),"latest":str(s.index[-1].date()) if len(s) else None,"target_present":target in s.index}
            except Exception as exc:info[name]={"error":type(exc).__name__,"http_status":getattr(getattr(exc,"response",None),"status_code",None)}
    out["targeted"][sym]=info
print("GAP_AUDIT_JSON="+json.dumps(out,default=str,sort_keys=True))
