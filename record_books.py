"""Record the TRXUSDT order book on Nobitex and Wallex — event-driven, depth-aware.

This is v2 of the feasibility recorder. v1 (legacy/record_books_v1.py) sampled the
top of book every 0.5 s; that cannot see sub-second dislocations and knows nothing
about size beyond the best price. v2 changes four things:

* **Event-driven writes.** A row is written when a book changes, not on a timer,
  so a window shorter than the old sample interval is visible. Writes are
  coalesced to at most one per --min-interval-ms; a coalesced row is still a full
  snapshot of both books, so nothing but intermediate states is lost.
* **Depth.** Each row carries the top --levels levels per side per venue.
  Profitability is computed by walking both books, not from the best pair alone:
  `profitable_qty` / `profitable_notional_usdt` / `profit_usdt_max` are the size
  and money that actually clear fees, and `net_pct_clip_*` is the VWAP net for a
  fixed clip size.
* **Honest timestamps.** Rows carry local receive times plus the raw Nobitex
  `lastUpdate`; the recorder never mixes the two clocks when computing age.
* **One CSV per UTC day, one directory per symbol** (`data/v2/<SYMBOL>/`), so files
  stay small, a bad day can be dropped without touching the rest, and several
  symbols can be recorded at the same time by separate processes.

No API keys and no orders. See ROADMAP.md, step 1.

    python record_books.py --duration 30      # smoke test
    python record_books.py                    # record until stopped
    python record_books.py --symbol BTCUSDT   # a second symbol, side by side
"""

import argparse
import asyncio
import csv
import datetime as dt
import json
import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

import websockets

NOBITEX_WS = "wss://ws.nobitex.ir/connection/websocket"
WALLEX_WS = "wss://api.wallex.ir/connection/websocket"
NOBITEX_REST = "https://apiv2.nobitex.ir/v3/orderbook/{symbol}"
WALLEX_REST = "https://api.wallex.ir/v1/depth?symbol={symbol}"

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data" / "v2"

feed_log = logging.getLogger("feeds")


def now_ms():
    return int(time.time() * 1000)


def dec(value):
    """Parse a feed number to Decimal without going through float."""
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def plain(value):
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return format(value, "f")
    return value


def levels_arg(value):
    pairs = []
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            pairs.append(int(item))
        except ValueError:
            raise argparse.ArgumentTypeError(f"not an integer: {item!r}")
    return sorted(set(pairs))


def parse_levels(raw, side):
    """Trim a raw level list to (price, qty) Decimals, best first, deduped prices."""
    out = []
    for row in raw or []:
        if isinstance(row, dict):
            price, qty = row.get("price"), row.get("quantity")
        elif isinstance(row, (list, tuple)) and len(row) >= 2:
            price, qty = row[0], row[1]
        else:
            continue
        price, qty = dec(price), dec(qty)
        if price is None or qty is None or qty <= 0:
            continue
        out.append((price, qty))
    out.sort(key=lambda pq: pq[0], reverse=(side == "bid"))
    return out


def best_level(levels):
    """(price, summed qty at that price) or (None, None)."""
    if not levels:
        return None, None
    top = levels[0][0]
    qty = sum(q for p, q in levels if p == top)
    return top, qty


@dataclass
class Book:
    name: str
    bids: list = field(default_factory=list)
    asks: list = field(default_factory=list)
    bid_ms: int = 0
    ask_ms: int = 0
    push_ms: int = 0
    lastupdate: int = 0
    up: bool = False
    pushes: int = 0

    def recv_ms(self):
        """Oldest side we hold — the conservative age anchor."""
        stamps = [t for t in (self.bid_ms, self.ask_ms) if t]
        return min(stamps) if stamps else 0

    def age_ms(self, local):
        recv = self.recv_ms()
        return local - recv if recv else None

    def ready(self):
        return bool(self.up and self.bids and self.asks)

    def crossed(self):
        return bool(self.bids and self.asks and self.asks[0][0] <= self.bids[0][0])


