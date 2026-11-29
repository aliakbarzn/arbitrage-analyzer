# Nobitex–Wallex arbitrage

**Current step: 1 — feasibility recorder, v2 (script ready, multi-week run not started)**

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

Re-scored at 0.26%: BTCUSDT (139.8 min, 45,430 rows) has 15 profitable rows, best $0.03 per moment, $0.52 total on a median $88 of size, **zero qualifying windows**; TRXUSDT v1 (41.9 h) has 1,080 profitable rows, $4.42 total, **zero windows** because top-of-book size never reached $500. At the 0.18% top tier BTCUSDT still yields zero windows. **The binding constraint is size, not spread.**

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

### Step 1 — Feasibility recorder ← current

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

### Step 2 — Go / no-go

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

Already answered from v1, so they are not reopened: how often the raw gap is positive (rare), its median when positive (negative after fees), and whether one book being stale manufactures the small positives (it does not — they persist in rows where both books were under 2 s old). What v1 could not answer, and v2 is for: sub-second duration, real fillable size, and whether volatility events open wider gaps.

### Step 3 — Paper detector

Still no orders.

- [ ] A long-running process that prints or logs a signal when the step 2 rule is true: which leg to buy, which to sell, price, size, net percent, book age.
- [ ] Compare a day of signals with the CSV rules. The detector and the offline script must agree.

### Step 4 — Execution design, on paper

- [x] Inventory and order rules. Written below under “Agreed execution rules.”
- [ ] Maximum imbalance before the bot refuses a trade and asks for a rebalance.
- [ ] Hard limits still open: max order size, max orders per hour, daily loss stop, kill switch.
- [ ] Keys: trade permission only. Withdrawal permission stays off. Keys live outside the repo.

## Agreed execution rules

Decided 2026-11-26, before any order code. Capital sits on both exchanges as TRX and USDT. The trade buys the ask on the cheap book and sells the bid on the expensive book. Nothing is withdrawn for the trade itself.

**When to trade.** Trigger only when the net after both taker fees is at least **0.10%**. At 0.13% taker on each venue (0.26% round trip), that is a raw gap of about **0.36%**: the sell bid must sit 0.36% above the buy ask. Break-even is **0.26%**. Also require at least **1 USDT** of profit on the size both books can fill. A smaller percent gap on a large size is a trade. A large percent on a few TRX is dust. Do not raise the percent trigger to avoid dust; the 1 USDT floor does that.

*Measurement vs execution.* The step-2 rule counts a window from **$0.05** of achievable profit, because that measures the market. This execution floor stays at **1 USDT** until one-leg-fill losses are quantified: a single failed leg that has to be unwound costs one spread plus two fees, which is tens to hundreds of times a five-cent window. If the operator lowers this floor too, it is a decision-log entry, not a quiet edit.

```
net = sell_bid * (1 - sell_fee) - buy_ask * (1 + buy_fee)
```

Replace the Wallex fee with `GET /v1/account/fee` before this number is treated as final.

**Orders.** Send a buy limit at the ask you measured and a sell limit at the bid you measured. Do not send a market order, and do not follow the price if the book moves. If both legs have not filled within a second or two, cancel whatever is still open.

**One leg fills, the other does not.** This is the usual way the trade loses money.

1. Query the order. A lost response is not a failed order. If the fill is unknown, stop and look. Do not chase and do not undo.
2. If the fill is confirmed, finish the missing leg for the filled amount only, at the next price still on that book.
3. Before sending that order, compare its loss with the loss of undoing the filled leg on the exchange that already filled. Send the cheaper one.
4. If the other exchange does not answer, undo the filled leg. That is the fallback. Undoing crosses that exchange’s own spread and pays its fee twice, so it is usually the larger loss.

**Still open.** How far the balances may drift before a rebalance, and the daily loss stop. Rebalance is a separate slow transfer, not part of this trade.

### Step 5 — Read-only account check

- [ ] Create API keys on both exchanges with the minimum permission needed for balances and open orders.
- [ ] Read balances and fee tier. Replace the planning fees in this file with the account’s real maker/taker rates. (Public pages confirmed the base tier on 2026-11-29; the account-level `GET /v1/account/fee` is still pending.)
- [ ] Place no orders in this step.

### Step 6 — Live execution, capped

Only after step 2 is “go” and step 3 matches the data.

- [ ] Send both legs as limit orders at the recorded bid/ask, never as unbounded market orders, at the minimum size the exchanges allow.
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
