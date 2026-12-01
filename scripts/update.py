#!/usr/bin/env python3
"""Scheduled EOD updater. Requires network and permitted public/personal research feeds.

Never inserts guessed market data. On failure, retains last verified snapshot on disk.
"""
from __future__ import annotations
import io
from copy import deepcopy
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import pandas as pd
import requests
from engine import analyze, scored_signal_changes, score_momentum_bounds, swing_from_bounds, volatility_signal, score_of, score_of_legacy14, SHARED, SP, ND, safe
from breadth import derive_breadth
from price_risk import build_price_moves
from insights_history import merge_daily_archive
from daily_macd import calculate_daily_macd
from eod_freshness import check_snapshot_session, expected_close, most_recent_completed_session, is_early_close
from source_audit import build_source_audit
from snapshot_integrity import check_completed_snapshot
from eod_recovery import recover_missing_equity_closes, recover_vxn_close
from public_eod import recover_public_etf_closes
from feed_recovery import DEPENDENCIES as SIGNAL_INPUTS, CONFIRMATION_DEPENDENCIES, recover_raw, recover_etf_stooq, recover_authorized
from zoneinfo import ZoneInfo

ROOT=Path(__file__).resolve().parents[1]
DATA=ROOT/"docs"/"data"
OUT=DATA/"latest.json"
SYMBOLS={
 "SPY":"SPY", "QQQ":"QQQ", "RSP":"RSP", "QQQE":"QQQE", "IWM":"IWM", "SMH":"SMH",
 "XLE":"XLE", "XLP":"XLP", "XLV":"XLV", "XLU":"XLU", "HYG":"HYG", "IEF":"IEF",
 "OIL":"CL=F", "COPPER":"HG=F", "USD":"DX-Y.NYB", "TNX":"^TNX",
 "VIX":"^VIX", "VXN":"^VXN", "VIX3M":"^VIX3M",
}
FALLBACKS={}  # no substitute ETF for the Dollar Index
CBOE={k:f"https://cdn-api.cboe.com/api/global/us_indices/daily_prices/{k}_History.csv" for k in ("VIX","VXN","VIX3M")}
EXTRA_COLUMNS={"SPX_BREADTH200","NDX_ADV","NDX_DECL"}
# Twenty months of evaluated signals plus 200+ trading-session lookback.
# Use an explicit historical start: yfinance does not document 3y/20mo periods.
HISTORY_START=(pd.Timestamp.now(tz="UTC").tz_localize(None).normalize()
               -pd.DateOffset(months=34)).strftime("%Y-%m-%d")

def download_yahoo(start=None, end=None):
    import yfinance as yf
    series={}
    sources={}
    errors=[]
    start=start or HISTORY_START
    names=list(SYMBOLS)
    # Chunks are gentler on an unofficial upstream. Per-symbol gaps remain N/A.
    for ix in range(0,len(names),5):
        batch=names[ix:ix+5]
        tickers=[SYMBOLS[k] for k in batch]
        try:
            data=yf.download(tickers=tickers,start=start,end=end,interval="1d",auto_adjust=False,threads=False,
                             group_by="ticker",progress=False,timeout=25)
        except Exception as exc:
            errors.append(f"Yahoo batch {tickers}: {exc}")
            continue
        for key,symbol in zip(batch,tickers):
            try:
                if isinstance(data.columns,pd.MultiIndex):
                    sub=data[symbol] if symbol in data.columns.get_level_values(0) else data.xs(symbol,axis=1,level=1)
                else: sub=data
                vals=pd.to_numeric(sub["Close"],errors="coerce").dropna()
                if vals.empty: continue
                vals.index=pd.DatetimeIndex(vals.index).tz_localize(None).normalize()
                series[key]=vals[~vals.index.duplicated(keep="last")]
                sources[key]=f"Yahoo Finance via yfinance (unofficial): {symbol}"
            except Exception as exc:
                errors.append(f"Yahoo symbol {symbol}: {exc}")
    for key,alt in FALLBACKS.items():
        if key in series and len(series[key])>20: continue
        try:
            data=yf.download(alt,start=start,end=end,interval="1d",auto_adjust=False,threads=False,progress=False,timeout=25)
            vals=data["Close"]
            if isinstance(vals,pd.DataFrame): vals=vals.iloc[:,0]
            vals=pd.to_numeric(vals,errors="coerce").dropna()
            if not vals.empty:
                vals.index=pd.DatetimeIndex(vals.index).tz_localize(None).normalize()
                series[key]=vals
                sources[key]=f"Yahoo Finance fallback (unofficial): {alt}"
        except Exception as exc: errors.append(f"Yahoo fallback {alt}: {exc}")
    return series,sources,errors


