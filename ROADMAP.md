# Nobitex–Wallex arbitrage

**Current step: 3 — capture detector (read-only harness built and run; one-shot live trade pending keys)**

Update this line when a step finishes. Do not skip ahead. Live orders are step 6, and only if step 2 says the edge is real.

## Goal

1. Decide, from recorded market data, whether the price gap between Nobitex and Wallex is large enough, frequent enough, and long enough to cover fees and still leave a profit.
2. If that decision is yes, build a detector that buys on the cheaper exchange and sells on the more expensive one.

## Are we starting the right way?

Yes. Measure the market before writing any order logic.

Three corrections to the first sketch:

1. Record the **order book**, not the last traded price. A last-trade gap can exist when nobody is offering a price you can actually hit. The tradeable prices are the best ask (what you pay to buy) and the best bid (what you receive to sell), plus the size sitting at those prices.
2. Write **one aligned row** for both exchanges at the same local time. Two separate price logs are hard to compare, because the rows will not line up.
3. Judge the gap **after both trading fees**. A raw price difference of 0.2% is a loss if the round trip costs about 0.26%.

WebSockets are the right feed. Both exchanges publish live books over Centrifugo sockets, and both only push a book when it changes, so the recorder must seed each book with a REST snapshot and then apply socket updates. A CSV file is enough for this study. Keep the raw files; the go / no-go numbers in step 2 are computed from them.

## What “profit” means here

There are two different trades. Only the first one is fast enough to automate in this project.

**Inventory trade (this project).** You already hold toman on the exchange where you buy, and you already hold the coin on the exchange where you sell. Both orders go out together. Nothing has to move between exchanges for the trade itself. Later, balances drift and you rebalance by hand or with a separate transfer.

**Transfer trade (out of scope for v1).** Buy on one exchange, withdraw the coin, wait for the network, then sell on the other. The gap is usually gone before the coin arrives, and withdrawal fees eat what is left. Do not build this.

For an inventory trade the executable gap, in quote currency (toman), is:

```
buy on A, sell on B
net = best_bid_B * (1 - fee_B) - best_ask_A * (1 + fee_A)
```

Profit exists only when `net > 0` for a size both books can fill. Use taker fees on both legs: a cross-venue arbitrage has to execute now, so both orders cross the spread.

**Maker vs taker — one per fill, never both.** The rate depends on how your order met the book. *Taker*: your order crossed the spread and filled immediately against a resting order. *Maker*: your order rested on the book and someone else filled it. A single fill is one or the other. The only case where both appear on one order is a partial cross where the remainder later rests — each part pays its own rate. So "0.10% maker + 0.13% taker = 0.23%" only applies if one leg rests; a fast arb is taker + taker.

Confirmed 2026-11-29 from the venues' public fee pages (screenshots supplied by the operator), base tier, USDT market, under 500k USDT of 30-day volume:

| Exchange | Maker | Taker | Higher tiers |
| --- | --- | --- | --- |
| Nobitex | 0.10% | 0.13% | taker 0.12 → 0.11 → 0.10 → 0.10 → 0.095 → 0.09 as 30-day volume rises |
| Wallex (level 1) | 0.10% | 0.13% | level 2 (>500k USDT/30d): maker 0.05%, taker 0.08% |

**Round trip, both legs taker: 0.26%.** One maker + one taker: 0.23%. Both maker: 0.20%. The lowest taker-taker pair on the published tables is 0.09% + 0.09% = **0.18%**, at the top volume tier.

Correction, same date: earlier drafts used Wallex taker **0.20%**, giving a 0.33% round trip. That figure came from a Wallex API documentation example, not the fee page, and it is wrong for this tier. Recordings made before 2026-11-29 were scored at 0.33%; because the CSVs store depth, they can be re-scored at 0.26% offline (`--wallex-fee` now defaults to 0.0013).

Re-scored at 0.26%: BTCUSDT (139.8 min, 45,430 rows) has 15 profitable rows, best $0.03 per moment, $0.52 total on a median $88 of size, **zero qualifying windows** in that segment (the full 4 h 25 m sample is scored under step 2); TRXUSDT v1 (41.9 h) has 1,080 profitable rows, $4.42 total, **zero windows** because top-of-book size never reached $500. At the 0.18% top tier BTCUSDT still yields zero windows. **The binding constraint is size, not spread.**

Also from the same fee page: Wallex level 1 has a daily coin-withdrawal cap of 20,000 USDT. Rebalancing, not trading, is what that cap constrains.

## Market

First pair: **TRX/USDT**. Both list it (`TRXUSDT`). Checked 2026-11-26: Nobitex order book returned, Wallex market `TRXUSDT` exists and `isZeroFee` is false.

