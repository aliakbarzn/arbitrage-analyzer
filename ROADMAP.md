# Nobitex–Wallex arbitrage

**Current step: 1 — Feasibility recorder (script ready, 24h run not started)**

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

- [x] Connect to both sockets, seed both books from REST, reconnect on drop. Script: `record_books.py`.
- [x] Track best bid, best ask, and size at those levels for `TRXUSDT` on both exchanges.
- [x] Every 0.5 seconds, while both sockets are up, append one aligned row to `data/trxusdt_books.csv`. The socket pushes on change; the script samples its local copy. A quiet book still counts: these sockets send nothing when nothing changed.
- [x] Store the age of each book (time since that side last changed). Skip a row only when a socket is down or a side has never arrived. `recorder.log` counts skipped rows and disconnects.
- [ ] Run long enough to see a quiet night and a busy Iranian evening. Target: at least 24 hours, preferably 3 days. Leave the machine on a stable connection.
- [x] Log disconnects. A gap in the file is missing data, not a zero spread.

Suggested columns:

```
ts_local_ms, symbol,
nobitex_bid, nobitex_bid_qty, nobitex_ask, nobitex_ask_qty, nobitex_book_ts, nobitex_age_ms,
wallex_bid, wallex_bid_qty, wallex_ask, wallex_ask_qty, wallex_book_ts, wallex_age_ms,
buy_nobitex_sell_wallex_net_pct,
buy_wallex_sell_nobitex_net_pct,
executable_qty, executable_notional_usdt
```

`executable_qty` is the smaller of the ask size on the buy venue and the bid size on the sell venue, for whichever direction has the better net. Notional is in USDT. Rows are every 0.5 seconds. If step 2 shows the gap appearing and vanishing inside that window, record tick-by-tick in a later pass.

### Step 2 — Go / no-go

Read the CSV. Answer these before any trading code:

- [ ] How often is the net gap positive, in each direction, after the fee table above?
- [ ] What is the median and the 95th percentile of that net gap when it is positive?
- [ ] How long does a positive gap last (1 second, 10 seconds, a minute)?
- [ ] On a positive gap, what toman size is actually sitting on both books? A 2% gap on 50,000 toman is not a business.
- [ ] How often was one book stale? Stale rows do not count as opportunities.
- [ ] Write the decision at the bottom of this file: **go**, **no-go**, or **go only for market X above size Y**.

A reasonable “go” bar for a first bot: a positive net gap on a chosen market, on a notional you would bother to trade (decide the number before looking at the results; 5–20 million toman is a sensible starting band), lasting long enough to send two orders (several seconds, not a single tick), and repeating often enough that fees and the occasional failed leg do not wipe the month. If the data misses that bar, stop. Do not tune the definition of “opportunity” until a gap appears.

### Step 3 — Paper detector

Still no orders.

- [ ] A long-running process that prints or logs a signal when the step 2 rule is true: which leg to buy, which to sell, price, size, net percent, book age.
- [ ] Compare a day of signals with the CSV rules. The detector and the offline script must agree.

### Step 4 — Execution design, on paper

- [ ] Inventory model: starting toman and coin on each exchange, and the maximum imbalance before the bot refuses a trade and asks for a rebalance.
- [ ] One-leg policy: if the buy fills and the sell does not, what happens (hedge with a limit, unwind, or halt). This is the main way these bots lose money.
- [ ] Hard limits: max order size, max orders per hour, daily loss stop, kill switch.
- [ ] Keys: trade permission only. Withdrawal permission stays off. Keys live outside the repo.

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