def official_cboe(keys=None, *, fresh=False):
    result={}; sources={}; errors=[]
    session=requests.Session()
    session.headers.update({"User-Agent":"MacroMarketDashboard/0.1 personal-research"})
    if fresh: session.headers.update({'Cache-Control':'no-cache','Pragma':'no-cache'})
    for key,url in CBOE.items():
        if keys is not None and key not in keys: continue
        try:
            r=session.get(url,timeout=30); r.raise_for_status()
            raw=r.text.splitlines()
            start=next(i for i,line in enumerate(raw) if line.upper().strip().lstrip('\ufeff').startswith("DATE,"))
            df=pd.read_csv(io.StringIO("\n".join(raw[start:])))
            df.columns=[str(c).strip().upper() for c in df.columns]
            dates=pd.to_datetime(df["DATE"],errors="coerce")
            close=pd.to_numeric(df["CLOSE"],errors="coerce")
            s=pd.Series(close.values,index=pd.DatetimeIndex(dates).tz_localize(None).normalize(),dtype=float).dropna().sort_index()
            if len(s)<30: raise ValueError("Less than 30 rows")
            result[key]=s[~s.index.duplicated(keep="last")]
            sources[key]=f"Cboe official historical CSV: {key}"
        except Exception as exc: errors.append(f"Cboe {key}: {exc}")
    return result,sources,errors


def load_extra():
    """Optional supplemental CSV, furnished by a licensed/authorized data provider.

    Valid input: date,SPX_BREADTH200,NDX_ADV,NDX_DECL
    SPX_BREADTH200 is in units 0..100 (e.g. 46.2, NOT 0.462).
    """
    frames=[]; errors=[]
    local=ROOT/"inputs"/"supplemental.csv"
    if local.exists():
        try: frames.append(pd.read_csv(local))
        except Exception as exc: errors.append(f"supplemental.csv: {exc}")
    url=os.environ.get("SUPPLEMENTAL_DATA_URL","").strip()
    if url:
        try:
            # Use URL secret, never print it or store it in the public JSON.
            r=requests.get(url,timeout=25);r.raise_for_status()
            frames.append(pd.read_csv(io.StringIO(r.text)))
        except Exception as exc: errors.append(f"supplemental remote: {type(exc).__name__}")
    if not frames: return None,errors
    df=pd.concat(frames,ignore_index=True)
    if "date" not in df.columns:
        errors.append("Supplemental CSV needs a 'date' column")
        return None,errors
    df=df[["date"]+[x for x in df.columns if x in EXTRA_COLUMNS]]
    df["date"]=pd.to_datetime(df["date"],errors="coerce").dt.normalize()
    df=df.dropna(subset=["date"]).drop_duplicates(subset=["date"],keep="last").set_index("date")
    for col in df.columns:df[col]=pd.to_numeric(df[col],errors="coerce")
    if "SPX_BREADTH200" in df:
        bad=~df["SPX_BREADTH200"].between(0,100) & df["SPX_BREADTH200"].notna()
        df.loc[bad,"SPX_BREADTH200"]=float("nan")
        if bad.any():errors.append("Invalid breadth percentage outside 0..100 omitted")
    return df,errors


def is_same_session_quality_regression(previous_snapshot: dict, candidate: dict) -> bool:
    """Protect an already verified, same-session snapshot from losing coverage."""
    # A previously published unverified snapshot may have a newer date but
    # no completed prices. Always permit a *verified* replacement, even when
    # the raw breadth feed happens to be less complete on the retry.
    prior_price = previous_snapshot.get("price_moves") or {}
    newer_price = candidate.get("price_moves") or {}
    if (prior_price.get("status") != "complete" or
            prior_price.get("session") != previous_snapshot.get("session")) and (
            newer_price.get("status") == "complete" and
            newer_price.get("session") == candidate.get("session")):
        return False
    if (previous_snapshot.get("session") != candidate.get("session") or
            previous_snapshot.get("model_version") != candidate.get("model_version")):
        return False
    older = previous_snapshot.get("markets", {})
    newer = candidate.get("markets", {})
    for market in ("sp500", "nasdaq100"):
        old_score = older.get(market, {}).get("score", {})
        new_score = newer.get(market, {}).get("score", {})
        if (isinstance(old_score.get("available"), (int, float)) and
                isinstance(new_score.get("available"), (int, float)) and
                new_score["available"] < old_score["available"]):
            return True
    return False


def is_finalized_snapshot(snapshot: dict) -> bool:
    """A verified complete 16-point EOD record is immutable on normal refreshes."""
    try:
        check_completed_snapshot(snapshot)
        if not all(snapshot["markets"][m]["score"].get("complete") is True and
                   snapshot["markets"][m]["score"].get("available") == 16 and
                   snapshot["markets"][m]["score"].get("missing") == 0
                   for m in ("sp500", "nasdaq100")):
            return False
        return True
    except (RuntimeError, TypeError, KeyError, ValueError):
        return False


def is_recovery_complete(snapshot: dict) -> bool:
    """Completeness for scheduling; score immutability is a separate rule."""
    return is_finalized_snapshot(snapshot) and all(
        snapshot.get("signals",{}).get(k,{}).get("state") in ("bull","bear","warn","wash","info")
        for k in SIGNAL_INPUTS)