Second pair: **BTC/USDT** (`BTCUSDT`), recorded side by side from 2026-11-29 so step 2 compares two markets instead of betting on one. Checked 2026-11-29: Nobitex `BTCUSDT` returns the book (24 levels a side, ~18 pushes per 12 s); Wallex lists `BTCUSDT` (`isZeroFee` false, `minNotional` 1) and its depth channels push 50 levels a side. Wallex `/v1/markets` exposes no per-symbol maker/taker rate for either pair, so the planning fees below apply to both.

Recording both costs about 9 GB for two weeks: BTCUSDT runs ~6 rows/s at ~990 B/row (~550 MB/day), TRXUSDT ~1 row/s at ~810 B/row (~70 MB/day). `--levels 5` roughly halves the row size.

Operational note, 2026-11-29: Wallex was intermittent from this machine (REST timed out on roughly one call in three; sockets occasionally connected but pushed nothing for 10 s). The recorder reconnects with backoff, re-seeds from REST, and counts `skipped_down`; a gap in a file is missing data, not a quiet market. Watch that counter before drawing conclusions from a thin day.

## Fees for a TRX/USDT spot order

Website spot orders and API spot orders use the same maker/taker rate. There is no separate API commission. Instant (OTC) buy on Wallex is a different product: fee 0%, price is not the order book. Do not use it here.

Assume taker on both legs until a fill proves otherwise.