def net_pct(buy_ask, sell_bid, buy_fee, sell_fee):
    net = sell_bid * (Decimal(1) - sell_fee) - buy_ask * (Decimal(1) + buy_fee)
    return (net / buy_ask) * Decimal(100)


def depth_walk(buy_book, sell_book, buy_fee, sell_fee, depth):
    """Match asks of the buy venue against bids of the sell venue, best price first.

    Unit net falls monotonically as we walk, so the walk stops at the first
    non-profitable unit. Returns (qty, notional, profit) that clear fees.
    """
    asks = [[price, qty] for price, qty in buy_book.asks[:depth]]
    bids = [[price, qty] for price, qty in sell_book.bids[:depth]]
    i = j = 0
    qty = notional = profit = Decimal(0)
    while i < len(asks) and j < len(bids):
        buy_price, available = asks[i]
        sell_price, sellable = bids[j]
        unit_net = sell_price * (Decimal(1) - sell_fee) - buy_price * (Decimal(1) + buy_fee)
        if unit_net <= 0:
            break
        take = min(available, sellable)
        qty += take
        notional += take * buy_price
        profit += take * unit_net
        asks[i][1] = available - take
        bids[j][1] = sellable - take
        if asks[i][1] <= 0:
            i += 1
        if bids[j][1] <= 0:
            j += 1
    return qty, notional, profit


def clip_net(buy_book, sell_book, clip_usdt, buy_fee, sell_fee, depth):
    """VWAP net percent for spending exactly clip_usdt on the buy leg, or None.

    Only the recorded depth is walked, so every derived column in the CSV can be
    recomputed from that same row. A blank clip column means the recorded book
    cannot fill that clip — raise --levels to widen the answerable range.
    """
    remaining = clip_usdt
    qty = cost = Decimal(0)
    for price, available in buy_book.asks[:depth]:
        take = min(available, remaining / price)
        qty += take
        cost += take * price
        remaining -= take * price
        if remaining <= 0:
            break
    if remaining > 0 or qty <= 0:
        return None
    left, received = qty, Decimal(0)
    for price, available in sell_book.bids[:depth]:
        take = min(available, left)
        received += take * price
        left -= take
        if left <= 0:
            break
    if left > 0:
        return None
    return (received * (Decimal(1) - sell_fee) - cost * (Decimal(1) + buy_fee)) / cost * Decimal(100)


def encode_levels(levels, depth):
    return ";".join(f"{plain(p)}:{plain(q)}" for p, q in levels[:depth])