def published_prior(previous: dict, fresh: dict):
    """Return exact previous published scores and available saved signal states."""
    day = fresh.get("price_moves", {}).get("previous_session")
    if not day or day >= fresh.get("session", ""):
        return None
    keys = ("bearish", "possible_max", "total", "available")
    if (previous.get("session") == day and previous.get("model_version") == fresh.get("model_version")
            and is_finalized_snapshot(previous)):
        return ({m: {k: previous["markets"][m]["score"][k] for k in keys}
                 for m in ("sp500", "nasdaq100")}, previous.get("signals", {}))
    if previous.get("model_version") != fresh.get("model_version"):
        return None
    rows = (previous.get("market_insights_history") or {}).get("entries", [])
    row = next((x for x in rows if x.get("session") == day), None)
    if not row:
        return None
    scores, signals = {}, {}
    for sym, market in (("spy","sp500"),("qqq","nasdaq100")):
        saved = row.get(sym, {})
        count, available, total = (saved.get(k) for k in ("score","available","total"))
        if not (type(count) is int and total == available == fresh["markets"][market]["score"]["total"] == 16 and 0 <= count <= total):
            return None
        scores[market] = dict(bearish=count,possible_max=count,total=total,available=available)
        signals.update((saved.get("metrics") or {}).get("signals") or {})
    return scores, signals


def use_published_prior(previous: dict, fresh: dict) -> None:
    """Compare against immutable prior publications, including same-day retries."""
    baseline = published_prior(previous, fresh)
    if baseline is None:
        return
    prior_scores, prior_signals = baseline
    day = fresh["price_moves"]["previous_session"]
    for market, before in prior_scores.items():
        daily = score_momentum_bounds(fresh["markets"][market]["score"], before)
        fresh["markets"][market]["momentum"].update(d1=daily["observed"], d1_range=[daily["min"],daily["max"]])
    fresh["published_comparison"] = {"session":day,"markets":prior_scores,"basis":"saved complete EOD publication"}
    order=fresh.get("order",{})
    expected = set(order.get("shared",[]) + order.get("sp500",[]) + order.get("nasdaq100",[]))
    if expected and expected.issubset(prior_signals) and all(isinstance(prior_signals[k],dict) for k in expected):
        prev_sigs = {k:SimpleNamespace(**v) for k,v in prior_signals.items() if isinstance(v,dict)}
        new_sigs = {k:SimpleNamespace(**v) for k,v in fresh.get("signals",{}).items() if isinstance(v,dict)}
        fresh["signal_changes"] = scored_signal_changes(prev_sigs,new_sigs,day,fresh["session"])


def use_saved_five_day(previous: dict, fresh: dict) -> None:
    """Prefer the exact five-session saved 16-point anchor, never a legacy score.
    Research history remains separate. Call only on a genuinely new session.
    """
    rows = fresh.get("history") or []
    if len(rows) < 6 or rows[-1].get("date") != fresh.get("session"):
        return
    anchor = rows[-6]
    saved = next((r for r in (previous.get("market_insights_history") or {}).get("entries", [])
                  if r.get("session") == anchor.get("date")), None)
    keys = ("sp", "nd")
    chosen = dict(anchor)
    basis = "reconstructed 16-point anchor; no comparable complete saved session"
    if saved and previous.get("model_version") == fresh.get("model_version"):
        comparable = all(type(saved.get(sym, {}).get("score")) is int
                         and saved[sym].get("total") == saved[sym].get("available") == 16
                         and 0 <= saved[sym]["score"] <= 16
                         for sym in ("spy", "qqq"))
        if comparable:
            basis = "saved complete 16-point EOD observation"
            for key, sym in zip(keys, ("spy", "qqq")):
                chosen.update({key:saved[sym]["score"], key+"_max":saved[sym]["score"], key+"_available":16})
    for market,key,trend in (("sp500","sp","spy_trend"),("nasdaq100","nd","qqq_trend")):
        m = fresh["markets"][market]
        old = dict(bearish=chosen[key],possible_max=chosen[key+"_max"],available=chosen[key+"_available"],total=16)
        bound = score_momentum_bounds(m["score"],old)
        m["momentum"].update(d5=bound["observed"],d5_range=[bound["min"],bound["max"]],
                             state=bound["state"],partial=not m["score"]["complete"] or old["available"]!=16)
        m["swing"] = swing_from_bounds(m["score"],old,m["confirmation"],fresh["signals"][trend]["state"])
    fresh["retry_five_day_basis"] = {"session":chosen["date"],"markets":{k:chosen[k] for k in ("sp","nd","sp_max","nd_max","sp_available","nd_available")},"basis":basis}


