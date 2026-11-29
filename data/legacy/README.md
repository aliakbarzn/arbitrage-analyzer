# Legacy recording — v1 (keep, do not append)

| File | What it is |
| --- | --- |
| `trxusdt_books_v1.csv` | 275,693 aligned snapshots of the TRXUSDT top of book on Nobitex and Wallex |
| `recorder_v1.log` | Recorder log for that run (reconnects, row counts, `skipped_down`) |
| `stderr_v1.txt` | Console capture of the first startup |

Produced by `legacy/record_books_v1.py`.

## Coverage

- 2026-11-26 11:47 → 2026-11-28 08:39 local time (41.9 h)
- One row every 0.5 s while both sockets were up; 1.83 rows/s effective
- Points per row: best bid/ask and the size at those two levels only

## Schema

```
ts_local_ms, symbol,
nobitex_bid, nobitex_bid_qty, nobitex_ask, nobitex_ask_qty, nobitex_book_ts, nobitex_age_ms,
wallex_bid, wallex_bid_qty, wallex_ask, wallex_ask_qty, wallex_book_ts, wallex_age_ms,
buy_nobitex_sell_wallex_net_pct,
buy_wallex_sell_nobitex_net_pct,
executable_qty, executable_notional_usdt
```

Net percent is after both taker fees **as assumed at the time** (Nobitex 0.13 %, Wallex 0.20 % = 0.33 % round trip). The Wallex rate was later corrected to 0.13 % (0.26 % round trip, confirmed on the venue's fee page 2026-11-29). Re-scored at 0.26 %, this file has 1,080 profitable rows, $4.42 of total theoretical profit, and still zero qualifying windows because top-of-book size never reached $500.

## What it showed

| Measure | Value |
| --- | --- |
| Gross spread before fees | p50 −0.089 %, p99 +0.19 %, max +0.47 % |
| Rows where gross spread beat the 0.33 % fee wall | 132 of 275,693 (0.048 %) |
| Best net after fees | +0.136 % |
| Executable notional in those rows | p50 $0, max $14, $104 total over 42 h |

Conclusion at the time: no executable edge, and the small positives were not a
staleness artifact — they also appear in the 131k rows where both books were
under 2 s old. But the measurement was too coarse to close the question:
0.5 s sampling cannot see sub-second windows, and top-of-book size cannot
answer “how many USDT could this trade move?”.

## Known limitations (why v2 exists)

1. **0.5 s sampling.** A window lasting 300 ms is caught only a fraction of the
   time. The tight p99 (+0.19 % gross) is consistent with a sampler that never
   lands inside a spike.
2. **Top of book only.** No depth, so no executable size at a real clip
   ($500–$2000), and no VWAP.
3. **`nobitex_book_ts` is not comparable to local time.** The Nobitex
   `lastUpdate` clock offset against local time ranged from −12.9 s to +20.4 s
   in this file, so latency cannot be computed from `book_ts − ts_local`.
   `wallex_book_ts` is the *local receive* time, not an exchange timestamp.
4. **Wallex book age is large by design** (mean 23.8 s, max 405 s): Wallex only
   pushes on change, so silence is not staleness. Do not filter rows on
   `wallex_age_ms` alone without accounting for that.
