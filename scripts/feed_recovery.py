"""Same-instrument, exact-session recovery. No proxies, stale bars or fabricated values."""
from __future__ import annotations
import io, math, os, time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import pandas as pd
import requests
from eod_recovery import _close_series

# All scored and informational signals; dependencies are raw inputs, not proxies.
DEPENDENCIES = {
    "oil": ("OIL","SPY"), "usd": ("USD","SPY"), "tnx": ("TNX","SPY"),
    "credit": ("HYG","IEF"), "copper": ("COPPER",), "vix_curve": ("VIX","VIX3M"),
    "vix": ("VIX",), "vxn": ("VXN",),
    "sp_def": ("XLP","XLV","XLU","SPY"), "nd_def": ("XLP","XLV","XLU","QQQ"),
    "sp_xle": ("XLE","SPY"), "nd_xle": ("XLE","QQQ"),
    "sp_smh": ("SMH","SPY"), "nd_smh": ("SMH","QQQ"),
    "spy_trend": ("SPY",), "qqq_trend": ("QQQ",),
    "sp_rsi14": ("SPY",), "nd_rsi14": ("QQQ",),
    "sp_macd": ("SPY",), "nd_macd": ("QQQ",),
    "rsp_spy": ("RSP","SPY"), "qqqe_qqq": ("QQQE","QQQ"),
    "iwm_spy": ("IWM","SPY"), "iwm_qqq": ("IWM","QQQ"),
    "sp_breadth1d": ("SPX_BREADTH200",), "sp_breadth5d": ("SPX_BREADTH200",),
    "sp_breadth200": ("SPX_BREADTH200",),
    "nd_breadth1d": ("NDX_ADV","NDX_DECL"), "nd_breadth5d": ("NDX_ADV","NDX_DECL"),
}
CONFIRMATION_DEPENDENCIES = {
    "sp500": {"volatility":("vix",), "credit":("credit",), "breadth":("sp_breadth5d",), "price":("spy_trend",)},
    "nasdaq100": {"volatility":("vxn",), "credit":("credit",), "breadth":("nd_breadth5d",), "price":("qqq_trend",)},
}
ETFS=("SPY","QQQ","RSP","QQQE","IWM","SMH","XLE","XLP","XLV","XLU","HYG","IEF")

def clean(series):
    s=pd.to_numeric(series,errors="coerce").dropna().sort_index()
    s.index=pd.DatetimeIndex(s.index).tz_localize(None).normalize()
    return s.loc[~s.index.duplicated(keep="last") & s.map(lambda x: math.isfinite(float(x)) & (x>0))]

def merge_verified(old, fresh, target, *, min_overlap=3, rtol=.001, atol=.01):
    """Retain old values; allow only a dated bar on a closely matching price basis."""
    old=clean(old); fresh=clean(fresh); target=pd.Timestamp(target)
    fresh=fresh.loc[fresh.index<=target]
    if target not in fresh.index: return old,False
    overlap=old.index.intersection(fresh.index)
    overlap=overlap[overlap<target][-5:]
    if len(overlap)<min_overlap: return old,False
    if ((fresh.loc[overlap]-old.loc[overlap]).abs() > atol+rtol*old.loc[overlap].abs()).any():
        return old,False
    merged=old.combine_first(fresh).sort_index()
    return merged,bool(len(merged)>len(old))

def recover_exact_day(old, symbol, target, ticker_factory, *, adjusted=False):
    """Provider daily bars only, queried one exchange date at a time.
    Validate the prior close on the identical request path; never splice a
    different price basis or an intraday reconstruction. Reject corporate
    actions on the recovered adjusted session for manual review.
    """
    old=clean(old); target=pd.Timestamp(target).normalize()
    if target in old.index or old.empty:return old,False
    previous=old.index[old.index<target]
    if not len(previous):return old,False
    prior=previous[-1]
    if (target-prior).days>7:return old,False
    ticker=ticker_factory(symbol)
    def fetch(day):
        return ticker.history(start=day.date().isoformat(),
            end=(day+pd.Timedelta(days=1)).date().isoformat(),
            interval="1d",auto_adjust=adjusted,actions=True,timeout=10)
    try:
        frame=fetch(target)
        fresh=clean(_close_series(frame,symbol))
        if list(fresh.index)!=[target]:return old,False
        if adjusted:
            for col in ("Dividends","Stock Splits","Capital Gains"):
                if col in frame and (pd.to_numeric(frame[col],errors="coerce").fillna(0)!=0).any():
                    return old,False
        anchor=clean(_close_series(fetch(prior),symbol))
        if list(anchor.index)!=[prior]:return old,False
        p=float(old.loc[prior]); v=float(fresh.loc[target])
        if abs(float(anchor.loc[prior])-p)>.005+.0005*abs(p):return old,False
        if abs(v/p-1)>.25:return old,False
        return old.combine_first(fresh).sort_index(),True
    except Exception:
        return old,False