def protect_retry(previous: dict, candidate: dict):
    """Only accept additional inputs; never silently replace an observed signal or price."""
    if previous.get("session") != candidate.get("session") or previous.get("model_version") != candidate.get("model_version"):
        return candidate, None
    try:
        check_completed_snapshot(previous)
    except (RuntimeError,TypeError,KeyError,ValueError):
        return candidate, None
    if previous["price_moves"] != candidate["price_moves"]:
        return deepcopy(previous), "existing close comparison changed"
    for key, old in previous.get("signals",{}).items():
        if not isinstance(old,dict) or old.get("state") not in ("bull","bear","warn","wash","info"):
            continue
        new = candidate.get("signals",{}).get(key,{})
        if any(old.get(field) != new.get(field) for field in ("state","label","value")):
            return deepcopy(previous), "previously observed signal changed: "+key
    for market in ("sp500","nasdaq100"):
        old = previous["markets"][market]["confirmation"].get("components",{})
        new = candidate["markets"][market]["confirmation"].get("components",{})
        if any(v is not None and new.get(k) != v for k,v in old.items()):
            return deepcopy(previous), "previously observed confirmation changed: "+market
    if any(candidate["markets"][m]["score"]["available"] < previous["markets"][m]["score"]["available"] for m in ("sp500","nasdaq100")):
        return deepcopy(previous), "coverage regressed"
    if not any(candidate["markets"][m]["score"]["available"] > previous["markets"][m]["score"]["available"] for m in ("sp500","nasdaq100")):
        return deepcopy(previous), "no additional scored signals"
    # Freeze the original reconstructed five-session anchor for this publication.
    rows = previous.get("history",[])
    if len(rows) >= 6 and rows[-1].get("date") == previous["session"]:
        saved_anchor = previous.get("retry_five_day_basis") or {}
        anchor = ({"date":saved_anchor["session"],**saved_anchor["markets"]} if saved_anchor.get("session") and saved_anchor.get("markets") else rows[-6])
        for market,key,trend in (("sp500","sp","spy_trend"),("nasdaq100","nd","qqq_trend")):
            old_score = dict(bearish=anchor[key],possible_max=anchor[key+"_max"],available=anchor[key+"_available"],total=16)
            m = candidate["markets"][market]
            bound = score_momentum_bounds(m["score"],old_score)
            m["momentum"].update(d5=bound["observed"],d5_range=[bound["min"],bound["max"]],state=bound["state"],partial=not m["score"]["complete"] or old_score["available"]!=16)
            m["swing"] = swing_from_bounds(m["score"],old_score,m["confirmation"],candidate["signals"][trend]["state"])
        candidate["retry_five_day_basis"] = {"session":anchor["date"],"markets":{k:anchor[k] for k in ("sp","nd","sp_max","nd_max","sp_available","nd_available")},"basis":saved_anchor.get("basis") or "original reconstructed anchor, not a saved brokerage reading"}
        # The research history remains a separately reconstructed series; the
        # frozen display anchor is carried forward via retry_five_day_basis.
    return candidate,None


def can_repair_vxn(snapshot, day):
    """Allow the narrow repair only for a verified same-session, single-input gap."""
    try:
        check_completed_snapshot(snapshot,day)
        if not snapshot["markets"]["sp500"]["score"]["complete"]:
            return False
        sigs=snapshot["signals"]
        return (snapshot["model_version"]=="16-point-health-v2-macd-neutral-6-10"
                and snapshot["markets"]["nasdaq100"]["score"]["available"]==15
                and [k for k in SHARED+ND if sigs[k]["state"]=="na"]==["vxn"])
    except (RuntimeError,KeyError,TypeError,ValueError):
        return False


def repair_vxn_only(previous, series, day, provider):
    """Fill one verified dated index observation without refetching other inputs."""
    if not can_repair_vxn(previous,day) or not isinstance(series,pd.Series):
        return None
    stamp=pd.Timestamp(day)
    x=safe(series.get(stamp))
    if x is None or x<=0:
        return None
    result=deepcopy(previous)
    result["signals"]["vxn"]=volatility_signal("vxn",x,provider).json()
    sigs={k:SimpleNamespace(**v) for k,v in result["signals"].items() if isinstance(v,dict)}
    nd=result["markets"]["nasdaq100"]
    def prune(v):return {k:x for k,x in v.items() if k!="available_keys"}
    nd["score"]=prune(score_of(sigs,SHARED+ND))
    nd["legacy_15"]=prune(score_of(sigs,SHARED+[k for k in ND if k!="nd_macd"]))
    nd["legacy_14"]=prune(score_of_legacy14(sigs,SHARED+[k for k in ND if k not in ("nd_macd","nd_rsi14")]))
    rows=result.get("history",[])
    if len(rows)<6 or rows[-1].get("date")!=day.isoformat():
        return None
    anchor=rows[-6]
    prior_vol=safe(series.get(pd.Timestamp(anchor["date"])))
    c=nd["confirmation"]
    c["components"]["volatility"]=None if prior_vol is None or prior_vol<=0 else x<prior_vol
    c["confirmed"]=sum(v is True for v in c["components"].values())
    c["available"]=sum(v is not None for v in c["components"].values())
    # Reuse original five-session anchor and original observed signals.
    result,reason=protect_retry(previous,result)
    if reason:
        raise RuntimeError("VXN-only repair rejected: "+reason)
    use_published_prior(previous,result)
    # Never mix a new trading session into the last published row.
    result["history"][-1].update(nd=nd["score"]["bearish"],nd_available=nd["score"]["available"],nd_max=nd["score"]["possible_max"])
    session=day.isoformat()
    prior_day=previous["price_moves"]["previous_session"]
    before=safe(series.get(pd.Timestamp(prior_day)))
    result["sources"]["VXN"]={"provider":provider,"latest_session":session}
    result["source_audit"]["observations"]["VXN"]={"provider":provider,"requested_session":session,"observation_session":session,
        "previous_observation_session":prior_day if before is not None and before>0 else None,
        "latest_vendor_session":session,"status":"same_date_observation"}
    result["repair_metadata"]={"kind":"single_missing_vxn","session":session,"original_generated_at":previous["generated_at"],
        "source":provider,"research_note":"Archived research preserved; refreshed separately from daily collection."}
    result["generated_at"]=datetime.now(timezone.utc).isoformat()
    result["market_insights_history"]=merge_daily_archive(previous,result)
    check_completed_snapshot(result,day)
    if not is_finalized_snapshot(result):
        raise RuntimeError("VXN repair did not complete coverage")
    return result


