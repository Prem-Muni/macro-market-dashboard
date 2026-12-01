# Independent consolidated equity data backup (opt-in)
The current public dashboard's no-key feeds did not supply QQQE or 75 constituent histories on Nov 30. This adapter uses Alpaca's documented historical SIP daily-bar API, not the single-exchange IEX feed. Historical SIP requests can use a free account when the query end is at least 15 minutes old; account entitlements and usage permissions must be confirmed.

Before enabling on this PUBLIC GitHub Pages dashboard, obtain permission for public derived indicator display from the data provider. Do not assume a personal-data plan grants redistribution rights. No credentials or raw constituent histories should be committed. If permission is unavailable, use a properly licensed source or a private dashboard instead.

1. Create an appropriate Alpaca market-data account (paper credentials are sufficient for supported data access; no order functions are used).
2. In GitHub repository Settings > Secrets and variables > Actions, add secrets ALPACA_KEY_ID and ALPACA_SECRET_KEY. Never share these in chat.
3. Only after confirming public derived-data permission, add repository variable ALPACA_DERIVED_DATA_ALLOWED with value true.
4. The existing automatic recovery workflow then requests only missing ETF/constituent inputs, with exact-date and five-prior-close compatibility checks. Raw ETF history uses adjustment=raw, adjusted constituent history uses adjustment=all. No fallback to IEX or substitution of another instrument. If providers disagree, keep unavailable rather than fabricate. Coverage remains 95%.

No API account, entitlement, live data recovery or public display rights have been verified by this code change. Tests use synthetic responses, not the real provider. No new production refresh is triggered by this pull request.

References:
- https://docs.alpaca.markets/us/reference/stockbars
- https://docs.alpaca.markets/us/docs/market-data-faq
