"""Read-only capture test for TRXUSDT — no API keys, no orders.

Answers one question before the one-shot live trade: when a profitable window
appears, does the level we would trade still rest on the book after the ~400 ms
a sequential two-leg execution costs?

It judges the same rule as the recorder (net >= 0.10 % after 0.26 % round-trip
fees, profit >= $0.05 on executable depth) and, for every signal, samples both
books at fixed horizons. For each horizon it records:

* whether the target levels still exist and how much size is left on them,
* `seq_net_pct` / `seq_profit_usdt`: the result of the *sequential* plan — the
  sell leg is assumed filled at T0 at the measured bid, and the buy leg is priced
  at whatever the buy venue asks at T+h. That is the number that decides whether
  a 1 s execution budget is real.

    python capture_test.py                      # run until Ctrl+C
    python capture_test.py --duration 1800      # 30 minutes
    python capture_test.py --net-min 0.02       # relax to gather samples faster
"""

import argparse
import asyncio
import json
import logging
import time
import urllib.error
import urllib.request
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

import websockets

import record_books as rb

ROOT = Path(__file__).resolve().parent
HORIZONS_MS = (0, 100, 250, 500, 1000, 2000)


def qty_at(levels, price):
    """Quantity resting at an exact price on one side, or None if the level is gone."""
    total = None
    for level_price, qty in levels:
        if level_price == price:
            total = (total or Decimal(0)) + qty
    return total


