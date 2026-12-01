# Per-input EOD recovery

The model's 16 scored points per market and three informational breadth signals are unchanged. Each missing raw input is retried separately. The primary source remains the existing provider; no proxy is introduced (UUP is not the Dollar Index).

| Input | Automated recovery |
|---|---|
| SPY QQQ RSP QQQE IWM SMH XLE XLP XLV XLU HYG IEF | Yahoo individual daily history/download, Nasdaq public daily history, Stooq same-symbol daily CSV if the overlapping price basis agrees |
| VIX VXN VIX3M | Cboe official historical CSV, cache-bypassing official refresh, Yahoo exact-index daily history/download |
| OIL COPPER USD TNX | Same-instrument Yahoo daily history/download; optional authorized exact-series supplement. No ETF proxy, different futures roll or Treasury fixing substitution |
| SPX_BREADTH200 NDX_ADV NDX_DECL | Existing authorized breadth supplement if configured; otherwise current-constituent adjusted histories, short-window batch retry, bounded individual stock history and Stooq compatible-basis retry; retain 95% minimum coverage |
| RSI MACD trend moving averages sector ratios relative strength confirmations | Recalculate from verified dated source histories; same-session merge only fills missing observations |

Stooq and Nasdaq public endpoints are best-effort, not licensed SLA feeds. Stooq may have different adjustment conventions and may refuse automated requests; reject unavailable or mismatched results. The alternate equity route demands five close overlaps with tight tolerance. This is a plausibility check, not proof of identical corporate-action methodology. Do not bypass access restrictions. No new paid service is enabled.

Optional `EXACT_EOD_DATA_URL` Actions secret or authorized local `inputs/exact_eod.csv` may supply columns date and any of the raw keys in SYMBOLS. It must provide the same instruments, units, close timing, futures roll and adjustment basis; at least three matching historical overlaps are required. Never commit secrets or restricted vendor data to the public repo. Existing SUPPLEMENTAL_DATA_URL accepts breadth columns. Neither optional feed is automatically configured by this change.

Finality and recovery completeness are distinct. Completed scores never silently change. Missing observations may be added with exact-session provenance, score bounds recomputed, and only the current archive entry enriched. Older publications and research outputs remain intact. The existing watchdog can request additional attempts if required. A failed provider remains explicitly unavailable; successful workflow execution is not a guarantee of full coverage.
