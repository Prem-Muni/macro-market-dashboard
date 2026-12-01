# Lightweight daily operations

Daily EOD uses 14 calendar months of daily bars instead of 34, retaining ample warm-up for 200-day averages, RSI, MACD and recent breadth comparisons. The input request explicitly ends after the target completed session. The engine evaluates only recent signal dates for operational use, not the 20-month and 20-week historical studies. No scoring thresholds or breadth coverage requirements change.

The last complete reconstructed study (November 27, 2026, 421 complete paired scores) is frozen in research/frozen_20261127.json. Monday's incomplete reconstruction must not replace it. The saved daily EOD archive remains append-only and separate. The daily JSON carries the frozen research with an explicit as-of date; subsequent refreshes retain it. Research may be regenerated separately when requested using the existing research engine's default full-history mode. No live raw-price cache is committed to the public repository.

This reduces the requested historical date span by about 59%, not the number of constituent symbols; it is not a guaranteed provider outage cure. Persistent incremental caching is a possible subsequent optimization, subject to provider storage and display permissions. No paid service is configured. Missing exact-date inputs remain unavailable and existing recovery mechanisms still apply.