class Capture:
    def __init__(self, cfg):
        self.cfg = cfg
        self.books = {"nobitex": rb.Book("nobitex"), "wallex": rb.Book("wallex")}
        self.last_signal = 0.0
        self.signals = 0
        self.out = None
        self.stats = defaultdict(list)

    # ---- IO ------------------------------------------------------------

    def emit(self, record):
        record["ts_local_ms"] = rb.now_ms()
        self.out.write(json.dumps(record) + "\n")
        self.out.flush()

    # ---- feeds ---------------------------------------------------------

    def seed(self, book, url, kind):
        request = urllib.request.Request(
            url, headers={"User-Agent": "TraderBot/Capture-1.0.0", "Accept": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode())
        if kind == "nobitex":
            bids = rb.parse_levels(payload.get("bids"), "bid")
            asks = rb.parse_levels(payload.get("asks"), "ask")
        else:
            result = payload.get("result") or payload
            bids = rb.parse_levels(result.get("bid"), "bid")
            asks = rb.parse_levels(result.get("ask"), "ask")
        local = rb.now_ms()
        if bids:
            book.bids, book.bid_ms = bids, local
        if asks:
            book.asks, book.ask_ms = asks, local
        logging.info("%s seeded: %d bids / %d asks", book.name, len(bids), len(asks))

    def on_nobitex(self, _channel, data):
        if not isinstance(data, dict):
            return
        book = self.books["nobitex"]
        bids = rb.parse_levels(data.get("bids"), "bid")
        asks = rb.parse_levels(data.get("asks"), "ask")
        if not bids or not asks:
            return
        local = rb.now_ms()
        book.bids, book.asks, book.bid_ms, book.ask_ms = bids, asks, local, local
        book.up = True

    def on_wallex(self, channel, data):
        if isinstance(data, dict):
            data = data.get("message")
        if not isinstance(data, list):
            return
        book = self.books["wallex"]
        local = rb.now_ms()
        if channel.endswith("@buyDepth"):
            levels = rb.parse_levels(data, "bid")
            if levels:
                book.bids, book.bid_ms = levels, local
        elif channel.endswith("@sellDepth"):
            levels = rb.parse_levels(data, "ask")
            if levels:
                book.asks, book.ask_ms = levels, local
        book.up = True

    async def socket_loop(self, name, url, subscribe, on_push, seed_url, kind):
        delay = 1
        while True:
            book = self.books[name]
            book.up = False
            try:
                async with websockets.connect(
                    url, open_timeout=20, ping_interval=20, ping_timeout=30,
                    max_size=8 * 1024 * 1024,
                ) as ws:
                    await ws.send(json.dumps({"id": 1, "connect": {}}))
                    await self.read_connect(ws)
                    for attempt in range(3):
                        try:
                            seed_url and await asyncio.to_thread(self.seed, book, seed_url, kind)
                            break
                        except Exception as exc:
                            logging.warning("%s seed failed (%d/3): %s", name, attempt + 1, exc)
                            await asyncio.sleep(1 + attempt)
                    for command in subscribe:
                        await ws.send(json.dumps(command))
                    book.up = True
                    delay = 1
                    async for raw in ws:
                        if raw.strip() == "{}":
                            await ws.send("{}")
                            continue
                        for message in rb.Recorder.json_values(raw):
                            push = message.get("push") if isinstance(message, dict) else None
                            if not push:
                                continue
                            data = push.get("pub", {}).get("data")
                            if isinstance(data, str):
                                try:
                                    data = json.loads(data)
                                except json.JSONDecodeError:
                                    continue
                            on_push(push.get("channel", ""), data)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logging.warning("%s disconnected: %s", name, exc)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)
            finally:
                book.up = False

    @staticmethod
    async def read_connect(ws):
        for _ in range(5):
            raw = await asyncio.wait_for(ws.recv(), 20)
            if raw.strip() == "{}":
                await ws.send("{}")
                continue
            message = json.loads(raw)
            if not message:
                await ws.send("{}")
                continue
            if "connect" in message or "error" in message:
                return message
        raise RuntimeError("no connect reply")

    # ---- signal evaluation --------------------------------------------

    def evaluate(self):
        cfg = self.cfg
        nobitex, wallex = self.books["nobitex"], self.books["wallex"]
        if nobitex.crossed() or wallex.crossed():
            return None
        fee_nb, fee_wx = cfg.nobitex_fee, cfg.wallex_fee
        nb_ask, _ = rb.best_level(nobitex.asks)
        nb_bid, _ = rb.best_level(nobitex.bids)
        wx_ask, _ = rb.best_level(wallex.asks)
        wx_bid, _ = rb.best_level(wallex.bids)

        n2w = rb.net_pct(nb_ask, wx_bid, fee_nb, fee_wx)
        w2n = rb.net_pct(wx_ask, nb_bid, fee_wx, fee_nb)
        if n2w >= w2n:
            direction = "nobitex->wallex"
            buy_book, sell_book, buy_fee, sell_fee = nobitex, wallex, fee_nb, fee_wx
            best_net = n2w
        else:
            direction = "wallex->nobitex"
            buy_book, sell_book, buy_fee, sell_fee = wallex, nobitex, fee_wx, fee_nb
            best_net = w2n
        if best_net < cfg.net_min:
            return None

        # The one-shot design uses ONE price per leg (limit at the measured touch),
        # so the capturable size is what rests at that single pair of prices. A
        # walk across levels is recorded for context only — it would need several
        # orders per leg to realise.
        walk_qty, walk_notional, walk_profit = rb.depth_walk(
            buy_book, sell_book, buy_fee, sell_fee, cfg.levels
        )
        buy_price = buy_book.asks[0][0]
        sell_price = sell_book.bids[0][0]
        size = min(buy_book.asks[0][1], sell_book.bids[0][1])
        if size <= 0:
            return None
        profit = size * best_net / Decimal(100)
        if profit < cfg.profit_min:
            return None
        return {
            "event": "signal",
            "id": self.signals + 1,
            "direction": direction,
            "buy_venue": buy_book.name,
            "sell_venue": sell_book.name,
            "buy_price": rb.plain(buy_price),
            "sell_price": rb.plain(sell_price),
            "size": rb.plain(size),
            "notional_usdt": rb.plain(size * buy_price),
            "net_pct": rb.plain(best_net),
            "profit_usdt": rb.plain(profit),
            "walk_qty": rb.plain(walk_qty),
            "walk_notional_usdt": rb.plain(walk_notional),
            "walk_profit_usdt": rb.plain(walk_profit),
            "nobitex_age_ms": rb.plain(nobitex.age_ms(rb.now_ms())),
            "wallex_age_ms": rb.plain(wallex.age_ms(rb.now_ms())),
            "nobitex_first_bid": rb.encode_levels(nobitex.bids, 3),
            "nobitex_first_ask": rb.encode_levels(nobitex.asks, 3),
            "wallex_first_bid": rb.encode_levels(wallex.bids, 3),
            "wallex_first_ask": rb.encode_levels(wallex.asks, 3),
        }

    # ---- follow-up sampling -------------------------------------------

    async def follow(self, signal):
        cfg = self.cfg
        buy_venue, sell_venue = signal["buy_venue"], signal["sell_venue"]
        buy_price = Decimal(signal["buy_price"])
        sell_price = Decimal(signal["sell_price"])
        size = Decimal(signal["size"])
        fee_buy = cfg.nobitex_fee if buy_venue == "nobitex" else cfg.wallex_fee
        fee_sell = cfg.nobitex_fee if sell_venue == "nobitex" else cfg.wallex_fee
        start = time.monotonic()

        for horizon in HORIZONS_MS:
            wait = start + horizon / 1000 - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            buy_book, sell_book = self.books[buy_venue], self.books[sell_venue]
            if not (buy_book.ready() and sell_book.ready()):
                self.emit({"event": "followup", "id": signal["id"], "horizon_ms": horizon,
                           "state": "book_down"})
                continue

            sell_left = qty_at(sell_book.bids, sell_price)
            buy_left = qty_at(buy_book.asks, buy_price)
            cur_buy = buy_book.asks[0][0]
            # Sequential plan: the sell filled at T0 at the measured bid; we must
            # still buy `size` on the buy venue at whatever it asks now.
            seq_net = (sell_price * (1 - fee_sell) - cur_buy * (1 + fee_buy)) / cur_buy * Decimal(100)
            seq_profit = size * seq_net / Decimal(100)
            # Can we still get the original price at the original size?
            intact = bool(
                sell_left is not None and sell_left >= size * Decimal("0.99")
                and buy_left is not None and buy_left >= size * Decimal("0.99")
            )
            record = {
                "event": "followup",
                "id": signal["id"],
                "horizon_ms": horizon,
                "direction": signal["direction"],
                "state": "ok",
                "sell_level_qty_left": rb.plain(sell_left),
                "buy_level_qty_left": rb.plain(buy_left),
                "levels_intact": int(intact),
                "current_buy_price": rb.plain(cur_buy),
                "seq_net_pct": rb.plain(seq_net),
                "seq_profit_usdt": rb.plain(seq_profit),
                "nobitex_age_ms": rb.plain(self.books["nobitex"].age_ms(rb.now_ms())),
                "wallex_age_ms": rb.plain(self.books["wallex"].age_ms(rb.now_ms())),
            }
            self.emit(record)
            self.stats[horizon].append({
                "intact": intact,
                "seq_net": float(seq_net),
                "seq_profit": float(seq_profit),
                "sell_present": sell_left is not None and sell_left > 0,
            })

    async def detector(self):
        while True:
            await asyncio.sleep(0.05)
            if time.monotonic() - self.last_signal < self.cfg.cooldown:
                continue
            if not (self.books["nobitex"].ready() and self.books["wallex"].ready()):
                continue
            signal = self.evaluate()
            if not signal:
                continue
            self.signals += 1
            self.last_signal = time.monotonic()
            self.emit(signal)
            logging.info(
                "signal #%d %s net %s%% profit $%s size %s",
                signal["id"], signal["direction"], signal["net_pct"],
                signal["profit_usdt"], signal["size"],
            )
            asyncio.create_task(self.follow(signal))

    # ---- summary -------------------------------------------------------

    def summary(self):
        lines = [f"signals: {self.signals}"]
        for horizon in HORIZONS_MS:
            rows = self.stats.get(horizon) or []
            if not rows:
                lines.append(f"  +{horizon:4d} ms: no samples")
                continue
            n = len(rows)
            intact = sum(1 for r in rows if r["intact"]) / n
            still_sell = sum(1 for r in rows if r["sell_present"]) / n
            tradeable = sum(1 for r in rows if r["seq_profit"] >= self.cfg.profit_min) / n
            nets = sorted(r["seq_net"] for r in rows)
            median = nets[len(nets) // 2]
            lines.append(
                f"  +{horizon:4d} ms: n={n:3d}  sell level present {still_sell:5.0%}"
                f"  both levels intact {intact:5.0%}  still >=${self.cfg.profit_min:.2f}"
                f" {tradeable:5.0%}  median seq net {median:+.3f}%"
            )
        text = "\n".join(lines)
        print(text)
        return text

    async def run(self):
        cfg = self.cfg
        out_dir = Path(cfg.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        self.out = (out_dir / f"{cfg.symbol}_capture.jsonl").open("a", encoding="utf-8")
        loops = [
            self.socket_loop(
                "nobitex", rb.NOBITEX_WS,
                [{"id": 2, "subscribe": {"channel": f"public:orderbook-{cfg.symbol}"}}],
                self.on_nobitex, rb.NOBITEX_REST.format(symbol=cfg.symbol), "nobitex",
            ),
            self.socket_loop(
                "wallex", rb.WALLEX_WS,
                [
                    {"id": 2, "subscribe": {"channel": f"orderbook:{cfg.symbol}@buyDepth"}},
                    {"id": 3, "subscribe": {"channel": f"orderbook:{cfg.symbol}@sellDepth"}},
                ],
                self.on_wallex, rb.WALLEX_REST.format(symbol=cfg.symbol), "wallex",
            ),
            self.detector(),
        ]
        tasks = [asyncio.create_task(loop) for loop in loops]
        try:
            if cfg.duration:
                await asyncio.wait(tasks, timeout=cfg.duration)
            else:
                await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            if self.out:
                self.out.close()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Read-only capture test (no keys, no orders).")
    parser.add_argument("--symbol", default="TRXUSDT")
    parser.add_argument("--net-min", type=float, default=0.10, help="signal net floor, percent")
    parser.add_argument("--profit-min", type=float, default=0.05, help="signal profit floor, USDT")
    parser.add_argument("--levels", type=int, default=10)
    parser.add_argument("--cooldown", type=float, default=5.0, help="seconds between signals")
    parser.add_argument("--nobitex-fee", type=float, default=0.0013)
    parser.add_argument("--wallex-fee", type=float, default=0.0013)
    parser.add_argument("--out-dir", default=str(ROOT / "data" / "capture"))
    parser.add_argument("--duration", type=float, default=0)
    cfg = parser.parse_args(argv)
    cfg.nobitex_fee = Decimal(str(cfg.nobitex_fee))
    cfg.wallex_fee = Decimal(str(cfg.wallex_fee))
    return cfg


def main(argv=None):
    cfg = parse_args(argv)
    out_dir = Path(cfg.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = logging.FileHandler(out_dir / "capture.log", encoding="utf-8")
    stream_handler = logging.StreamHandler()
    for handler in (file_handler, stream_handler):
        handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[file_handler, stream_handler])
    logging.info("capture start symbol=%s net_min=%s profit_min=%s",
                 cfg.symbol, cfg.net_min, cfg.profit_min)
    capture = Capture(cfg)
    try:
        asyncio.run(capture.run())
    except KeyboardInterrupt:
        pass
    finally:
        text = capture.summary()
        with (out_dir / "capture_summary.txt").open("a", encoding="utf-8") as handle:
            handle.write(text + "\n\n")
        logging.info("capture stopped")


if __name__ == "__main__":
    main()