def merge_missing_eod(previous, candidate, day):
    """Fill only independently dated missing inputs of a verified partial snapshot.
    A fresh provider build may revise unrelated bars; those revisions are not
    permission to change previously observed signals, prices or research.
    """
    try:
        check_completed_snapshot(previous, day)
        check_completed_snapshot(candidate, day)
    except (RuntimeError, TypeError, KeyError, ValueError):
        return None
    if previous.get("model_version") != candidate.get("model_version") or is_recovery_complete(previous):
        return None
    if previous["price_moves"] != candidate["price_moves"]:
        return None
    dependencies = SIGNAL_INPUTS
    result = deepcopy(previous)
    audit = candidate.get("source_audit", {}).get("observations", {})
    filled = []
    for key, deps in dependencies.items():
        before = previous.get("signals", {}).get(key, {})
        after = candidate.get("signals", {}).get(key, {})
        if before.get("state") != "na" or after.get("state") not in ("bull","bear","warn"):
            continue
        if not all(audit.get(dep, {}).get("observation_session") == day.isoformat()
                   and audit[dep].get("status") == "same_date_observation" for dep in deps):
            continue
        result["signals"][key] = deepcopy(after)
        filled.append(key)
        for dep in deps:
            if result["source_audit"]["observations"].get(dep,{}).get("observation_session") == day.isoformat():
                continue
            result["source_audit"]["observations"][dep] = deepcopy(audit[dep])
            if dep in candidate.get("sources", {}):
                result["sources"][dep] = deepcopy(candidate["sources"][dep])
    if not filled:
        return None
    scored_added=bool(set(filled).intersection(SHARED+SP+ND))
    sigs = {k:SimpleNamespace(**v) for k,v in result["signals"].items()}
    for market, keys, breadth_key, trend_key, prefix in (
        ("sp500",SP,"sp_breadth5d","spy_trend","sp"),
        ("nasdaq100",ND,"nd_breadth5d","qqq_trend","nd"),
    ):
        m = result["markets"][market]
        def prune(s): return {k:v for k,v in s.items() if k!="available_keys"}
        if set(filled).intersection(SHARED+keys):
            m["score"] = prune(score_of(sigs,SHARED+keys))
            macd = prefix+"_macd"; rsi=prefix+"_rsi14"
            m["legacy_15"] = prune(score_of(sigs,SHARED+[k for k in keys if k!=macd]))
            m["legacy_14"] = prune(score_of_legacy14(sigs,SHARED+[k for k in keys if k not in (macd,rsi)]))
        c = m["confirmation"]
        for component, related in CONFIRMATION_DEPENDENCIES[market].items():
            if c["components"].get(component) is None and any(k in filled for k in related):
                confirmed=candidate["markets"][market]["confirmation"]["components"].get(component)
                if isinstance(confirmed,bool): c["components"][component]=confirmed
        c["confirmed"]=sum(v is True for v in c["components"].values())
        c["available"]=sum(v is not None for v in c["components"].values())
        result["history"][-1].update({prefix:m["score"]["bearish"],prefix+"_available":m["score"]["available"],prefix+"_max":m["score"]["possible_max"]})
    if scored_added:
        result, reason=protect_retry(previous,result)
        if reason:
            print("::warning::Missing-input merge rejected: "+reason)
            return None
        use_published_prior(previous,result)
    else:
        # Only informational gaps were filled; keep finalized scores and momentum intact.
        anchor=result.get("retry_five_day_basis",{}).get("markets",{})
        for market,prefix,trend in (("sp500","sp","spy_trend"),("nasdaq100","nd","qqq_trend")):
            if prefix in anchor:
                before=dict(bearish=anchor[prefix],possible_max=anchor[prefix+"_max"],available=anchor[prefix+"_available"],total=16)
                m=result["markets"][market]
                m["swing"]=swing_from_bounds(m["score"],before,m["confirmation"],result["signals"][trend]["state"])
    result["repair_metadata"]={"kind":"missing_inputs_only","session":day.isoformat(),"filled_signals":filled,
        "original_generated_at":previous["generated_at"],"research_note":"Archived research preserved; refreshed separately from daily collection."}
    result["generated_at"]=datetime.now(timezone.utc).isoformat()
    result["warnings"]=[x for x in candidate.get("warnings",[]) if isinstance(x,str)]
    result['recovery_audit']=candidate.get('recovery_audit',{})
    result["market_insights_history"]=merge_daily_archive(previous,result,allow_info_enrichment=not scored_added)
    check_completed_snapshot(result,day)
    return result


