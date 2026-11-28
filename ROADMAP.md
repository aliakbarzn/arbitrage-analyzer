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
3. Judge the gap **after both trading fees**. A raw price difference of 0.2% is a loss if the round trip costs about 0.33%.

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

Profit exists only when `net > 0` for a size both books can fill. Use taker fees on both legs. A taker order hits a price that is already on the book. A maker order sits and waits, and the other side can move away before it fills. Conservative planning fees, base tier, toman markets (confirm on your own fee tier before step 2):

| Exchange | Market | Maker | Taker | Source |
| --- | --- | --- | --- | --- |
| Nobitex | toman, under 100M toman / 30 days | 0.25% | 0.25% | [nobitex.ir/pricing](https://nobitex.ir/pricing/) |
| Nobitex | tether, same tier | 0.10% | 0.13% | same |
| Wallex | toman, level 1 | 0.25% | 0.30% | confirm on [wallex.ir/commission](https://wallex.ir/commission) |
| Wallex | tether, level 1 | 0.10% | 0.13% | confirm on the same page |

TRX/USDT round trip at the rates below is about **0.33%** before slippage (0.13% + 0.20%). The recorded gap has to clear that, on a size you would actually trade, often enough to matter.

## Market

First pair: **TRX/USDT**. Both list it (`TRXUSDT`). Checked 2026-11-26: Nobitex order book returned, Wallex market `TRXUSDT` exists and `isZeroFee` is false.

## Fees for a TRX/USDT spot order

Website spot orders and API spot orders use the same maker/taker rate. There is no separate API commission. Instant (OTC) buy on Wallex is a different product: fee 0%, price is not the order book. Do not use it here.

Assume taker on both legs until a fill proves otherwise.

| Exchange | Maker | Taker | Notes |
| --- | --- | --- | --- |
| Nobitex `TRXUSDT` | 0.10% | 0.13% | Base tier, 30-day volume under 100M toman. [pricing](https://nobitex.ir/pricing/). The fill’s `fee` field is the amount charged. |
| Wallex `TRXUSDT` | 0.20% | 0.20% | Figure in Wallex’s own API example for a USDT market (`makerFeeRate` / `takerFeeRate` = `0.002`). Your account can differ. Read `GET /v1/account/fee` (header `X-API-Key`) and use the `TRXUSDT` row. |

Planning round trip at these taker rates: **0.33%**. Replace the Wallex number with the API response before the go / no-go.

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

Schema and findings: `data/legacy/README.md`. In one line: the two venues sat within ±0.2 % gross of each other, only 0.048 % of samples cleared the 0.33 % fee wall, the best net was +0.136 %, and the notional available at those moments was under $14.

#### v2 (ready) — event-driven, depth-aware

v1 could not answer the two questions step 2 asks: a 0.5 s sample cannot see a sub-second window, and a top-of-book row cannot say how many USDT a trade could actually move. v2 fixes both. Same market, same fees, clean new file set.

- [x] Write a row on every book change instead of on a 0.5 s timer. Writes are coalesced to at most 50/s (`--min-interval-ms 20`); a coalesced row is still a full snapshot of both books, so only intermediate states are lost.
- [x] Store the top 10 levels per side per venue (`--levels`), not just the best. Cost: ~845 bytes/row, and at the observed ~0.7 rows/s that is ~50 MB/day.
- [x] Compute profitability by walking both books `--levels` deep, not from the best bid/ask pair alone.
- [x] Add a 5 s idle heartbeat (`--heartbeat`) so a quiet market still produces a regular series.
- [x] Rotate to one CSV per UTC day under `data/v2/`, so a bad day can be dropped alone and no single file grows unbounded.
- [x] Keep `nobitex_lastupdate` raw and compute ages only from local receive times. v1 mixed these clocks; the Nobitex `lastUpdate` offset ranged from −12.9 s to +20.4 s.
- [x] Verify at runtime that Wallex depth channels are full snapshots, not deltas: every observed push was whole-book (31–32 bid levels, 50 ask levels), and the recorder warns if a channel ever collapses to ≤2 levels.
- [x] Validate the output: every derived column recomputes exactly from the stored depth of the same row.
- [ ] Run for 2–4 weeks, including at least one volatility event. Prefer a period with a large BTC move or a USD/IRT rate jump; those are when venue gaps usually open.

Columns (`data/v2/<SYMBOL>_books_<YYYY-MM-DD>.csv`):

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
python record_books.py                     # record until stopped, data/v2/
python record_books.py --duration 30       # smoke test
start_recorder.cmd                         # Windows: run detached, console to data/v2/console.log
```

Config worth knowing before the run: `--levels`, `--heartbeat`, `--min-interval-ms`, `--nobitex-fee`, `--wallex-fee`, `--clip`, `--out-dir`. New recordings in `data/v2/` are git-ignored on purpose (~50 MB/day); archive them outside the repo.

### Step 2 — Go / no-go

Read the CSV. Answer these before any trading code:

- [ ] How often is the net gap positive, in each direction, after the fee table above?
- [ ] What is the median and the 95th percentile of that net gap when it is positive?
- [ ] How long does a positive gap last (1 second, 10 seconds, a minute)?
- [ ] On a positive gap, what toman size is actually sitting on both books? A 2% gap on 50,000 toman is not a business.
- [ ] How often was one book stale? Stale rows do not count as opportunities.
- [ ] Write the decision at the bottom of this file: **go**, **no-go**, or **go only for market X above size Y**.

A reasonable “go” bar for a first bot: a positive net gap on a chosen market, on a notional you would bother to trade (decide the number before looking at the results; 5–20 million toman is a sensible starting band), lasting long enough to send two orders (several seconds, not a single tick), and repeating often enough that fees and the occasional failed leg do not wipe the month. If the data misses that bar, stop. Do not tune the definition of “opportunity” until a gap appears.

#### Decision rule, fixed before the v2 run (2026-11-28)

Written now so the v2 data cannot be read backwards into whatever answer is convenient.

For the `TRXUSDT` pair, from `data/v2/` only:

1. A **window** is a run of rows where `net_pct_*` ≥ +0.10 % in one direction and `profit_usdt_max` ≥ 1 USDT, on a `profitable_notional_usdt` of at least **$500**.
2. Count windows per day and the median duration of each window.
3. **Go** requires all three: at least **3 windows per day**, a median duration of at least **2 seconds**, and a median `profitable_notional_usdt` of at least **$500** across windows.
4. **No-go for this pair** if two full weeks of v2 data, including at least one day with a ≥3 % BTC move, produce fewer than 3 qualifying windows per day. On a no-go, retire `TRXUSDT` cross-venue and move the recorder to the **IRT triangular route** (`TRXIRT` / `USDTIRT`), which is the next candidate and a different question.
5. Do not adjust the thresholds in 1–3 after seeing the data. If they turn out to be wrong, that is a new decision with a written reason, dated in the decision log.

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

**When to trade.** Trigger only when the net after both taker fees is at least **0.10%**. At Nobitex 0.13% and Wallex 0.20%, that is a raw gap of about **0.43%**: the sell bid is 0.43% above the buy ask. Break-even is about **0.33%**. Also require at least **1 USDT** of profit on the size both books can fill. A smaller percent gap on a large size is a trade. A large percent on a few TRX is dust. Do not raise the percent trigger to avoid dust; the 1 USDT floor does that.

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
- [ ] Read balances and fee tier. Replace the planning fees in this file with the account’s real maker/taker rates.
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
