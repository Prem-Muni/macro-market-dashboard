"""Optional independent consolidated US equity/ETF daily bars.
Disabled unless the owner has confirmed permitted public derived-data use.
No order endpoint, raw vendor file, or credential logging.
"""
from __future__ import annotations
import os, math
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
import pandas as pd
import requests
from feed_recovery import ETFS, clean, merge_verified

NY=ZoneInfo("America/New_York")
URL="https://data.alpaca.markets/v2/stocks/bars"
def authorized():
    return (os.getenv("ALPACA_DERIVED_DATA_ALLOWED","").lower()=="true"
            and bool(os.getenv("ALPACA_KEY_ID")) and bool(os.getenv("ALPACA_SECRET_KEY")))

def bars(symbols,day,*,adjustment,get=None,now=None):
    """Batch/paginate historical SIP requests. Return exchange-date closes only."""
    if adjustment not in ("raw","all"):raise ValueError("invalid adjustment")
    if not authorized():return {}
    get=get or requests.get
    day=pd.Timestamp(day).date()
    now=now or datetime.now(timezone.utc)
    end=min(datetime.combine(day,time(23,59,59),NY),now-timedelta(minutes=16))
    start=datetime.combine(day-timedelta(days=45),time.min,NY)
    if end<=start:return {}
    headers={"APCA-API-KEY-ID":os.environ["ALPACA_KEY_ID"],"APCA-API-SECRET-KEY":os.environ["ALPACA_SECRET_KEY"]}
    symbols=sorted(set(symbols))
    out={}
    for off in range(0,len(symbols),50):
        group=symbols[off:off+50]
        # Yahoo represents share classes with hyphens; SIP uses dots.
        mapped={s.replace("-","."):s for s in group}
        params={"symbols":",".join(mapped),"timeframe":"1Day","start":start.isoformat(),"end":end.isoformat(),
                "adjustment":adjustment,"feed":"sip","sort":"asc","limit":10000}
        seen=set()
        for _ in range(8):
            response=get(URL,params=params,headers=headers,timeout=20)
            response.raise_for_status()
            payload=response.json()
            if not isinstance(payload.get("bars"),dict):raise ValueError("invalid historical response")
            for name,rows in payload["bars"].items():
                if name not in mapped or not isinstance(rows,list):continue
                for row in rows:
                    try:
                        stamp=pd.Timestamp(row["t"])
                        if stamp.tzinfo is None:continue
                        date=stamp.tz_convert(NY).date()
                        close=float(row["c"])
                        if date<=day and math.isfinite(close) and close>0:
                            out.setdefault(mapped[name],{})[pd.Timestamp(date)]=close
                    except (ValueError,TypeError,KeyError):continue
            token=payload.get("next_page_token")
            if not token:break
            if token in seen:raise ValueError("repeated pagination token")
            seen.add(token);params["page_token"]=token
        else:raise ValueError("historical page budget exceeded")
    return {k:clean(pd.Series(v,dtype=float)) for k,v in out.items()}

def recover_etfs(prices,sources,errors,day,fetch=bars):
    if not authorized():return {"status":"not configured or not authorized"}
    target=pd.Timestamp(day)
    missing=[k for k in ETFS if k in prices and target not in clean(prices[k]).index]
    if not missing:return {"status":"all ETF closes current"}
    try: incoming=fetch(missing,day,adjustment="raw")
    except Exception as exc:
        errors.append("Alpaca SIP ETF recovery: "+type(exc).__name__)
        return {"status":"provider unavailable"}
    status={}
    for k in missing:
        if k not in incoming:status[k]="missing dated response";continue
        merged,added=merge_verified(prices[k],incoming[k],target,min_overlap=5,rtol=.0005,atol=.005)
        if added and target in merged.index:
            prices[k]=merged;sources[k]="Yahoo historical + authorized Alpaca consolidated SIP daily close (overlap checked)"
            status[k]="recovered"
        else:status[k]="date or overlap mismatch"
    return status

def recover_breadth(sessions,membership,closes,fetch=bars):
    if not authorized():return closes,["Breadth SIP backup not configured or not authorized"]
    dates=pd.DatetimeIndex(sessions).normalize(); target=dates[-1]
    names=set().union(*(set(v) for v in membership.values()))
    missing=sorted(k for k in names if k in closes and len(closes[k])>=200 and not dates[-18:].isin(closes[k].dropna().index).all())
    if not missing:return closes,["Breadth SIP: no recent incomplete histories"]
    try:incoming=fetch(missing,target.date(),adjustment="all")
    except Exception as exc:return closes,["Breadth SIP request failed: "+type(exc).__name__]
    recovered=0
    for k in missing:
        if k not in incoming:continue
        fresh=incoming[k].reindex(dates[-45:]).dropna()
        merged,added=merge_verified(closes[k],fresh,target,min_overlap=5,rtol=.0005,atol=.005)
        if added and target in merged.index:
            closes[k]=merged
            if dates[-18:].isin(merged.dropna().index).all():recovered+=1
    return closes,[f"Breadth authorized SIP backup: {recovered}/{len(missing)} recent histories completed; adjusted overlap checked"]