def preserve_research(result, previous):
    """Freeze derived research; operational history is only the recent model window."""
    if previous.get("research_history") and previous.get("research_as_of"):
        result["research_history"]=deepcopy(previous["research_history"])
        result["research_as_of"]=previous["research_as_of"]
        for k in ("backtest","validation_20w","history_window_months"):
            result[k]=deepcopy(previous[k])
    else:
        baseline=json.loads((ROOT/"research"/"frozen_20261127.json").read_text())
        result["research_history"]=baseline["history"]
        result["research_as_of"]=baseline["as_of"]
        for k in ("backtest","validation_20w","history_window_months"):
            result[k]=baseline[k]
    result["research_refresh_policy"]="Archived study; refreshed separately, not by the daily market feed."
    result["history"]=result.get("history",[])[-15:]
    return result


def write_snapshot(result):
    temporary=OUT.with_name("latest.json.tmp")
    try:
        temporary.write_text(json.dumps(result,indent=2,allow_nan=False)+"\n",encoding="utf-8")
        temporary.replace(OUT)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    DATA.mkdir(parents=True,exist_ok=True)
    needed = expected_close()
    prior = json.loads(OUT.read_text(encoding='utf-8')) if OUT.exists() else {}
    if prior.get('session') and not prior.get('research_history'):
        # Metadata-only migration; preserve all observed current and saved EOD scores.
        prior=preserve_research(prior,prior)
        write_snapshot(prior)
    prior_day = prior.get('session')
    finalized = is_recovery_complete(prior)
    # No provider requests on holidays/weekends/pre-close if the latest saved
    # session is complete. Also skip ordinary same-session backup reruns.
    if finalized and (needed is None or prior_day >= needed.isoformat()):
        print(f'::notice::Finalized EOD session {prior_day} retained; no new completed session eligible.')
        return
    if needed is None:
        # Allow repair of incomplete scores OR incomplete prices only for the
        # most recent completed exchange session, never an intraday candle.
        try:
            prior_date = datetime.strptime(prior_day, '%Y-%m-%d').date()
            if not finalized and prior_date == most_recent_completed_session():
                needed = prior_date
                print(f'::notice::Repairing incomplete saved EOD session {needed}')
        except (ValueError, TypeError):
            pass
        if needed is None:
            print('::notice::No new regular completed session eligible; existing published snapshot retained.')
            return
    print(f'::notice::Verifying completed EOD session {needed}')
    if can_repair_vxn(prior,needed):
        official,providers,diagnostics=official_cboe(("VXN",),fresh=True)
        series=official.get("VXN",pd.Series(dtype=float))
        provider=providers.get("VXN","Cboe official historical CSV: VXN")
        if safe(series.get(pd.Timestamp(needed))) is None:
            recovered={"VXN":series}
            recovered_sources={}
            outcome=recover_vxn_close(recovered,recovered_sources,diagnostics,needed)
            print("::notice::VXN targeted retry: "+outcome)
            if "VXN" in recovered_sources:
                series=recovered["VXN"]
                provider=recovered_sources["VXN"]
        fixed=repair_vxn_only(prior,series,needed,provider)
        if fixed is None:
            print("::warning::VXN exact-date daily observation still unavailable; retaining original snapshot")
        else:
            write_snapshot(fixed)
            print("::notice::VXN-only repair complete; both markets 16/16; other observed signals and prices retained")
        return
    live_start=(pd.Timestamp(needed)-pd.DateOffset(months=14)).date().isoformat()
    live_end=(pd.Timestamp(needed)+pd.Timedelta(days=1)).date().isoformat()
    print(f'::notice::Daily-only input window {live_start} through {needed}; archived research is not rebuilt')
    prices,sources,errors=download_yahoo(start=live_start,end=live_end)
    # yfinance's historical batch request can lag a complete equity session.
    # Recheck missing SPY/QQQ closes individually before the strict EOD guard.
    # No single-symbol daily close => no update; preserve the prior snapshot.
    if needed is not None:
        recovery_status = {}
        refreshed = recover_raw(prices,sources,errors,needed,{k:SYMBOLS[k] for k in SYMBOLS if k not in CBOE},live_start)
        recovery_status["individual"]=refreshed
        for symbol, outcome in refreshed.items():
            print(f"::notice::EOD Yahoo equity close status: {symbol}: {outcome}")
        # If Yahoo's latest daily close is still missing, try a DIFFERENT
        # no-key public Nasdaq ETF-history feed. Require matching prior dates and prices
        # before accepting a verified bar. Never synthesize any EOD close.
        recovered = recover_public_etf_closes(prices, sources, errors, needed)
        for symbol, outcome in recovered.items():
            if outcome != "already current via primary feed":
                print(f"::notice::Nasdaq public daily {symbol}: {outcome}")
        recovery_status["nasdaq"]=recovered
        recovery_status["stooq"]=recover_etf_stooq(prices,sources,errors,needed)
        recovery_status["authorized"]=recover_authorized(prices,sources,errors,needed,SYMBOLS,ROOT)
        required_ts = pd.Timestamp(needed)
        missing = [symbol for symbol in ("SPY", "QQQ")
                   if symbol not in prices or required_ts not in prices[symbol].dropna().index]
        if missing:
            raise RuntimeError(
                f"EOD DATA NOT READY for {needed}: Yahoo and Nasdaq public history "
                f"lack verified completed daily closes for {', '.join(missing)}. "
                "Prior market snapshot preserved. See individual source notices above."
            )
    cboe,cb_sources,cb_err=official_cboe()
    errors+=cb_err
    # Prefer official Cboe indices; if official feed currently lags, use Yahoo for those missing sessions.
    for key,s in cboe.items():
        if key in prices:
            prices[key]=s.combine_first(prices[key]).sort_index()
            sources[key]=f"Cboe historical; Yahoo fallback on missing dates ({key})"
        else:
            prices[key]=s; sources[key]=cb_sources[key]
    # All three volatility series get an official no-cache retry and a same-symbol daily backup.
    target=pd.Timestamp(needed)
    missing_vol=[k for k in CBOE if target not in prices.get(k,pd.Series(dtype=float)).dropna().index]
    if missing_vol:
        retry,_,retry_errors=official_cboe(missing_vol,fresh=True)
        errors.extend(retry_errors)
        for key,series in retry.items():
            if target in series.index:
                cboe[key]=series
                prices[key]=series.combine_first(prices.get(key,pd.Series(dtype=float))).sort_index()
                sources[key]="Cboe official historical CSV: "+key+" (targeted retry)"
        recovery_status["volatility"]=recover_raw(prices,sources,errors,needed,{k:SYMBOLS[k] for k in missing_vol},live_start,max_seconds=60)
        recovery_status["authorized_volatility"]=recover_authorized(prices,sources,errors,needed,missing_vol,ROOT)
    extra,e_err=load_extra();errors+=e_err
    if not all(k in prices and len(prices[k])>200 for k in ("SPY","QQQ")):
        raise RuntimeError("SPY and QQQ daily histories are required; keeping prior snapshot")
    df=pd.concat(prices,axis=1).sort_index()
    # Crucial: use ONLY common SPY/QQQ equity sessions. Futures can have
    # separate Sunday bars; those must not count as extra daily lookback bars.
    df=df.loc[df["SPY"].notna() & df["QQQ"].notna()]
    # Score only through the eligible completed equity session. A future-dated
    # vendor bar must not leak into the lookback or today's signal classification.
    df=df.loc[df.index <= pd.Timestamp(needed)]
    # Optional constituent-derived breadth from current index membership and ETF
    # session-aligned historical closes. Estimate only; no official index feed.
    licensed_cols = set(extra.columns) if extra is not None else set()
    if os.environ.get("DISABLE_EXPERIMENTAL_BREADTH", "0") != "1":
        try:
            estimate, coverage, breadth_errors = derive_breadth(df.index,history_start=live_start,history_end=live_end)
            errors.extend(breadth_errors)
            # Preserve the actionable breadth failure cause in GitHub Actions.
            # Previously it was often lost among the first 8 generic warnings.
            for breadth_message in breadth_errors:
                if breadth_message.startswith(("Breadth ", "SP500:", "NDX100:", "Constituent membership")):
                    print("::notice::" + breadth_message[:240])
            if estimate is not None:
                # Licensed supplements, if present, always take precedence.
                if extra is None:
                    extra = estimate
                else:
                    extra = extra.combine_first(estimate)
                for source_col, index_name in (("SPX_BREADTH200", "SP500"),
                                                ("NDX_ADV", "NDX100"), ("NDX_DECL", "NDX100")):
                    if extra[source_col].notna().any():
                        # Existing authorized supplemental observations win over estimates.
                        has_authorized = (source_col in licensed_cols)
                        if has_authorized:
                            sources[source_col] = "User-provided supplemental breadth series (verify license)"
                        elif estimate[source_col].notna().any():
                            sources[source_col] = (f"EXPERIMENTAL constituent estimate; current Wikipedia membership; "
                                                   f"unofficial adjusted stock closes; {coverage.get(index_name, 0)}% coverage")
        except Exception as exc:
            errors.append(f"Estimated breadth not available: {type(exc).__name__}: {str(exc)[:120]}")
    # SPY session determines the website's EOD date; prevent a partial current-day candle.
    # Workflow scheduled after close; manual runs during market hours may include incomplete bars.
    if "COPPER" in df and len(df) >= 2:
        print(f"::notice::Copper aligned dates: {df.index[-2].date()}, {df.index[-1].date()}; daily change classification input: {df['COPPER'].iloc[-1] - df['COPPER'].iloc[-2]:.8g}")
    result=analyze(df,extra,sources,history_months=20,live_only=True)
    result=preserve_research(result,prior)
    # Workflow jobs can succeed even when the provider hasn't published today's
    # common completed SPY/QQQ daily bar. Never publish a regressed or stale
    # session as a fresh model update. Keep the prior JSON/history unchanged.
    previous_snapshot=json.loads(OUT.read_text(encoding='utf-8')) if OUT.exists() else {}
    check_snapshot_session(result['session'],previous_snapshot.get('session'))
    # Price verification precedes the quality comparison, saving, and archive.
    # This prevents a premature trading-day score from appearing as completed
    # while the close/summary remains unavailable.
    result["price_moves"] = build_price_moves(df, result["session"])
    check_completed_snapshot(result, needed)
    # A same-session rerun must not erase a verified result with fewer signals.
    # Exception: a formerly *unverified* snapshot may be repaired in place.
    if previous_snapshot.get("session") == result.get("session") and is_recovery_complete(previous_snapshot):
        print("::notice::Finalized same-session snapshot retained; provider revisions require review.")
        return
    # EOD MACD(12,26,9), now the 16th scored signal, with additional
    # display values derived from the same completed EOD close series.
    result["daily_macd"] = calculate_daily_macd(df, result["session"])
    check_completed_snapshot(result, needed)
    result["source_audit"] = build_source_audit(df, extra, prices, sources, cboe, result["session"])
    result["source_audit"]["early_equity_close"] = is_early_close(needed)
    result["recovery_audit"] = recovery_status
    print("::notice::Raw-input recovery: "+json.dumps(recovery_status,sort_keys=True))
    result["sources"]={k:{"provider":v,"latest_session":prices[k].dropna().index.max().strftime("%Y-%m-%d")}
                       for k,v in sources.items() if k in prices and not prices[k].dropna().empty}
    for key in ("SPX_BREADTH200", "NDX_ADV", "NDX_DECL"):
        if key in sources:
            last_date=(extra[key].dropna().index.max().strftime("%Y-%m-%d") if extra is not None and key in extra and not extra[key].dropna().empty else result["session"])
            result["sources"][key] = {"provider": sources[key], "latest_session": last_date}
    # GitHub workflow success does not guarantee vendors have published today's EOD bar.
    # This warning is informational, including on exchange holidays; never invent data.
    central_now = datetime.now(ZoneInfo("America/Chicago"))
    if central_now.weekday() < 5 and (central_now.hour, central_now.minute) >= (15, 15) and result["session"] < central_now.date().isoformat():
        message = (f"EOD provider lag / possible exchange holiday: latest priced session "
                   f"{result['session']} vs calendar date {central_now.date().isoformat()}. "
                   "A 4:20pm Central backup refresh is also scheduled on weekdays.")
        errors.insert(0, message)
        print("::warning::" + message)
    result["warnings"]=(errors[:12] + ["Constituent breadth, when shown, is an ESTIMATE using current membership and adjusted closes; NOT a licensed S&P/Nasdaq benchmark series.", "Unofficial price feeds can fail or change. Inspect N/A labels and actual session date.", "Backtest uses reconstructed daily data and current constituent membership; historical breadth estimates are NOT point-in-time and may be survivorship-biased.",
                 "Public redistribution or display of vendor price data may require permission. Dashboard displays derived states, not full raw histories."])
    # GitHub's existing workflow commits only docs/data/latest.json, so preserve
    # the append-only insight journal inside this file (no workflow edits needed).
    # Do not reconstruct earlier alerts from historical data.
    if previous_snapshot.get('session') == result.get('session') and not is_recovery_complete(previous_snapshot):
        merged = merge_missing_eod(previous_snapshot, result, needed)
        if merged is not None:
            write_snapshot(merged)
            print('::notice::Recovered missing signals only: '+', '.join(merged['repair_metadata']['filled_signals']))
            print('Coverage: SPY '+str(merged['markets']['sp500']['score']['available'])+'/16; QQQ '+str(merged['markets']['nasdaq100']['score']['available'])+'/16')
            return
    if is_same_session_quality_regression(previous_snapshot, result):
        print("::warning::Same-session coverage regression; preserving saved observations")
        return
    result, retry_reason = protect_retry(previous_snapshot, result)
    use_published_prior(previous_snapshot, result)
    if retry_reason:
        if result == previous_snapshot:
            print("::notice::Saved EOD retained: "+retry_reason)
            return
        # Correct comparison metadata only; retain all prior observations and archive.
        result["comparison_corrected_at"] = datetime.now(timezone.utc).isoformat()
        print("::notice::Prior-publication comparison corrected; original observations retained: "+retry_reason)
    else:
        if previous_snapshot.get("session") != result.get("session"):
            use_saved_five_day(previous_snapshot, result)
        result["market_insights_history"] = merge_daily_archive(previous_snapshot, result)
    check_completed_snapshot(result, needed)
    write_snapshot(result)
    print(f"Wrote {OUT}: {result['session']} | SP {result['markets']['sp500']['score']['available']}/{result['markets']['sp500']['score']['total']}, "
          f"ND {result['markets']['nasdaq100']['score']['available']}/{result['markets']['nasdaq100']['score']['total']}")
    for err in errors[:8]:print("WARNING:",err[:160])

if __name__=="__main__":
    try:main()
    except Exception as exc:
        print("Updater failed, preserving prior published data:",type(exc).__name__,str(exc)[:300],file=sys.stderr)
        sys.exit(1)