def stooq_daily(symbol,target,get=None):
    """Optional public CSV path, only US-listed stocks/ETFs. No bypass on denial."""
    if not symbol or not all(c.isalnum() or c in ".-" for c in symbol): raise ValueError("invalid US equity symbol")
    target=pd.Timestamp(target)
    get=get or requests.get
    response=get("https://stooq.com/q/d/l/",params={"s":symbol.lower().replace("-",".")+".us",
        "i":"d","d1":(target-pd.Timedelta(days=40)).strftime("%Y%m%d"),"d2":target.strftime("%Y%m%d")},timeout=10)
    response.raise_for_status()
    df=pd.read_csv(io.StringIO(response.text))
    if not {"Date","Close"}.issubset(df.columns): raise ValueError("no daily CSV data")
    return clean(pd.Series(pd.to_numeric(df["Close"],errors="coerce").values,index=pd.to_datetime(df["Date"],errors="raise")))

def recover_raw(prices,sources,errors,required_day,symbols,history_start,*,ticker_factory=None,download=None,max_seconds=150):
    """Each raw symbol gets an independent request path when the batch is missing.
    Missing entire history uses the same instrument's long history; short retries
    must match earlier observations before filling recent gaps.
    """
    if ticker_factory is None or download is None:
        import yfinance as yf
        ticker_factory=ticker_factory or yf.Ticker; download=download or yf.download
    target=pd.Timestamp(required_day); end=(target+pd.Timedelta(days=1)).date().isoformat()
    started=time.monotonic(); statuses={}
    for key,symbol in symbols.items():
        old=clean(prices.get(key,pd.Series(dtype=float)))
        if target in old.index: statuses[key]="primary_current"; continue
        if time.monotonic()-started>max_seconds: statuses[key]="retry_budget_exhausted"; continue
        long=len(old)<200
        begin=history_start if long else (target-pd.Timedelta(days=45)).date().isoformat()
        for label,fetch in (
            ("single-symbol history",lambda:ticker_factory(symbol).history(start=begin,end=end,interval="1d",auto_adjust=False,actions=False,timeout=12)),
            ("single-symbol download",lambda:download(tickers=symbol,start=begin,end=end,interval="1d",auto_adjust=False,threads=False,progress=False,timeout=12)),
        ):
            try:
                fresh=clean(_close_series(fetch(),symbol)); fresh=fresh.loc[fresh.index<=target]
                if old.empty and target in fresh.index:
                    merged,added=fresh,True
                else: merged,added=merge_verified(old,fresh,target)
                if added and target in merged.index:
                    prices[key]=merged; sources[key]="Yahoo Finance (unofficial): "+symbol+" "+label+" recovery"
                    statuses[key]="recovered"; break
            except Exception as exc: errors.append(f"{key} {label}: {type(exc).__name__}")
        if key not in statuses and time.monotonic()-started<=max_seconds:
            merged,added=recover_exact_day(old,symbol,target,ticker_factory)
            if added:
                prices[key]=merged; sources[key]="Yahoo Finance (unofficial): "+symbol+" exact-session daily recovery (prior close checked)"
                statuses[key]="recovered_exact_session"
        if key not in statuses: statuses[key]="missing_after_retry"
    return statuses