| Exchange | Maker | Taker | Notes |
| --- | --- | --- | --- |
| Nobitex `TRXUSDT` | 0.10% | 0.13% | Base tier, 30-day volume under 100M toman. [pricing](https://nobitex.ir/pricing/). The fill’s `fee` field is the amount charged. |
| Wallex `TRXUSDT` | 0.10% | 0.13% | Base tier (level 1), confirmed 2026-11-29 on [wallex.ir/commission](https://wallex.ir/commission). Level 2 (>500k USDT/30d): 0.05% / 0.08%. `GET /v1/account/fee` (header `X-API-Key`) reports your own row. |

Planning round trip at these taker rates: **0.26%**. The earlier 0.33% came from a Wallex API-example rate of 0.20% and is superseded. Replace the numbers with the account response before the go/no-go.

Public market data needs no API key. Nobitex documents that REST calls should come from an Iranian IP.

Feeds:

- Nobitex socket: `wss://ws.nobitex.ir/connection/websocket`, channel `public:orderbook-TRXUSDT`. Seed first with `GET https://apiv2.nobitex.ir/v3/orderbook/TRXUSDT`. The socket does not send a snapshot on subscribe. Docs: [order book channel](https://apidocs.nobitex.ir/websocket/websocket-orderbook-channel).
- Wallex socket: `wss://api.wallex.ir/connection/websocket` (no trailing slash). Channels `orderbook:{SYMBOL}@buyDepth` and `orderbook:{SYMBOL}@sellDepth`. Each message is a full snapshot, not a delta. Subscribe does not send the current book; seed from their REST order book if the first socket message is slow. The socket closes after 30 minutes, so the recorder must reconnect and resubscribe. Docs: [sockets](https://developers.wallex.ir/docs/socket-intro).

## Roadmap

### Step 0 — Plan

- [x] Write this file and agree the first experiment is a recorder, not a trader.

### Step 1 — Feasibility recorder

Build a small Python script. No API keys. No orders.

#### v1 (done, 42 h) — kept as legacy, do not append

- [x] Connect to both sockets, seed both books from REST, reconnect on drop. Script: `legacy/record_books_v1.py`.
- [x] Track best bid, best ask, and size at those levels for `TRXUSDT` on both exchanges.
- [x] Every 0.5 s, while both sockets are up, append one aligned row to `data/legacy/trxusdt_books_v1.csv`.
- [x] Store the age of each book (time since that side last changed). Skip a row only when a socket is down or a side has never arrived. `recorder_v1.log` counts skipped rows and disconnects.
- [x] Log disconnects. A gap in the file is missing data, not a zero spread.
- [x] Ran 2026-11-26 11:47 → 2026-11-28 08:39 local (41.9 h, 275,693 rows, 1.83 rows/s).

Schema and findings: `data/legacy/README.md`. In one line: the two venues sat within ±0.2 % gross of each other, only 0.048 % of samples cleared the fee wall, the best net was +0.136 %, and the notional available at those moments was under $14. (Those figures were scored at the superseded 0.33 % round trip; at the confirmed 0.26 % it is 1,080 profitable rows and $4.42 total, still with zero qualifying windows — see the fee section above.)

#### v2 (ready) — event-driven, depth-aware

v1 could not answer the two questions step 2 asks: a 0.5 s sample cannot see a sub-second window, and a top-of-book row cannot say how many USDT a trade could actually move. v2 fixes both. Same market, same fees, clean new file set.

- [x] Write a row on every book change instead of on a 0.5 s timer. Writes are coalesced to at most 50/s (`--min-interval-ms 20`); a coalesced row is still a full snapshot of both books, so only intermediate states are lost.
- [x] Store the top 10 levels per side per venue (`--levels`), not just the best. Cost measured 2026-11-29: ~810 B/row for TRXUSDT (~70 MB/day at ~1 row/s) and ~990 B/row for BTCUSDT (~550 MB/day at ~6 rows/s).
- [x] Compute profitability by walking both books `--levels` deep, not from the best bid/ask pair alone.
- [x] Add a 5 s idle heartbeat (`--heartbeat`) so a quiet market still produces a regular series.
- [x] Rotate to one CSV per UTC day under `data/v2/`, so a bad day can be dropped alone and no single file grows unbounded.
- [x] Keep `nobitex_lastupdate` raw and compute ages only from local receive times. v1 mixed these clocks; the Nobitex `lastUpdate` offset ranged from −12.9 s to +20.4 s.
- [x] Verify at runtime that Wallex depth channels are full snapshots, not deltas: every observed push was whole-book (31–32 bid levels, 50 ask levels), and the recorder warns if a channel ever collapses to ≤2 levels.
- [x] Validate the output: every derived column recomputes exactly from the stored depth of the same row.
- [x] One directory per symbol (`data/v2/<SYMBOL>/`) so TRXUSDT and BTCUSDT record at the same time without sharing a log file. Verified 2026-11-29 with both processes running side by side.
- [x] Fail fast on a wrong market name: an HTTP 400/404/422 from either venue's REST seed stops the run with a hint to use the venue's exact symbol, and a run that writes no row within `--no-data-timeout` (120 s) exits non-zero instead of idling on an empty file.
- [ ] Run `TRXUSDT` and `BTCUSDT` in parallel for 2–4 weeks, including at least one volatility event. Prefer a period with a large BTC move or a USD/IRT rate jump; those are when venue gaps usually open. BTC move matters most now that BTCUSDT is one of the candidates.
  - 2026-11-28/29: TRXUSDT v2 recorded 24.55 h (180,492 rows, 10 levels); BTCUSDT files are not in the workspace. The full 2–4 week run is still pending.

Columns (`data/v2/<SYMBOL>/<SYMBOL>_books_<YYYY-MM-DD>.csv`):

```
ts_local_ms, symbol, trigger,
nobitex_age_ms, nobitex_recv_ms, nobitex_lastupdate,
wallex_age_ms, wallex_recv_ms,
nobitex_levels, wallex_levels,
nobitex_bids, nobitex_asks, wallex_bids, wallex_asks,
net_pct_nobitex_to_wallex, net_pct_wallex_to_nobitex,
best_dir, best_qty, best_notional_usdt,
profitable_qty, profitable_notional_usdt, profit_usdt_max,
net_pct_clip_100, net_pct_clip_500, net_pct_clip_2000,
crossed
```

- `trigger` is what caused the row: `nobitex`, `wallex_bid`, `wallex_ask`, or `heartbeat`.
- Depth columns encode levels as `price:qty;price:qty;…`, best first.
- `net_pct_*` are after both taker fees. `profit_usdt_max` is the USDT that clears fees across the matched depth; `profitable_notional_usdt` is the buy-side notional that carried it.
- `best_qty` is the smaller of the size at the buy ask and the size at the sell bid — the clip that fills entirely at the two best prices.
- A blank `net_pct_clip_*` means the recorded depth cannot fill that clip. It does not mean the clip is unprofitable — raise `--levels` to widen the answerable range. Observed in a 60 s sample (2026-11-28): `net_pct_clip_2000` was blank in 46 of 58 rows because Wallex bid depth inside 10 levels could not absorb $2,000. That is market structure, not a bug.
- Ages are local receive ages. Wallex only pushes on change, so a large `wallex_age_ms` is silence, not necessarily a stale price. Filter on `crossed` and missing sides, never on age alone.

Run:

```
python record_books.py                     # TRXUSDT -> data/v2/TRXUSDT/
python record_books.py --symbol BTCUSDT    # BTCUSDT -> data/v2/BTCUSDT/
python record_books.py --duration 30       # smoke test
start_all_recorders.cmd                    # Windows: both symbols, detached
start_recorder.cmd BTCUSDT                 # Windows: one symbol
```

Config worth knowing before the run: `--symbol`, `--levels`, `--heartbeat`, `--min-interval-ms`, `--nobitex-fee`, `--wallex-fee`, `--clip`, `--out-dir`. New recordings in `data/v2/` are git-ignored on purpose (~600 MB/day for both symbols); archive them outside the repo.

### Step 2 — Go / no-go ← current

Read the CSV. Answer these before any trading code:

- [ ] How often is the net gap positive, in each direction, after the fee table above?
- [ ] What is the median and the 95th percentile of that net gap when it is positive?
- [ ] How long does a positive gap last (1 second, 10 seconds, a minute)?
- [ ] On a positive gap, what toman size is actually sitting on both books? A 2% gap on 50,000 toman is not a business.
- [ ] How often was one book stale? Stale rows do not count as opportunities.
- [ ] Write the decision at the bottom of this file: **go**, **no-go**, or **go only for market X above size Y**.

A "go" bar for a first bot: windows as defined below, frequent enough and large enough that fees and the occasional failed leg do not wipe the month. Size is no longer a gate (2026-11-29), but it still decides the business case: record the median profit per window and the implied daily total, and treat a daily total that cannot cover one unwound leg as a no-go regardless of how many windows appear.

#### Decision rule (2026-11-28; symbol comparison 2026-11-29; size floor removed 2026-11-29 at the operator's direction)

Written so the data cannot be read backwards into whatever answer is convenient. The one deliberate amendment is item 1 below, dated in the decision log: the achievable profit is the operative figure, so the $500 size floor was dropped and the profit threshold set to $0.05.

Apply identically and separately to each recorded pair (`TRXUSDT`, `BTCUSDT`), from its own `data/v2/<SYMBOL>/` directory:

1. A **window** is a run of rows where `net_pct_*` ≥ +0.10 % in one direction and `profit_usdt_max` ≥ **$0.05**. No minimum notional: size is an input to profit, not a gate of its own.
2. Count windows per day, the median duration of each window, and the median profit per window.
3. **A pair qualifies** only with both: at least **3 windows per day**, and a median duration of at least **2 seconds** (enough time to send two orders). Median profit per window is reported, not gated beyond the $0.05 in item 1.
4. **Pick one market.** If both pairs qualify, keep the one with more qualifying windows per day, tie-broken by the larger daily total of one-execution-per-window profit. Do not run two symbols because both are merely close.
5. **No-go for both** if two full weeks of v2 data — including at least one day with a ≥3 % BTC move — leave neither pair qualifying. Then retire cross-venue USDT pairs and move the recorder to the **IRT triangular route** (`TRXIRT` / `USDTIRT`), which is the next candidate and a different question.
6. Do not adjust the thresholds in 1–4 again after seeing the data without a dated entry in the decision log. The 2026-11-29 amendment is such an entry.

**Interim evidence, BTCUSDT, 2026-11-29, 4 h 25 m (82,571 rows), scored at 0.26 %:** 3 windows, ~16/day extrapolated, median duration 8.3 s, median profit per window $0.29, best window $0.88 on $404 of size, best-level net +0.417 %. Total if one trade is executed per window at its best instant: **$1.40 in 4.4 h ≈ $8/day**. All three windows pointed the same way (buy Wallex, sell Nobitex), which drains BTC on Nobitex and USDT on Wallex.

**TRXUSDT v1 (41.9 h, top of book only), same scoring:** 0 windows — its best single moment was $0.03, below the $0.05 threshold. v1 stored no depth, so this cannot settle TRX; only a v2 TRX recording can.

**TRXUSDT v2, 2026-11-28/29 (24.55 h, 180,492 rows, 10 levels), re-scored at 0.26 %.** The running recorder still logged Wallex at 0.20 % (`fees=...wallex:0.002`), so the CSV's `net_pct_*` and `profit_usdt_max` columns are 0.33 %-scored; the figures below are recomputed from the stored ladders at 0.13 % + 0.13 %.

- 39 windows, all `nobitex->wallex`; ~38/day (6 in the first 8.7 h, 33 in the last 15.8 h).
- Median duration **1.12 s**, median profit **$0.283**, median size **$54**, largest **$419**. One execution per window at its best instant: **$25.54** (~$25/day).
- Passes `≥3 windows/day`; **fails `median duration ≥2 s`**. TRXUSDT therefore does **not** qualify under the current rule.
- Eight windows ≥$1 carry $17.04 (67 %); their median duration is 4.68 s. The 1.12 s median is dragged down by sub-second, $0.05–$0.50 dust.
- The dominant event is 13:52–13:58 on 2026-11-29: five windows, $11.59. Buy Nobitex ~0.2991–0.2992 → sell Wallex **0.30384–0.32**, 145–357 TRX, net +1.29 % to +6.70 %, durations 0.1–55 s. The outlier bids appear in fresh Wallex pushes (age 21–35 ms) and are real resting orders, not merge artifacts. The 0.32 / +6.70 % one lasted ~0.1 s and is not realistically capturable.
- The edge is a **single detached Wallex bid** far above the rest of Wallex's own ladder, not a broad cross-venue spread. Wallex's mid sat a median +0.94 % above Nobitex's mid, but its spread is wide, so the executable gap is usually negative.
- Three `crossed=1` windows ($2.13) are feed races or stale books (26–35 s old) and are excluded; fresh, non-crossed windows total **$14.75 over 21 windows**.
- Always `nobitex->wallex`: the trade drains TRX on Wallex and USDT on Nobitex. Reversing the direction would drain the other way; rebalancing is separate.
- Caveat: 24.55 h is not the two weeks step 2 requires, and BTCUSDT raw data is not in the workspace, so its interim numbers above cannot be re-verified until it is recorded again.

Already answered from v1, so they are not reopened: how often the raw gap is positive (rare), its median when positive (negative after fees), and whether one book being stale manufactures the small positives (it does not — they persist in rows where both books were under 2 s old). What v1 could not answer, and v2 is for: sub-second duration, real fillable size, and whether volatility events open wider gaps.

### Latency budget and VPS (open, 2026-11-30)

Three clocks matter: feed age at decision, order-ack RTT per venue, and cancel/hedge RTT. Our compute is microseconds; network and exchange queues dominate.

- Feed age is local receive age and is not the same as exchange staleness: Wallex only pushes on change, so a silent book is normal. `crossed` and missing sides are the hard filters.
- Wallex from this machine is intermittent: REST timed out roughly 1 in 3 calls and sockets sometimes went ~10 s without a push. That is a reliability problem as much as a latency one.
- Nobitex documents that REST calls should originate from an Iranian IP.
- Before buying anything: measure p50/p95/p99 TCP/HTTP RTT to `apiv2.nobitex.ir:443` and `api.wallex.ir:443`, WebSocket inter-arrival and reconnect counts, and (once keys exist) order-ack RTT — from home and from a trial Iranian VPS, for 24–48 h. A VPS helps jitter, uptime and order RTT; it cannot fix exchange-side push gaps. Do not target the 0.1 s flashes; the 8–57 s dislocation windows are the realistic target.

### Step 3 — Paper detector

Still no orders.

- [ ] A long-running process that prints or logs a signal when the step 2 rule is true: which leg to buy, which to sell, price, size, net percent, book age.
- [ ] Compare a day of signals with the CSV rules. The detector and the offline script must agree.
- [x] Capture-test harness (read-only, no keys), `capture_test.py`: for each signal, sample both books at T0 and T+100/250/500/1000/2000 ms and record whether the target levels survive, plus the *sequential* outcome (sell assumed filled at T0, buy priced at whatever the buy venue asks at T+h). Run it with `python capture_test.py --duration 600`.
  - First run, 2026-11-30 15:19–15:29 (TRXUSDT, rule thresholds): 36 signals from **one persistent window** — Wallex bid **0.30205 × 13 TRX** against a Nobitex ask of ~0.2985, net **+0.93 %**, size 8.4–13 TRX ($2.5–3.9), profit **$0.08–0.12**. Wallex's age stayed 0.4–1.6 s, so the book was live.
  - Survival: sell level present 100 % at every horizon ≤1 s (97 % at 2 s); **both** levels intact 100 / 97 / 94 / 86 / 64 / 58 % at 0/100/250/500/1000/2000 ms; sequential profit stayed ≥$0.05 in **100 %** of samples at every horizon, median sequential net +0.924 %.
  - Conclusion from this sample: a ~400 ms sequential execution would very likely have caught it. The outlier does **not** vanish in 100 ms, contrary to the earlier guess; what decays is the *buy* level's price, and the 0.9 % gap absorbed that decay.
  - Single-price execution caps size at the top level: 13 TRX ≈ $3.9. Capturing the next Wallex level (0.300 × 14) would need a second sell order — see the one-shot design.
  - Caveat: one window, ~7 minutes. The 24.5 h histogram, not this sample, is what estimates frequency.
- [x] Paper executor (`one_shot_trader.py --paper`, 2026-12-01): live books, simulated fills against the real touch, same limit/cancel/reconcile/hedge state machine, one JSONL trace per signal. Exercising it found and fixed three bugs (decision log).
- [x] One-shot mode implemented in `one_shot_trader.py`: dry (default, no keys), paper (live books, simulated fills), live (one attempt, keys required), and `--selftest`. Each run also records a **book tape** (`data/oneshot/<run_id>/books.csv`, phases `pre`/`signal`/`trade`/`post`) alongside `trace.jsonl` and `summary.json`, so the window around the trade can be analysed afterwards with the same columns as the recorder.

### Step 4 — Execution design, on paper

- [x] Inventory and order rules. Kept in the private `arbitrage-bot` repo (see “Execution design”).
- [x] Order-type capability check (2026-11-30): neither venue supports IOC/FOK; the design is limit + timed cancel + reconcile. Written up in the private repo.
- [ ] Maximum imbalance before the bot refuses a trade and asks for a rebalance.
- [ ] Hard limits still open: max order size, max orders per hour, daily loss stop, kill switch.
- [ ] Keys: trade permission only. Withdrawal permission stays off. Keys live outside the repo.

## Execution design

The order rules, the order-API capability table and the one-shot execution
design moved to the **private** `arbitrage-bot` repo (2026-11-30). Kept out of
this public file on purpose: the strategy and order handling are not part of the
market-data publication.

This public repo keeps the recorder, the recorded books, the analysis and the
go/no-go record. The one-shot implementation (`one_shot_trader.py`) is still
here because it holds no keys and no private edge; it moves to the private repo
as soon as it does.

### Step 5 — Read-only account check

- [ ] Create API keys on both exchanges with the minimum permission needed for balances and open orders.
- [ ] Read balances and fee tier. Replace the planning fees in this file with the account’s real maker/taker rates. (Public pages confirmed the base tier on 2026-11-29; the account-level `GET /v1/account/fee` is still pending.)
- [ ] Place no orders in this step.

### Step 6 — Live execution, capped

Only after step 2 is “go” and step 3 matches the data.

- [ ] Send both legs as limit orders at the recorded bid/ask, never as unbounded market orders, at the minimum size the exchanges allow.
- [ ] One-shot minimum-size test after the capture run (done 2026-11-30): **sequential** legs — sell first on the anomalous venue, buy sized to the confirmed fill — cancel unfilled remainders at the deadline, hedge any filled residual, full JSONL trace. Script: `one_shot_trader.py --live`.
- [ ] Run a handful of trades by hand-watching the log. Confirm fills, fees, and balances match the signal.
- [ ] Only then raise the size cap toward the band chosen in step 2.

### Step 7 — Operate

- [ ] Persist every signal, order, fill, and reject.
- [ ] Alert on disconnect, stale book, one-leg fill, or daily loss stop.
- [ ] Rebalance inventory when one side runs out of toman or coin. Rebalance is a separate decision, not part of the fast trade.

## Rules that do not change

- No order code until step 2 has a written decision in this file.
- No withdrawal permission on any API key.
- No secrets in the repository, in CSV files, or in logs.
- A disconnected or stale book is “do nothing,” not “use the last price.”
- A placement acknowledgement is not a fill. Only confirmed `matchedAmount` (Nobitex) / `executedQty` (Wallex) decides the hedge.
- The fee table is an input. Changing it to manufacture a profit is not a result.

## Decision log

| Date | Step | Decision |
| --- | --- | --- |
| 2026-11-26 | 0 | Plan accepted. Next work is the public-data recorder for TRXUSDT. |
| 2026-11-26 | 4 | Execution rules agreed: 0.10% net and 1 USDT minimum, limit orders at the measured prices, complete a missed leg unless undoing it is cheaper. |
| 2026-11-28 | 1 | v1 run analysed (41.9 h): 0.048 % of samples clear fees, best net +0.136 %, <$14 fillable. Not a go, but not a closed question — v1 could not see sub-second windows or depth. v1 frozen as legacy, new file set under `data/v2/`. |
| 2026-11-28 | 1 | Recorder v2: event-driven writes, 10 levels per side, depth-aware profit, daily UTC files, receive-time ages only. Go/no-go thresholds in step 2 fixed before the run. |
| 2026-11-29 | 1 | Add BTCUSDT as a second candidate, recorded in parallel with TRXUSDT into per-symbol directories. Step 2 rule extended to a two-market comparison before any real v2 data existed. |
| 2026-11-29 | 1 | Fees confirmed from the venues' public pages: both are 0.10% maker / 0.13% taker at base tier on USDT markets. Two-leg taker round trip is **0.26%**, superseding the 0.33% built on a Wallex API-example rate. Re-scored data: still zero qualifying windows (BTCUSDT and TRXUSDT); the binding constraint is now size, not spread. |
| 2026-11-29 | 2 | At the operator's direction the $500 size floor is removed from the window definition (profit is the operative figure, size is an input to it) and the profit threshold becomes **$0.05**. Under this rule BTCUSDT qualifies on 4.4 h of data: ~16 windows/day, median 8.3 s, median $0.29 per window, ≈$8/day at perfect execution. The live-execution floor stays at 1 USDT until one-leg-fill losses are quantified. |
| 2026-11-29 | 2 | TRXUSDT v2, 24.55 h, re-scored at 0.26 %: 39 windows, all `nobitex->wallex`; ~38/day, median 1.12 s, median $0.283, $25.54 total (~$25/day at perfect capture). Passes ≥3/day, fails the ≥2 s median-duration gate. Eight ≥$1 windows are 67 % of the money; the 13:52–13:58 Wallex bid dislocation is $11.59 of the total. The edge is a single detached Wallex bid, not a broad spread. The run's CSV columns were 0.33 %-scored; figures were re-scored from the ladders. |
| 2026-11-30 | 4 | Order API check: neither Nobitex nor Wallex supports IOC/FOK. Execution design changes to limit at the measured touch + timed cancel + status reconcile. A placement ack is not a fill; a cancelled order may be partially filled; hedge the filled amount. No step-2 threshold changed. |
| 2026-11-30 | 3 | Operator direction for the capture test: set aside the 3-windows/day gate and treat 1 s as the working execution budget. The formal qualification rule is unchanged until a dated amendment. Order of work: read-only latency/survival harness → paper executor → one minimum-size live round trip. The 1 USDT live execution floor still applies; testing sub-$1 windows needs its own dated entry. |
| 2026-11-30 | 4 | Latency plan: measure RTT, WebSocket gaps and reconnect counts from home and a trial Iranian VPS for 24–48 h before buying anything; Nobitex expects an Iranian IP. A VPS addresses jitter, uptime and order RTT, not exchange-side push gaps. |
| 2026-11-30 | 6 | One-shot trade design agreed with the operator: **TRXUSDT**; live profit floor **$0.05** for this test only (dated exception to the 1 USDT bot floor); legs **sequential** (leg 1 = sell on the anomalous venue, leg 2 sized to leg 1's confirmed fill); no paper replay — a read-only `capture_test.py` run is the gate instead. Full rules under "One-shot trade — agreed design". |
| 2026-12-06 | 6 | Trader inventory switched to **share-of-total** (operator's rule): each asset's share of the total held across both venues, balanced = 50 %. The wx->nb rebalancer fires only when **both** the TRX share on Wallex and the USDT share on Nobitex are below 50 %, at net >= -0.4 %; the nb->wx ladder uses fullness = min(share)/0.5. No state targets, so a restart cannot reset the ladder. Verified: balanced -> floor 0.5 %; current depleted balances (1.7 % / 8.9 %) -> floor 1.5 % and the manual-rebalance alert; after a rebalance a +0.51 % window is taken at 27 TRX. Note: at ~$30 capital a rebalance ($1.52) still exceeds several trades' profit, so a live start is a capability test, not a business case. |
| 2026-12-06 | 6 | Main trader written (`bot/trader.py`, private): continuous two-sided operation on top of the one-shot's execution machinery. nb->wx floor **0.5 %** at full inventory with an optional fraction ladder (`0.7=0.5,0.5=0.75,0.3=1.0,0=1.5`); wx->nb is the **rebalancer**, allowed at **net ≥ −0.4 %** and only while Nobitex USDT is below 50 % of target, taking priority over ordinary windows. Balances are re-read after every trade - that places the ladder and produces PnL (`runs/trades.jsonl`, cumulative in `state.json`). Low inventory logs the exact manual transfer needed; an unhedged trade halts the process. Tested: ladder thresholds, window accepted at 100 % inventory and rejected at 60 %, wx->nb gated on the USDT fraction, sizing capped by both balances. |
| 2026-12-05 | 1 | Recorder gained a filtered mode for the capital study: `--only-above N` writes full depth rows only while `max(nb->wx, wx->nb)` net exceeds N, plus one row on each crossing so window start/end are exact; slim heartbeats (192 B, nets+ages only, no depth) are written every `--heartbeat` seconds on wall time, independent of event flow, so a quiet market is distinguishable from an outage. Measured: full row 784 B; a 25 s active sample projected 363 MB/day at `-1` vs a few MB/day at `0`. |
| 2026-12-03 | 6 | Legs switched to **concurrent by default** (`--legs concurrent`; sequential kept as a flag). Reason: the first live trade's legs ended 19 s apart because each REST call took 5-11 s. Concurrent firing removes the staggered exposure but means neither leg can be sized to the other's fill, so the hedge is now **symmetric**: a short is bought back at the cheaper venue's ask (as before) and a long excess is sold back where the bid is best after fees. An unknown state in either leg still stops the run instead of hedging blind. Selftest covers both paths (6 cases). Also: the first capture is archived in the private repo at trades/2026-12-03_301955/. |
| 2026-12-03 | 6 | Status polling hardened. `await_fill` retried nothing: a DNS/HTTP error while reading an order's status raised out of `execute`, crashing mid-trade with a possibly live order. It now logs and retries until the deadline, and an `unknown` state is handled explicitly: leg 1 attempts a cancel then stops; leg 2 (the buy) **never hedges blind** - buying twice on a guess is worse than stopping - and reports `captured_unbalanced`, which blocks the next live run via the guard. Tests: a raising status returns `unknown` without an exception; an unknown sell state produces one cancel and no buy leg. |
| 2026-12-03 | 6 | Balances moved off the signal path: read at startup (retried 3x; failure refuses to start), refreshed in the background every 60 s, and checked from cache at signal time with **zero network calls**. Two REST round trips (~200-500 ms, more with retries) inside a 0.2 s window was the wrong trade to make; the exchange still enforces balances at placement. Size is now capped by the cached balance so an unfundable size is never selected. Placements hardened: a rejected **sell** aborts cleanly (nothing rests), a rejected **buy** falls through to the hedge instead of raising - previously a filled sell plus a rejected buy would have crashed with a naked leg. Also added a clock-skew guard (refuse above 25 s): a transient Nobitex 401 was investigated and was not the clock - skew measured -20.4 s, inside tolerance, and 6/6 later calls returned 200. |
| 2026-12-03 | 6 | First live signal fired (14:38:51): nb->wx **+0.1686 %**, 52.8 TRX. No order was sent - the balance preflight hit a DNS failure. Tape shows the window lasted **0.17 s** and carried $0.0255 of real profit (Nobitex book was ~2.5 s old, Wallex bid spiking against a static ask). Two defects fixed: (1) **profit was computed in TRX, not USDT** (`size*net/100`), overstating it ~3.4x - the log's $0.0877 was really $0.0254; (2) a pre-trade refusal **consumed the single attempt** and ended the run. Preflight now retries a balance fetch 3x, and a refusal logs, cools down 10 s and keeps waiting (max 20). |
| 2026-12-03 | 6 | `--direction` added to the one-shot (any | nobitex->wallex | wallex->nobitex). Reason: the run makes one attempt; an unfunded direction window would be selected, refused by the balance preflight, and end the run without trading - observed 2026-12-02 when wx->nb held +0.100 % while the account held only TRX on Wallex and USDT on Nobitex. Verified: the filter selects the requested side under forced conditions. |
| 2026-12-03 | 6 | Freshness gate relaxed to **3000 ms** (was 1000) and every veto now logs. Why: these books push only on change, so seconds of silence mean 'nothing changed', and a 1.4-2.7 s age vetoed real candidates invisibly. The detector now computes net and profit *before* the age check and logs `skip: net ..%, profit $.., N TRX BUT <venue> book age ..ms > threshold`, throttled to one per 5 s, plus a `skip` event in the trace. Net/profit gates unchanged. |
| 2026-12-02 | 6 | Test floor lowered to **$0.01** for the one-shot (`--profit-min 0.01`), dated exception; the 1 USDT bot floor is unchanged and returns after the test. Arithmetic: at a 0.10 % net window, profit = notional x 0.001, so $0.05 needs ~$50 of notional at the touch (~170 TRX) while $0.01 needs ~$10 (~35 TRX). Observed 15:51:18-15:51:58: `wx->nb` held +0.100 % net for ~50 s - a real window in a direction the account is not funded for (Wallex USDT 0, Nobitex TRX 0). |
| 2026-12-02 | 3 | One-shot runs now record a book tape: 5 levels a side, ages, both-direction nets, depth profit and the $500 clip net, with a `phase` column (`pre`/`signal`/`trade`/`post`). Pre-signal seconds are buffered in memory and flushed at the trigger, so an immediate signal still has context. Phase markers are written synchronously because signal→trade transitions are milliseconds apart. Verified: pre→signal→trade→post in order, timeout runs flush their `pre` buffer at close. |
| 2026-12-01 | 3 | Paper executor exercised against live books (forced loss-making signal to test plumbing). Three bugs found and fixed: (1) the paper venue's status did not echo the client id, so fills read as `unknown`; (2) the hedge priced the unwind at the sell venue's **bid** instead of its ask — covering a short always means buying at an ask; (3) PnL read the post-hedge status of the *original* limit, reporting $0.00 profit on an unbalanced trade. PnL is now cash-flow based (sell proceeds minus every buy-side cost, hedge included) and the hedge compares both buy-back venues at their asks. Forced run at -0.62 % net produced -$0.20 on $49.63 with the short fully covered. |
| 2026-11-30 | 3 | Capture harness result (TRXUSDT, 15:19–15:29): one persistent window, Wallex bid 0.30205 × 13 vs Nobitex ask ~0.2985, net +0.93 %, profit $0.08–0.12. Sell level present 100 % at ≤1 s; both levels intact 100/97/94/86/64/58 % at 0/100/250/500/1000/2000 ms; sequential profit stayed ≥$0.05 in 100 % of samples. The outlier does not vanish in 100 ms; the buy price drifts, and the 0.9 % gap absorbs it. A ~400 ms sequential execution is therefore viable — on this sample. |