class Recorder:
    def __init__(self, cfg):
        self.cfg = cfg
        self.books = {"nobitex": Book("nobitex"), "wallex": Book("wallex")}
        self.event = asyncio.Event()
        self.last_trigger = "seed"
        self.last_write = 0.0
        self.rows = 0
        self.skipped = 0
        self.crossed = 0
        self.filtered = 0
        self.was_above = False
        self.last_heartbeat = 0.0
        self.fatal = None
        self.tasks = []
        self.started = time.monotonic()
        self.debug_seen = {}
        self.level_warned = set()
        self.sink = None

    # ---- feed handlers -------------------------------------------------

    def nudge(self, trigger):
        self.last_trigger = trigger
        self.event.set()

    def fail(self, message):
        """Stop every loop with an error; the process exits non-zero."""
        if self.fatal:
            return
        self.fatal = message
        logging.error("%s", message)
        for task in self.tasks:
            task.cancel()

    def debug_push(self, channel, payload, count):
        seen = self.debug_seen.get(channel, 0)
        if seen >= 3:
            return
        self.debug_seen[channel] = seen + 1
        text = json.dumps(payload, ensure_ascii=False)
        if len(text) > 1500:
            text = text[:1500] + f"... [{len(text)} chars]"
        feed_log.info("%s push #%d, %d levels: %s", channel, seen + 1, count, text)

    def check_snapshot(self, channel, count):
        """Wallex documents full-snapshot pushes. If a channel suddenly collapses to
        a handful of levels, we are probably receiving deltas and the book is wrong."""
        if not channel.endswith("Depth"):
            return
        previous = self.debug_seen.get(channel + ":count")
        self.debug_seen[channel + ":count"] = count
        if previous and previous > 5 and count <= 2 and channel not in self.level_warned:
            self.level_warned.add(channel)
            feed_log.warning(
                "%s sent %d levels after %d — possible incremental push; "
                "verify before trusting depth", channel, count, previous,
            )

    def on_nobitex(self, _channel, data):
        if not isinstance(data, dict):
            return
        self.debug_push("nobitex", data, len(data.get("bids") or []) + len(data.get("asks") or []))
        book = self.books["nobitex"]
        bids = parse_levels(data.get("bids"), "bid")
        asks = parse_levels(data.get("asks"), "ask")
        if not bids or not asks:
            return
        local = now_ms()
        book.bids, book.asks = bids, asks
        book.bid_ms = book.ask_ms = local
        book.push_ms = local
        book.pushes += 1
        try:
            book.lastupdate = int(data.get("lastUpdate") or 0)
        except (TypeError, ValueError):
            book.lastupdate = 0
        self.nudge("nobitex")

    def on_wallex(self, channel, data):
        if isinstance(data, dict):
            data = data.get("message")
        if not isinstance(data, list):
            return
        self.debug_push(channel, data, len(data))
        self.check_snapshot(channel, len(data))
        book = self.books["wallex"]
        local = now_ms()
        if channel.endswith("@buyDepth"):
            levels = parse_levels(data, "bid")
            if not levels:
                return
            book.bids = levels
            book.bid_ms = local
            trigger = "wallex_bid"
        elif channel.endswith("@sellDepth"):
            levels = parse_levels(data, "ask")
            if not levels:
                return
            book.asks = levels
            book.ask_ms = local
            trigger = "wallex_ask"
        else:
            return
        book.push_ms = local
        book.pushes += 1
        self.nudge(trigger)

    # ---- seeding -------------------------------------------------------

    def seed_nobitex(self):
        payload = self.http_json(NOBITEX_REST.format(symbol=self.cfg.symbol))
        if payload.get("status") != "ok":
            raise RuntimeError(f"nobitex seed failed: {payload.get('status')}")
        book = self.books["nobitex"]
        bids = parse_levels(payload.get("bids"), "bid")
        asks = parse_levels(payload.get("asks"), "ask")
        if not bids or not asks:
            raise RuntimeError("nobitex seed had an empty side")
        local = now_ms()
        book.bids, book.asks = bids, asks
        book.bid_ms = book.ask_ms = book.push_ms = local
        try:
            book.lastupdate = int(payload.get("lastUpdate") or 0)
        except (TypeError, ValueError):
            book.lastupdate = 0
        logging.info("nobitex seeded: %d bids / %d asks", len(bids), len(asks))

    def seed_wallex(self):
        payload = self.http_json(WALLEX_REST.format(symbol=self.cfg.symbol))
        result = payload.get("result") or payload
        book = self.books["wallex"]
        local = now_ms()
        bids = parse_levels(result.get("bid"), "bid")
        asks = parse_levels(result.get("ask"), "ask")
        if bids:
            book.bids, book.bid_ms = bids, local
        if asks:
            book.asks, book.ask_ms = asks, local
        book.push_ms = local
        logging.info("wallex seeded: %d bids / %d asks", len(bids), len(asks))

    def http_json(self, url):
        request = urllib.request.Request(
            url, headers={"User-Agent": "TraderBot/Recorder-2.0.0", "Accept": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read().decode())

    # ---- socket loop ---------------------------------------------------

    async def socket_loop(self, name, url, subscribe, on_push, seed):
        delay = 1
        while True:
            book = self.books[name]
            book.up = False
            try:
                logging.info("%s connecting", name)
                async with websockets.connect(
                    url,
                    open_timeout=20,
                    ping_interval=20,
                    ping_timeout=30,
                    max_size=8 * 1024 * 1024,
                ) as ws:
                    await ws.send(json.dumps({"id": 1, "connect": {}}))
                    hello = await self.read_connect(ws)
                    if isinstance(hello, dict) and "error" in hello:
                        raise RuntimeError(hello["error"])
                    logging.info("%s connected", name)
                    for attempt in range(3):
                        try:
                            await asyncio.to_thread(seed)
                            break
                        except urllib.error.HTTPError as exc:
                            # 400/404/422 on the very first call means the venue does
                            # not know this market name; retrying cannot help.
                            if exc.code in (400, 404, 422) and attempt == 0:
                                self.fail(
                                    f"{name} rejected symbol {self.cfg.symbol!r} with "
                                    f"HTTP {exc.code}. The market name is wrong — use the "
                                    f"venue's exact symbol, e.g. BTCUSDT, not BTC."
                                )
                                return
                            logging.warning(
                                "%s REST seed failed (attempt %d/3): %s", name, attempt + 1, exc
                            )
                            if attempt == 2:
                                logging.warning(
                                    "%s running without a seed; the socket will fill the book "
                                    "on its first push", name,
                                )
                            else:
                                await asyncio.sleep(1 + attempt)
                        except Exception as exc:
                            logging.warning(
                                "%s REST seed failed (attempt %d/3): %s", name, attempt + 1, exc
                            )
                            if attempt == 2:
                                logging.warning(
                                    "%s running without a seed; the socket will fill the book "
                                    "on its first push", name,
                                )
                            else:
                                await asyncio.sleep(1 + attempt)
                    for command in subscribe:
                        await ws.send(json.dumps(command))
                    book.up = True
                    delay = 1
                    async for raw in ws:
                        if raw.strip() == "{}":
                            await ws.send("{}")
                            continue
                        for message in self.json_values(raw):
                            if not message:
                                await ws.send("{}")
                                continue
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
                book.up = False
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

    @staticmethod
    def json_values(raw):
        """One socket frame may hold several JSON values, separated or back to back."""
        decoder = json.JSONDecoder()
        text = raw.lstrip()
        values = []
        offset = 0
        while offset < len(text):
            while offset < len(text) and text[offset] in " \r\n\t":
                offset += 1
            if offset >= len(text):
                break
            value, end = decoder.raw_decode(text, offset)
            values.append(value)
            offset = end
        return values

    # ---- writing -------------------------------------------------------

    def row(self, local, trigger, slim=False):
        nobitex = self.books["nobitex"]
        wallex = self.books["wallex"]
        fee_nb, fee_wx = self.cfg.nobitex_fee, self.cfg.wallex_fee
        nb_ask, _ = best_level(nobitex.asks)
        nb_bid, _ = best_level(nobitex.bids)
        wx_ask, _ = best_level(wallex.asks)
        wx_bid, _ = best_level(wallex.bids)

        nb_to_wx = net_pct(nb_ask, wx_bid, fee_nb, fee_wx)
        wx_to_nb = net_pct(wx_ask, nb_bid, fee_wx, fee_nb)
        if nb_to_wx >= wx_to_nb:
            best_dir = "nobitex->wallex"
            buy_book, sell_book = nobitex, wallex
            buy_fee, sell_fee = fee_nb, fee_wx
        else:
            best_dir = "wallex->nobitex"
            buy_book, sell_book = wallex, nobitex
            buy_fee, sell_fee = fee_wx, fee_nb

        buy_best, buy_qty = best_level(buy_book.asks)
        sell_best, sell_qty = best_level(sell_book.bids)
        best_qty = min(buy_qty, sell_qty) if buy_qty and sell_qty else Decimal(0)

        if slim:
            # Heartbeat rows carry the nets and ages only: they exist to prove the
            # recorder is alive and to give the day a denominator, not to be read
            # for depth.
            prof_qty = prof_notional = profit = None
        else:
            prof_qty, prof_notional, profit = depth_walk(
                buy_book, sell_book, buy_fee, sell_fee, self.cfg.levels
            )
        crossed = nobitex.crossed() or wallex.crossed()

        out = {
            "ts_local_ms": local,
            "symbol": self.cfg.symbol,
            "trigger": trigger,
            "nobitex_age_ms": plain(nobitex.age_ms(local)),
            "nobitex_recv_ms": plain(nobitex.recv_ms() or None),
            "nobitex_lastupdate": plain(nobitex.lastupdate or None),
            "wallex_age_ms": plain(wallex.age_ms(local)),
            "wallex_recv_ms": plain(wallex.recv_ms() or None),
            "nobitex_levels": len(nobitex.bids) + len(nobitex.asks),
            "wallex_levels": len(wallex.bids) + len(wallex.asks),
            "nobitex_bids": "" if slim else encode_levels(nobitex.bids, self.cfg.levels),
            "nobitex_asks": "" if slim else encode_levels(nobitex.asks, self.cfg.levels),
            "wallex_bids": "" if slim else encode_levels(wallex.bids, self.cfg.levels),
            "wallex_asks": "" if slim else encode_levels(wallex.asks, self.cfg.levels),
            "net_pct_nobitex_to_wallex": plain(nb_to_wx),
            "net_pct_wallex_to_nobitex": plain(wx_to_nb),
            "best_dir": best_dir,
            "best_qty": plain(best_qty),
            "best_notional_usdt": plain(best_qty * buy_best),
            "profitable_qty": plain(prof_qty),
            "profitable_notional_usdt": plain(prof_notional),
            "profit_usdt_max": plain(profit),
            "crossed": int(crossed),
        }
        for clip in self.cfg.clip:
            value = None if slim else clip_net(
                buy_book, sell_book, Decimal(clip), buy_fee, sell_fee, self.cfg.levels
            )
            out[f"net_pct_clip_{clip}"] = plain(value)
        return out

    async def writer_loop(self):
        cfg = self.cfg
        next_report = time.monotonic() + 30
        self.last_heartbeat = time.monotonic()
        while True:
            try:
                await asyncio.wait_for(self.event.wait(), timeout=min(cfg.heartbeat, 5.0))
                trigger = self.last_trigger
                self.event.clear()
                elapsed = time.monotonic() - self.last_write
                if elapsed < cfg.min_interval:
                    await asyncio.sleep(cfg.min_interval - elapsed)
                    trigger = self.last_trigger
                    self.event.clear()
            except asyncio.TimeoutError:
                # Just a liveness tick: the periodic heartbeat below decides
                # whether a slim row is due, independently of event flow.
                trigger = None
                self.event.clear()

            local = now_ms()
            nobitex, wallex = self.books["nobitex"], self.books["wallex"]
            if not (nobitex.ready() and wallex.ready()):
                self.skipped += 1
            elif trigger is not None:
                row = self.row(local, trigger)
                if row["crossed"]:
                    self.crossed += 1

                max_net = None
                try:
                    max_net = max(Decimal(row["net_pct_nobitex_to_wallex"]),
                                  Decimal(row["net_pct_wallex_to_nobitex"]))
                except Exception:
                    pass
                above = max_net is not None and qualifies(
                    Decimal(row["net_pct_nobitex_to_wallex"]),
                    Decimal(row["net_pct_wallex_to_nobitex"]),
                    cfg.only_above,
                )

                # With --only-above, full rows are written only while a window is
                # forming or open. One extra row is written on each crossing, so
                # the window's start and end are exact, not heartbeat-rounded.
                if cfg.only_above is None or above or self.was_above:
                    self.sink.write(row)
                    self.rows += 1
                    self.was_above = above
                else:
                    self.filtered += 1
                    self.was_above = False
                self.last_write = time.monotonic()

            # Slim heartbeat: nets and ages only. Written on wall time, so a busy
            # market cannot suppress it and a quiet one cannot look like an outage.
            if time.monotonic() - self.last_heartbeat >= cfg.heartbeat:
                if nobitex.ready() and wallex.ready():
                    self.sink.write(self.row(local, "heartbeat", slim=True))
                    self.rows += 1
                self.last_heartbeat = time.monotonic()

            if time.monotonic() >= next_report:
                logging.info(
                    "rows=%d filtered=%d skipped_down=%d crossed=%d file=%s",
                    self.rows, self.filtered, self.skipped, self.crossed, self.sink.path.name,
                )
                next_report += 30

            # Nothing usable after a while usually means a wrong symbol or a dead
            # feed; exiting non-zero beats writing an empty file forever.
            if (
                self.rows == 0
                and cfg.no_data_timeout
                and time.monotonic() - self.started >= cfg.no_data_timeout
            ):
                self.fail(
                    f"no rows written in {cfg.no_data_timeout:.0f}s for symbol "
                    f"{cfg.symbol!r}: check the market name and whether both venues are up "
                    f"(skipped_down={self.skipped}, nobitex_pushes="
                    f"{self.books['nobitex'].pushes}, wallex_pushes="
                    f"{self.books['wallex'].pushes})"
                )
                return

    async def run(self):
        cfg = self.cfg
        self.sink = DailyCsv(cfg.out_dir, cfg.symbol, columns_for(cfg))
        self.sink.rotate()
        logging.info("writing %s", self.sink.path)
        loops = [
            self.socket_loop(
                "nobitex", NOBITEX_WS,
                [{"id": 2, "subscribe": {"channel": f"public:orderbook-{cfg.symbol}"}}],
                self.on_nobitex, self.seed_nobitex,
            ),
            self.socket_loop(
                "wallex", WALLEX_WS,
                [
                    {"id": 2, "subscribe": {"channel": f"orderbook:{cfg.symbol}@buyDepth"}},
                    {"id": 3, "subscribe": {"channel": f"orderbook:{cfg.symbol}@sellDepth"}},
                ],
                self.on_wallex, self.seed_wallex,
            ),
            self.writer_loop(),
        ]
        self.tasks = [asyncio.create_task(loop) for loop in loops]
        if cfg.duration:
            _done, pending = await asyncio.wait(self.tasks, timeout=cfg.duration)
            for task in pending:
                task.cancel()
            logging.info("duration reached")
        else:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.fatal:
            # A run that never wrote a row leaves only a header; do not leave that
            # behind as if it were data.
            if self.rows == 0 and self.sink.created and self.sink.path:
                self.sink.file.close()
                try:
                    self.sink.path.unlink()
                    logging.info("removed empty %s", self.sink.path)
                except OSError as exc:
                    logging.warning("could not remove %s: %s", self.sink.path, exc)
            raise SystemExit(f"fatal: {self.fatal}")


def qualifies(nb_to_wx, wx_to_nb, threshold):
    """True if EITHER direction's net exceeds the threshold.

    max(a, b) > N is exactly "a > N or b > N": one good direction is enough.
    A row is skipped only when both are at or below the floor.
    """
    if threshold is None:
        return True
    return max(nb_to_wx, wx_to_nb) > Decimal(str(threshold))


class DailyCsv:
    """Append rows to data/v2/<SYMBOL>_books_<YYYY-MM-DD>.csv, rotating at UTC midnight."""

    def __init__(self, out_dir, symbol, columns):
        self.out_dir = Path(out_dir)
        self.symbol = symbol
        self.columns = columns
        self.path = None
        self.file = None
        self.writer = None
        self.day = None
        self.created = False
        self.out_dir.mkdir(parents=True, exist_ok=True)

    def rotate(self, day=None):
        if day is None:
            day = dt.datetime.now(dt.UTC).strftime("%Y-%m-%d")
        if self.file:
            self.file.close()
        self.day = day
        self.path = self.out_dir / f"{self.symbol}_books_{day}.csv"
        new = not self.path.exists() or self.path.stat().st_size == 0
        self.created = new
        self.file = self.path.open("a", newline="", encoding="utf-8")
        self.writer = csv.DictWriter(self.file, fieldnames=self.columns)
        if new:
            self.writer.writeheader()
            self.file.flush()

    def write(self, row):
        day = dt.datetime.fromtimestamp(row["ts_local_ms"] / 1000, dt.UTC).strftime("%Y-%m-%d")
        if day != self.day:
            self.rotate(day)
        self.writer.writerow(row)
        self.file.flush()


def columns_for(cfg):
    columns = [
        "ts_local_ms", "symbol", "trigger",
        "nobitex_age_ms", "nobitex_recv_ms", "nobitex_lastupdate",
        "wallex_age_ms", "wallex_recv_ms",
        "nobitex_levels", "wallex_levels",
        "nobitex_bids", "nobitex_asks", "wallex_bids", "wallex_asks",
        "net_pct_nobitex_to_wallex", "net_pct_wallex_to_nobitex",
        "best_dir", "best_qty", "best_notional_usdt",
        "profitable_qty", "profitable_notional_usdt", "profit_usdt_max",
    ]
    columns += [f"net_pct_clip_{clip}" for clip in cfg.clip]
    columns.append("crossed")
    return columns


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Event-driven TRXUSDT book recorder (v2).")
    parser.add_argument("--symbol", default="TRXUSDT")
    parser.add_argument("--levels", type=int, default=10,
                        help="depth levels stored per side (default 10; every derived "
                             "column is computed from exactly this depth)")
    parser.add_argument("--heartbeat", type=float, default=10.0,
                        help="seconds between slim idle rows (nets only, no depth)")
    parser.add_argument("--only-above", type=float, default=None,
                        help="write full rows while EITHER direction's net is above this percent "
                             "(nb->wx OR wx->nb; only both-below is filtered). Crossings are always "
                             "recorded; heartbeats are written regardless, without depth")
    parser.add_argument("--min-interval-ms", type=int, default=20,
                        help="coalesce writes to at most one per this many ms (default 20 = 50/s)")
    parser.add_argument("--nobitex-fee", type=float, default=0.0013)
    parser.add_argument("--wallex-fee", type=float, default=0.0013,
                        help="confirmed 2026-11-29 from the public fee page: base tier, "
                             "USDT market, taker 0.13%%")
    parser.add_argument("--clip", type=levels_arg, default=[100, 500, 2000],
                        help="comma separated USDT clip sizes for VWAP net columns")
    parser.add_argument("--out-dir", default=None,
                        help="output directory (default data/v2/<SYMBOL>, so two symbols "
                             "can run at once without sharing log files)")
    parser.add_argument("--duration", type=float, default=0, help="stop after N seconds (0 = run)")
    parser.add_argument("--no-data-timeout", type=float, default=120,
                        help="exit non-zero if no row is written within this many seconds "
                             "(default 120, 0 disables)")
    cfg = parser.parse_args(argv)
    if not cfg.out_dir:
        cfg.out_dir = str(DATA_DIR / cfg.symbol)
    cfg.nobitex_fee = Decimal(str(cfg.nobitex_fee))
    cfg.wallex_fee = Decimal(str(cfg.wallex_fee))
    cfg.min_interval = cfg.min_interval_ms / 1000.0
    return cfg


def main(argv=None):
    cfg = parse_args(argv)
    out_dir = Path(cfg.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    root_handler = logging.FileHandler(out_dir / "recorder.log", encoding="utf-8")
    stream_handler = logging.StreamHandler()
    for handler in (root_handler, stream_handler):
        handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[root_handler, stream_handler])
    feed_handler = logging.FileHandler(out_dir / "feeds_debug.log", encoding="utf-8")
    feed_handler.setFormatter(formatter)
    feed_log.setLevel(logging.INFO)
    feed_log.addHandler(feed_handler)
    feed_log.propagate = False
    logging.info(
        "v2 start symbol=%s levels=%s heartbeat=%ss min_interval=%sms "
        "fees=nobitex:%s,wallex:%s clips=%s",
        cfg.symbol, cfg.levels, cfg.heartbeat, cfg.min_interval_ms,
        cfg.nobitex_fee, cfg.wallex_fee, cfg.clip,
    )
    try:
        asyncio.run(Recorder(cfg).run())
    except KeyboardInterrupt:
        logging.info("stopped")


if __name__ == "__main__":
    main()