def recover_etf_stooq(prices,sources,errors,day,fetch=stooq_daily):
    target=pd.Timestamp(day); statuses={}
    for key in ETFS:
        old=clean(prices.get(key,pd.Series(dtype=float)))
        if target in old.index: continue
        if len(old)<3: statuses[key]="no comparison history"; continue
        try:
            new,added=merge_verified(old,fetch(key,day),target,min_overlap=5,rtol=.0005,atol=.005)
            if added and target in new.index:
                prices[key]=new; sources[key]="Yahoo historical + Stooq same-symbol daily CSV (overlap checked)"
                statuses[key]="recovered"
            else: statuses[key]="missing or price-basis mismatch"
        except Exception as exc: statuses[key]="unavailable: "+type(exc).__name__
    errors.extend(f"Stooq {k}: {v}" for k,v in statuses.items() if v!="recovered")
    return statuses

def recover_constituents(sessions,membership,closes,*,ticker_factory=None,alternate=stooq_daily,max_seconds=90,max_names=100):
    """Bounded parallel single-stock recovery; retain adjusted price basis.
    No raw Nasdaq close is mixed into adjusted constituent histories.
    """
    if ticker_factory is None:
        import yfinance as yf
        ticker_factory=yf.Ticker
    dates=pd.DatetimeIndex(sessions).normalize(); target=dates[-1]
    tickers=sorted(set().union(*[set(v) for v in membership.values()]))
    # Prioritize stocks common to both indices, then Nasdaq coverage, then SPX.
    nd=set(membership.get("NDX100",[])); sp=set(membership.get("SP500",[]))
    tickers.sort(key=lambda k:(k not in nd or k not in sp,k not in nd,k))
    missing=[k for k in tickers if k in closes and len(closes[k])>=200 and not dates[-18:].isin(closes[k].dropna().index).all()]
    started=time.monotonic(); counts={"yahoo":0,"exact_session":0,"stooq":0,"unresolved":0}
    def recover(k):
        old=clean(closes[k]); begin=(target-pd.Timedelta(days=45)).date().isoformat()
        end=(target+pd.Timedelta(days=1)).date().isoformat()
        if target not in old.index and time.monotonic()-started<=max_seconds:
            merged,added=recover_exact_day(old,k,target,ticker_factory,adjusted=True)
            if added:return k,merged,"exact_session"
        for label,fetch in (("yahoo",lambda:_close_series(ticker_factory(k).history(start=begin,end=end,interval="1d",auto_adjust=True,actions=False,timeout=10),k)),
                            ("stooq",lambda:alternate(k,target.date()))):
            if time.monotonic()-started>max_seconds: break
            try:
                fresh=fetch().reindex(dates[-45:]).dropna()
                merged,added=merge_verified(old,fresh,target,min_overlap=5,rtol=.0005,atol=.005)
                if added and target in merged.index:return k,merged,label
            except Exception: pass
        return k,old,"unresolved"
    with ThreadPoolExecutor(max_workers=4) as pool:
        for k,series,label in pool.map(recover,missing[:max_names]):
            counts[label]+=1
            if label!="unresolved":closes[k]=series
    return closes,["Breadth individual/alternate recovery: "+str(counts)+"; "+str(len(missing))+" histories needed retry"]

def recover_authorized(prices,sources,errors,day,keys,root):
    """Optional owner-authorized exact-instrument daily CSV. No new paid provider.
    Require existing overlap; never insert a differently defined proxy.
    """
    frames=[]; path=Path(root)/"inputs"/"exact_eod.csv"
    url=os.environ.get("EXACT_EOD_DATA_URL","").strip()
    try:
        if path.exists():frames.append(pd.read_csv(path))
        if url:
            r=requests.get(url,timeout=20);r.raise_for_status();frames.append(pd.read_csv(io.StringIO(r.text)))
        if not frames:return {}
        df=pd.concat(frames,ignore_index=True)
        df["date"]=pd.to_datetime(df["date"],errors="raise").dt.normalize()
        df=df.drop_duplicates("date",keep="last").set_index("date")
    except Exception as exc:
        errors.append("Authorized exact EOD input unavailable: "+type(exc).__name__);return {}
    target=pd.Timestamp(day); statuses={}
    for key in keys:
        if key not in df:continue
        old=clean(prices.get(key,pd.Series(dtype=float)))
        if target in old.index:continue
        merged,added=merge_verified(old,df[key],target,min_overlap=3,rtol=.0005,atol=.005)
        if added and target in merged.index:
            prices[key]=merged;sources[key]="Authorized exact-instrument EOD supplement (overlap checked)"
            statuses[key]="recovered"
        else:statuses[key]="rejected: missing date or incompatible basis"
    return statuses
