"""One-shot TRXUSDT trader — one signal, one attempt, full trace.

Design agreed 2026-11-30 (ROADMAP, "One-shot trade — agreed design"):

* Mode `dry` (default): detect one signal, log the orders it *would* send, exit.
  No keys, no HTTP order calls. This is the safe way to check the trigger.
* Mode `live`: place the two legs for real. Requires `--live` plus keys in the
  environment (`NOBITEX_KEY`, `NOBITEX_SECRET`, `WALLEX_KEY`).
* `--selftest`: runs the execution state machine against an in-memory venue, so
  cancel/reconcile/hedge logic is exercised without keys or network.

The order of legs is deliberate: **sell first**, on the venue showing the detached
bid. The sell price is the anomaly that can disappear; the buy venue's ask is
ordinary and, per the 2026-11-30 capture run, drifts less than the gap absorbs.

Every run writes one JSONL trace plus a printed summary.
"""

import argparse
import asyncio
import base64
import csv
import email.utils
import json
import logging
import os
import time
import urllib.error
import urllib.request
from collections import deque
from decimal import Decimal, ROUND_DOWN
from pathlib import Path

import websockets

import record_books as rb

ROOT = Path(__file__).resolve().parent
TRACE_DIR = ROOT / "data" / "oneshot"
POLL_S = 0.1
CANCEL_SETTLE_S = 0.3


# ---------------------------------------------------------------- plumbing


ORDER_TIMEOUT = 2.0  # seconds; a hung order call is worse than a failed one


def http_json(url, method="GET", payload=None, raw_body=None, headers=None, timeout=20):
    if raw_body is not None:
        data = raw_body.encode()
    elif payload is not None:
        data = json.dumps(payload).encode()
    else:
        data = None
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            pass
        raise RuntimeError(f"HTTP {exc.code} {exc.reason}: {body[:500]}") from exc


def dec(value, default=None):
    try:
        return Decimal(str(value))
    except Exception:
        return default


class Plain:
    """Normalised order state from either venue."""

    def __init__(self, filled=Decimal(0), qty=Decimal(0), avg_price=None, fee=Decimal(0), state="unknown", raw=None):
        self.filled = filled
        self.qty = qty
        self.avg_price = avg_price
        self.fee = fee
        self.state = state
        self.raw = raw or {}

    def as_dict(self):
        return {
            "filled": rb.plain(self.filled),
            "qty": rb.plain(self.qty),
            "avg_price": rb.plain(self.avg_price),
            "fee": rb.plain(self.fee),
            "state": self.state,
        }


# ---------------------------------------------------------------- venues


class NobitexVenue:
    """Nobitex spot API. Signing follows the documented scheme: Ed25519 over
    timestamp + METHOD + path + raw body, URL-safe base64. The exact private-key
    encoding shown in the panel is not documented publicly; both base64 and hex
    are tried. A 401/403 is logged with the raw response so the encoding can be
    fixed before any retry."""

    name = "nobitex"
    BASE = "https://apiv2.nobitex.ir"

    def __init__(self, key, secret, src="trx", dst="usdt", timeout=ORDER_TIMEOUT):
        self.key = key
        self.secret = secret
        self.src = src
        self.dst = dst
        self.timeout = timeout
        self._private = None
        # clientOrderId lookups only cover open orders; keep the numeric id so a
        # cancelled order can still be read.
        self.order_ids = {}

    def _private_key(self):
        if self._private is not None:
            return self._private
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        # Nobitex shows the secret as URL-safe base64: it can contain '_' and '-',
        # so the URL-safe decoder must be tried before the standard one (the
        # standard decoder silently drops those characters).
        candidates = []
        raw = self.secret.strip()
        padded = raw + "=" * (-len(raw) % 4)
        for decode in (base64.urlsafe_b64decode, base64.b64decode):
            try:
                candidates.append(decode(padded))
            except Exception:
                pass
        try:
            candidates.append(bytes.fromhex(raw))
        except Exception:
            pass
        candidates.append(raw.encode())
        for candidate in candidates:
            if len(candidate) >= 32:
                self._private = Ed25519PrivateKey.from_private_bytes(candidate[:32])
                return self._private
        raise RuntimeError("NOBITEX_SECRET is not a 32-byte Ed25519 key in URL-safe base64, base64, hex or raw form")

    def _sign(self, ts, method, path, body):
        payload = f"{ts}{method}{path}{body}".encode()
        return base64.urlsafe_b64encode(self._private_key().sign(payload)).decode()

    def _call(self, method, path, payload=None):
        body = json.dumps(payload) if payload is not None else ""
        ts = int(time.time() * 1000)
        headers = {
            "Nobitex-Key": self.key,
            "Nobitex-Timestamp": str(ts),
            "Nobitex-Signature": self._sign(ts, method, path, body),
        }
        return http_json(self.BASE + path, method, raw_body=body or None, headers=headers,
                         timeout=self.timeout)

    def place_limit(self, side, price, qty, client_id):
        body = {
            "type": side,  # buy | sell
            "execution": "limit",
            "srcCurrency": self.src,
            "dstCurrency": self.dst,
            "amount": rb.plain(qty),
            "price": rb.plain(price),
            "clientOrderId": client_id,
        }
        logging.info("nobitex place %s %s @ %s id=%s", side, qty, price, client_id)
        response = self._call("POST", "/market/orders/add", body)
        if isinstance(response, dict) and response.get("status") == "failed":
            raise RuntimeError(
                f"nobitex order rejected: {response.get('code') or ''} "
                f"{response.get('message') or response}"
            )
        order = (response or {}).get("order") or {}
        if order.get("id") is not None:
            self.order_ids[client_id] = order["id"]
        return response

    def status(self, client_id=None, order_id=None):
        body = {}
        numeric = order_id if order_id is not None else self.order_ids.get(client_id)
        if numeric is not None:
            body["id"] = numeric
        elif client_id:
            body["clientOrderId"] = client_id
        return self._call("POST", "/market/orders/status", body)

    def cancel(self, client_id=None, order_id=None):
        body = {"status": "canceled"}
        numeric = order_id if order_id is not None else self.order_ids.get(client_id)
        if numeric is not None:
            body["order"] = numeric
        elif client_id:
            body["clientOrderId"] = client_id
        return self._call("POST", "/market/orders/update-status", body)

    def balances(self):
        # Documented endpoint: POST /users/wallets/list (READ permission).
        return self._call("POST", "/users/wallets/list",
                          {"type": "spot", "includeDepositAddresses": False})

    def fee_rate(self):
        return self._call("POST", "/users/profile", {})

    def normalise(self, response):
        order = (response or {}).get("order") or {}
        filled = dec(order.get("matchedAmount"), Decimal(0)) or Decimal(0)
        qty = dec(order.get("amount"), Decimal(0)) or Decimal(0)
        return Plain(
            filled=filled,
            qty=qty,
            avg_price=dec(order.get("averagePrice")),
            fee=dec(order.get("fee"), Decimal(0)) or Decimal(0),
            state=str(order.get("status") or (response or {}).get("status") or "unknown"),
            raw=response,
        )


class WallexVenue:
    name = "wallex"
    BASE = "https://api.wallex.ir"

    def __init__(self, key, symbol="TRXUSDT", timeout=ORDER_TIMEOUT):
        self.key = key
        self.symbol = symbol
        self.timeout = timeout

    def _call(self, method, path, payload=None):
        return http_json(self.BASE + path, method, payload,
                         headers={"X-API-Key": self.key}, timeout=self.timeout)

    def place_limit(self, side, price, qty, client_id):
        body = {
            "price": rb.plain(price),
            "quantity": rb.plain(qty),
            "side": side.upper(),  # BUY | SELL
            "symbol": self.symbol,
            "type": "LIMIT",
            "client_id": client_id,
        }
        logging.info("wallex place %s %s @ %s id=%s", side, qty, price, client_id)
        return self._call("POST", "/v1/account/orders", body)

    def status(self, client_id=None, order_id=None):
        return self._call("GET", f"/v1/account/orders/{client_id}")

    def cancel(self, client_id=None, order_id=None):
        return self._call("DELETE", f"/v1/account/orders/{client_id}")

    def balances(self):
        return self._call("GET", "/v1/account/balances")

    def fee_rate(self):
        return self._call("GET", "/v1/account/fee")

    def normalise(self, response):
        order = (response or {}).get("result") or (response or {})
        if isinstance(order, list):
            order = order[0] if order else {}
        filled = dec(order.get("executedQty"), Decimal(0)) or Decimal(0)
        qty = dec(order.get("origQty"), Decimal(0)) or Decimal(0)
        return Plain(
            filled=filled,
            qty=qty,
            avg_price=dec(order.get("executedPrice")),
            fee=dec(order.get("fee"), Decimal(0)) or Decimal(0),
            state=str(order.get("status") or "unknown"),
            raw=response,
        )


class FakeVenue:
    """In-memory venue for --selftest. `script` maps placing index to fill qty."""

    name = "fake"

    def __init__(self, side, price, qty, fills, reject=False):
        self.side = side
        self.price = price
        self.qty = qty
        self.fills = list(fills)
        self.reject = reject
        self.placed = []
        self.cancelled = []
        self.filled = Decimal(0)
        self.state = "New"
        self.asks = price
        self.bids = price

    def place_limit(self, side, price, qty, client_id):
        if self.reject:
            raise RuntimeError("HTTP 400 rejected (selftest)")
        self.placed.append({"side": side, "price": rb.plain(price), "qty": rb.plain(qty), "id": client_id})
        take = self.fills.pop(0) if self.fills else Decimal(0)
        self.filled = min(take, qty)
        self.state = "Done" if self.filled == qty else ("Canceled" if self.filled == 0 else "Active")
        return {"fake": True}

    def status(self, client_id=None, order_id=None):
        return {"fake": True}

    def cancel(self, client_id=None, order_id=None):
        self.cancelled.append(client_id)
        if self.state != "Done":
            self.state = "Canceled"
        return {"fake": True}

    def balances(self):
        return {}

    def fee_rate(self):
        return {}

    def normalise(self, response):
        return Plain(filled=self.filled, qty=self.qty, avg_price=self.price, fee=Decimal(0), state=self.state)


class PaperVenue:
    """Live-book paper venue: same interface, fills simulated against the real book.

    A sell limit fills only against bids at or above its price, in the same
    best-price order a matching engine would use; a buy limit against asks at or
    below it. Fills accumulate across polls (so partial fills are real), and the
    state reports `Done` only when the order is completely filled.
    """

    def __init__(self, name, book, fee):
        self.name = name
        self.book = book
        self.fee = fee
        self.orders = {}

    def place_limit(self, side, price, qty, client_id):
        self.orders[client_id] = {
            "side": side, "price": price, "qty": qty, "filled": Decimal(0), "state": "Active",
        }
        logging.info("paper %s place %s %s @ %s", self.name, side, qty, price)
        return {"paper": True, "client_id": client_id}

    def _match(self, order):
        levels = self.book.bids if order["side"] == "sell" else self.book.asks
        remaining = order["qty"] - order["filled"]
        took = Decimal(0)
        for level_price, available in levels:
            if order["side"] == "sell" and level_price < order["price"]:
                break
            if order["side"] == "buy" and level_price > order["price"]:
                break
            take = min(available, remaining - took)
            if take <= 0:
                break
            took += take
            if took >= remaining:
                break
        order["filled"] += took
        if order["filled"] >= order["qty"]:
            order["state"] = "Done"

    def status(self, client_id=None, order_id=None):
        order = self.orders.get(client_id)
        if order:
            self._match(order)
        return {"paper": True, "client_id": client_id}

    def cancel(self, client_id=None, order_id=None):
        order = self.orders.get(client_id)
        if order and order["state"] != "Done":
            order["state"] = "Canceled"
        return {"paper": True, "client_id": client_id}

    def balances(self):
        return {}

    def fee_rate(self):
        return {}

    def normalise(self, response):
        order = self.orders.get(response.get("client_id")) if isinstance(response, dict) else None
        if not order:
            return Plain(state="unknown", raw=response)
        return Plain(
            filled=order["filled"], qty=order["qty"], avg_price=order["price"],
            fee=order["filled"] * order["price"] * self.fee, state=order["state"], raw=response,
        )


# ---------------------------------------------------------------- executor


class BookTape:
    """Continuous book recording for one run, in four phases.

    Rows are written whenever either book changes (coalesced), so the file is a
    faithful tape of what the bot saw. `phase` marks where in the run each row
    belongs: `pre` while waiting, `signal` at the trigger, `trade` while orders
    are in flight, `post` for --tape-after seconds after the result. That makes
    the trade analysable afterwards against the same columns the recorder uses.
    """

    COLUMNS = [
        "ts_local_ms", "run_id", "phase", "trigger", "symbol",
        "nobitex_age_ms", "wallex_age_ms", "nobitex_levels", "wallex_levels",
        "nobitex_bids", "nobitex_asks", "wallex_bids", "wallex_asks",
        "net_pct_nobitex_to_wallex", "net_pct_wallex_to_nobitex",
        "best_dir", "best_qty", "best_notional_usdt",
        "profit_usdt_max", "net_pct_clip_500", "crossed",
    ]

    def __init__(self, path, cfg, run_id, depth=5):
        self.cfg = cfg
        self.run_id = run_id
        self.depth = depth
        self.file = path.open("w", newline="", encoding="utf-8")
        self.writer = csv.DictWriter(self.file, fieldnames=self.COLUMNS)
        self.writer.writeheader()
        self.file.flush()
        self.event = asyncio.Event()
        self.last = 0.0
        self.phase = "pre"
        self.trigger = "start"
        self.closed = False
        self.stop_at = None
        # While waiting there is no CSV write; rows are held here and flushed the
        # moment a signal arrives (or at close), so the run always has the
        # seconds before the trigger on file.
        self.buffer = deque()
        self.books = None

    def nudge(self, trigger, phase=None):
        changed = phase is not None and phase != self.phase
        if phase:
            self.phase = phase
        self.trigger = trigger
        self.event.set()
        if changed:
            # Phase transitions can be milliseconds apart (signal -> trade); a
            # coalesced write would lose the marker, so write it now.
            self._marker()

    def _marker(self):
        if self.closed or self.books is None:
            return
        try:
            while self.buffer:
                self.writer.writerow(self.buffer.popleft())
            self.writer.writerow(self.row(self.books))
            self.file.flush()
            self.last = time.monotonic()
        except Exception as exc:  # never let a tape write kill the trade
            logging.warning("tape marker failed: %s", exc)

    def row(self, books):
        cfg = self.cfg
        nb, wx = books["nobitex"], books["wallex"]
        local = rb.now_ms()
        n2w = w2n = None
        best_dir = ""
        best_qty = best_notional = profit = clip = None
        crossed = 0
        if nb.ready() and wx.ready():
            n2w = rb.net_pct(nb.asks[0][0], wx.bids[0][0], cfg.nobitex_fee, cfg.wallex_fee)
            w2n = rb.net_pct(wx.asks[0][0], nb.bids[0][0], cfg.wallex_fee, cfg.nobitex_fee)
            if n2w >= w2n:
                best_dir = "nobitex->wallex"
                buy_book, sell_book = nb, wx
                buy_fee, sell_fee = cfg.nobitex_fee, cfg.wallex_fee
            else:
                best_dir = "wallex->nobitex"
                buy_book, sell_book = wx, nb
                buy_fee, sell_fee = cfg.wallex_fee, cfg.nobitex_fee
            _, _, profit = rb.depth_walk(buy_book, sell_book, buy_fee, sell_fee, self.depth)
            best_qty = min(buy_book.asks[0][1], sell_book.bids[0][1])
            best_notional = best_qty * buy_book.asks[0][0]
            clip = rb.clip_net(buy_book, sell_book, Decimal(500), buy_fee, sell_fee, self.depth)
            crossed = int(nb.crossed() or wx.crossed())
        return {
            "ts_local_ms": local, "run_id": self.run_id, "phase": self.phase,
            "trigger": self.trigger, "symbol": cfg.symbol,
            "nobitex_age_ms": rb.plain(nb.age_ms(local)),
            "wallex_age_ms": rb.plain(wx.age_ms(local)),
            "nobitex_levels": len(nb.bids) + len(nb.asks),
            "wallex_levels": len(wx.bids) + len(wx.asks),
            "nobitex_bids": rb.encode_levels(nb.bids, self.depth),
            "nobitex_asks": rb.encode_levels(nb.asks, self.depth),
            "wallex_bids": rb.encode_levels(wx.bids, self.depth),
            "wallex_asks": rb.encode_levels(wx.asks, self.depth),
            "net_pct_nobitex_to_wallex": rb.plain(n2w),
            "net_pct_wallex_to_nobitex": rb.plain(w2n),
            "best_dir": best_dir, "best_qty": rb.plain(best_qty),
            "best_notional_usdt": rb.plain(best_notional),
            "profit_usdt_max": rb.plain(profit), "net_pct_clip_500": rb.plain(clip),
            "crossed": crossed,
        }

    async def loop(self, books, min_interval=0.05):
        self.books = books
        while not self.closed:
            try:
                await asyncio.wait_for(self.event.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
            self.event.clear()
            wait = self.last + min_interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            if self.closed:
                break
            row = self.row(books)
            if self.phase == "pre":
                self.buffer.append(row)
                horizon = rb.now_ms() - int(self.cfg.tape_pre * 1000)
                while self.buffer and int(self.buffer[0]["ts_local_ms"]) < horizon:
                    self.buffer.popleft()
                self.last = time.monotonic()
                continue
            while self.buffer:
                self.writer.writerow(self.buffer.popleft())
            self.writer.writerow(row)
            self.file.flush()
            self.last = time.monotonic()
            if self.stop_at and time.monotonic() >= self.stop_at:
                self.close()
                break

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                while self.buffer:
                    self.writer.writerow(self.buffer.popleft())
                self.file.flush()
                self.file.close()
            except Exception:
                pass


class OneShot:
    def __init__(self, cfg, venues=None):
        self.cfg = cfg
        self.venues = venues or {}
        self.run_id = format(int(time.time()) % 10**6, "06d")
        # Every order gets a fresh client id (see client_id()); exchanges keep
        # old orders under their id, so reusing one makes status return a past fill.
        self.cid_seq = 0
        self.books = {"nobitex": rb.Book("nobitex"), "wallex": rb.Book("wallex")}
        self.trace = None
        self.tape = None
        self.run_dir = None
        self.refusals = 0
        # Balances are read at startup and refreshed in the background. The signal
        # path must never wait on two REST calls while a 0.2 s window is open.
        self.balances = {}
        self.balances_at = 0.0
        self.result = {"send": [], "polls": [], "fills": [], "cancels": [], "hedge": None}

    # ---- trace ------------------------------------------------------

    def emit(self, record):
        record["ts_local_ms"] = rb.now_ms()
        self.trace.write(json.dumps(record, default=str) + "\n")
        self.trace.flush()

    # ---- market data ------------------------------------------------

    def seed(self, book, url, kind):
        request = urllib.request.Request(
            url, headers={"User-Agent": "TraderBot/OneShot-1.0.0", "Accept": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode())
        if kind == "nobitex":
            bids, asks = rb.parse_levels(payload.get("bids"), "bid"), rb.parse_levels(payload.get("asks"), "ask")
        else:
            result = payload.get("result") or payload
            bids, asks = rb.parse_levels(result.get("bid"), "bid"), rb.parse_levels(result.get("ask"), "ask")
        local = rb.now_ms()
        if bids:
            book.bids, book.bid_ms = bids, local
        if asks:
            book.asks, book.ask_ms = asks, local

    def on_nobitex(self, _channel, data):
        if not isinstance(data, dict):
            return
        book = self.books["nobitex"]
        bids, asks = rb.parse_levels(data.get("bids"), "bid"), rb.parse_levels(data.get("asks"), "ask")
        if not bids or not asks:
            return
        local = rb.now_ms()
        book.bids, book.asks, book.bid_ms, book.ask_ms, book.up = bids, asks, local, local, True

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
            try:
                async with websockets.connect(
                    url, open_timeout=20, ping_interval=20, ping_timeout=30, max_size=8 * 1024 * 1024
                ) as ws:
                    await ws.send(json.dumps({"id": 1, "connect": {}}))
                    await self.read_connect(ws)
                    for attempt in range(3):
                        try:
                            await asyncio.to_thread(self.seed, self.books[name], seed_url, kind)
                            break
                        except Exception as exc:
                            logging.warning("%s seed failed (%d/3): %s", name, attempt + 1, exc)
                            await asyncio.sleep(1 + attempt)
                    for command in subscribe:
                        await ws.send(json.dumps(command))
                    self.books[name].up = True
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
                            channel_name = push.get("channel", "")
                            on_push(channel_name, data)
                            if self.tape:
                                self.tape.nudge(channel_name)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logging.warning("%s disconnected: %s", name, exc)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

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

    # ---- signal -----------------------------------------------------

    def signal(self):
        """Evaluate the rule once. Returns (signal, reason, near_miss).

        Fairness matters here: net is computed before the freshness gate, so a
        stale book can never hide a qualifying spread. When net and profit pass
        but the age gate vetoes it, the returned `near_miss` says so, and the
        caller logs it instead of failing silently.
        """
        cfg = self.cfg
        nobitex, wallex = self.books["nobitex"], self.books["wallex"]
        now = rb.now_ms()
        if not (nobitex.ready() and wallex.ready()):
            return None, "book not ready", None
        if nobitex.crossed() or wallex.crossed():
            return None, "crossed book", None

        fee_nb, fee_wx = cfg.nobitex_fee, cfg.wallex_fee
        nb_ask, nb_ask_qty = nobitex.asks[0]
        nb_bid, nb_bid_qty = nobitex.bids[0]
        wx_ask, wx_ask_qty = wallex.asks[0]
        wx_bid, wx_bid_qty = wallex.bids[0]
        n2w = rb.net_pct(nb_ask, wx_bid, fee_nb, fee_wx)
        w2n = rb.net_pct(wx_ask, nb_bid, fee_wx, fee_nb)

        if cfg.direction == "nobitex->wallex":
            choose_n2w = True
        elif cfg.direction == "wallex->nobitex":
            choose_n2w = False
        else:
            choose_n2w = n2w >= w2n

        if choose_n2w:
            direction, buy_venue, sell_venue = "nobitex->wallex", "nobitex", "wallex"
            buy_price, buy_qty, sell_price, sell_qty = nb_ask, nb_ask_qty, wx_bid, wx_bid_qty
            net, fee_buy, fee_sell = n2w, fee_nb, fee_wx
        else:
            direction, buy_venue, sell_venue = "wallex->nobitex", "wallex", "nobitex"
            buy_price, buy_qty, sell_price, sell_qty = wx_ask, wx_ask_qty, nb_bid, nb_bid_qty
            net, fee_buy, fee_sell = w2n, fee_wx, fee_nb

        step = cfg.qty_step
        size = min(buy_qty, sell_qty)
        size = (size / step).to_integral_value(rounding=ROUND_DOWN) * step
        cap_size = (cfg.max_notional / buy_price / step).to_integral_value(rounding=ROUND_DOWN) * step
        size = min(size, cap_size)
        # Cap by what the cache says is funded, so a size we cannot pay for is
        # never selected. The exchange still enforces this at placement.
        sell_have = self.cached_balance(sell_venue, cfg.src_asset)
        if sell_have is not None:
            affordable = (sell_have / Decimal("1.01") / step).to_integral_value(rounding=ROUND_DOWN) * step
            size = min(size, affordable)
        buy_have = self.cached_balance(buy_venue, cfg.dst_asset)
        if buy_have is not None:
            affordable = (buy_have / buy_price / Decimal("1.01") / step).to_integral_value(rounding=ROUND_DOWN) * step
            size = min(size, affordable)
        # Profit must be in USDT: size is in TRX, so multiply by the buy price.
        # Dividing coin units by 100 overstates profit by 1/price (~3.4x for TRX).
        profit = size * buy_price * net / Decimal(100) if size > 0 else Decimal(0)
        near = {
            "direction": direction,
            "net_pct": net,
            "size": size,
            "notional_usdt": size * buy_price,
            "profit_usdt": profit,
        }
        if net < cfg.net_min:
            # Log the near misses, or a run 3 bp short of the trigger looks dead.
            net_min = Decimal(str(cfg.net_min))
            close = cfg.near_margin > 0 and net >= net_min - Decimal(str(cfg.near_margin))
            reason = (f"net {net:+.4f}% needs {cfg.net_min}% ({net - net_min:+.4f} short), "
                      f"profit ${profit:.4f} on {size} TRX")
            return None, "net", ({**near, "reason": reason} if close else None)
        if size <= 0:
            return None, "no size", {**near, "reason": f"net {net:+.4f}% but no size"}
        if profit < cfg.profit_min:
            return None, "profit", {
                **near,
                "reason": (f"net {net:+.4f}% ok, but profit ${profit:.4f} < ${cfg.profit_min} "
                           f"at {size} TRX (${size * buy_price:.2f})"),
            }

        for name, book in (("nobitex", nobitex), ("wallex", wallex)):
            age = book.age_ms(now)
            if age is None or age > cfg.max_age_ms:
                return None, "age", {
                    **near,
                    "reason": (f"net {net:+.4f}%, profit ${profit:.4f}, {size} TRX BUT "
                               f"{name} book age {age}ms > {cfg.max_age_ms}ms"),
                }

        return {
            "direction": direction,
            "buy_venue": buy_venue,
            "sell_venue": sell_venue,
            "buy_price": buy_price,
            "sell_price": sell_price,
            "size": size,
            "notional_usdt": size * buy_price,
            "net_pct": net,
            "profit_usdt": profit,
            "breakeven_buy": sell_price * (1 - fee_sell) / (1 + fee_buy),
        }, "ok", None

    # ---- order helpers ----------------------------------------------

    async def await_fill(self, venue, client_id, seconds):
        """Poll until filled or the deadline. A network error is retried, not raised:
        crashing while an order may be live is far worse than a late answer."""
        end = time.monotonic() + seconds
        last = Plain(state="unknown")
        while time.monotonic() < end:
            started = time.monotonic()
            try:
                response = await asyncio.to_thread(venue.status, client_id)
                last = venue.normalise(response)
                self.emit({"event": "poll", "venue": venue.name, "client_id": client_id,
                           "state": last.as_dict(), "raw": response,
                           "call_ms": round((time.monotonic() - started) * 1000)})
                self.result["polls"].append({"venue": venue.name, "state": last.state,
                                             "filled": rb.plain(last.filled)})
            except Exception as exc:
                logging.warning("%s status poll failed: %s (state stays %s)",
                                venue.name, exc, last.state)
                self.emit({"event": "poll_error", "venue": venue.name,
                           "client_id": client_id, "error": str(exc),
                           "call_ms": round((time.monotonic() - started) * 1000)})
            if last.filled >= last.qty and last.qty > 0:
                break
            await asyncio.sleep(max(0.0, min(POLL_S, end - time.monotonic())))
        return last

    async def settle(self, venue, client_id, seconds):
        """Cancel any remainder, wait, then read the final state."""
        try:
            response = await asyncio.to_thread(venue.cancel, client_id)
            self.emit({"event": "cancel", "venue": venue.name, "client_id": client_id, "raw": response})
            self.result["cancels"].append({"venue": venue.name, "raw_state": str(response)[:300]})
        except Exception as exc:
            logging.warning("%s cancel %s failed: %s", venue.name, client_id, exc)
            self.emit({"event": "cancel_error", "venue": venue.name, "client_id": client_id, "error": str(exc)})
        await asyncio.sleep(seconds)
        try:
            response = await asyncio.to_thread(venue.status, client_id)
        except Exception as exc:
            logging.warning("%s final status after cancel failed: %s", venue.name, exc)
            self.emit({"event": "final_error", "venue": venue.name,
                       "client_id": client_id, "error": str(exc)})
            return Plain(state="unknown")
        final = venue.normalise(response)
        self.emit({"event": "final", "venue": venue.name, "client_id": client_id,
                   "state": final.as_dict(), "raw": response})
        return final

    def client_id(self, venue_name, tag):
        # Unique per placement: a long-lived trader makes many attempts in one
        # run, and a reused id made Wallex return the Dec-20 fill as a Dec-26
        # fill (7 TRX "sold" that never traded).
        self.cid_seq += 1
        uniq = f"{int(time.time() * 1000)}{self.cid_seq:02d}"
        if venue_name == "wallex":
            return f"os_{self.run_id}_{uniq}_{tag}"
        return f"os-{self.run_id}-{uniq}-{tag}"

    # ---- balance preflight -------------------------------------------

    @staticmethod
    def _find_balance(payload, asset):
        """Read one asset balance from either venue's verified wallet shape.

        Nobitex  POST /users/wallets/list -> {"wallets": [{"currency": "usdt",
                 "balance": "0", "blockedBalance": "0"}, ...]}
                 (older /v2 shape was a dict keyed by currency; both handled)
        Wallex   GET /v1/account/balances -> {"result": {"balances": {"USDT":
                 {"asset": "USDT", "value": "0", "locked": "0"}}}}

        Returns None if the shape is unknown, which the caller treats as a refusal.
        """
        target = asset.upper()
        wallets = payload.get("wallets") if isinstance(payload, dict) else None

        def pick(entry):
            if not isinstance(entry, dict):
                return None
            for field in ("balance", "available", "value", "free"):
                if entry.get(field) is not None:
                    return dec(entry[field])
            return None

        if isinstance(wallets, list):
            for entry in wallets:
                if str(entry.get("currency") or entry.get("asset") or "").upper() == target:
                    return pick(entry)
        if isinstance(wallets, dict):
            entry = wallets.get(target) or wallets.get(asset) or wallets.get(target.lower())
            if entry is not None:
                return pick(entry)

        result = payload.get("result") if isinstance(payload, dict) else payload
        if isinstance(result, dict):
            balances = result.get("balances")
            if isinstance(balances, dict):
                entry = balances.get(target)
                if entry is not None:
                    return pick(entry)
            if isinstance(balances, list):
                for entry in balances:
                    if str(entry.get("asset") or entry.get("currency") or "").upper() == target:
                        return pick(entry)
        return None

    def cached_balance(self, venue, asset):
        payload = self.balances.get(venue)
        if payload is None:
            return None
        return self._find_balance(payload, asset)

    def measure_skew(self):
        """Seconds the local clock is behind (+) or ahead of (-) the server.

        Nobitex rejects a signature whose timestamp is outside its tolerance, so a
        drifting clock silently breaks every signed call. Measured from the Date
        header of a public request.
        """
        request = urllib.request.Request(
            rb.NOBITEX_REST.format(symbol=self.cfg.symbol),
            headers={"User-Agent": "TraderBot/OneShot-1.0.0"},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            date = response.headers.get("Date")
        if not date:
            return None
        server = email.utils.parsedate_to_datetime(date).timestamp()
        return time.time() - server

    async def refresh_balances(self):
        """Read both wallets. Called at startup and periodically, never at a signal."""
        ok = True
        for name, venue in self.venues.items():
            if not hasattr(venue, "balances") or isinstance(venue, (PaperVenue, FakeVenue)):
                continue
            for attempt in range(3):
                try:
                    payload = await asyncio.to_thread(venue.balances)
                    self.balances[name] = payload
                    logging.info("balances refreshed for %s", name)
                    break
                except Exception as exc:
                    logging.warning("balance refresh %s failed (%d/3): %s",
                                    name, attempt + 1, exc)
                    if attempt < 2:
                        await asyncio.sleep(0.3 * (attempt + 1))
            else:
                ok = False
        if ok:
            self.balances_at = time.monotonic()
        return ok

    async def balance_loop(self):
        while True:
            await asyncio.sleep(self.cfg.balance_refresh)
            await self.refresh_balances()

    def preflight(self, sig):
        """Check the cached balances. No network: the window is already open."""
        cfg = self.cfg
        if cfg.skip_balance_check:
            logging.warning("balance preflight skipped by flag; verify balances manually")
            return None
        if not self.balances:
            return "no cached balances (live runs fetch them at startup)"
        need = {
            (sig["sell_venue"], cfg.src_asset): sig["size"] * Decimal("1.01"),
            (sig["buy_venue"], cfg.dst_asset): sig["size"] * sig["buy_price"] * Decimal("1.01"),
        }
        age = time.monotonic() - self.balances_at if self.balances_at else None
        if age is not None and age > cfg.balance_max_age:
            logging.warning("balance cache is %.0f s old; the exchange will reject an "
                            "unfunded leg if it has gone stale", age)
        for (venue_name, asset), required in need.items():
            have = self.cached_balance(venue_name, asset)
            self.emit({"event": "balance_cached", "venue": venue_name, "asset": asset,
                       "have": rb.plain(have), "need": rb.plain(required),
                       "cache_age_s": round(age, 1) if age is not None else None})
            if have is None:
                return f"no cached {asset} balance for {venue_name}"
            if have < required:
                return f"{venue_name} {asset} {have} below required {required}"
        return None

    # ---- execution ---------------------------------------------------

    async def _place(self, venue, side, price, qty, client_id, leg):
        """Place one leg. Returns the raw ack, or None if it was rejected."""
        started = time.monotonic()
        try:
            ack = await asyncio.to_thread(venue.place_limit, side, price, qty, client_id)
        except Exception as exc:
            logging.error("%s placement on %s failed: %s", leg, venue.name, exc)
            self.emit({"event": "place_error", "leg": leg, "venue": venue.name, "error": str(exc),
                       "call_ms": round((time.monotonic() - started) * 1000)})
            # A client-side timeout does NOT mean the exchange rejected it: the
            # request may have been accepted and only the reply lost. Probe for
            # the order before assuming nothing exists.
            try:
                state = venue.normalise(venue.status(client_id))
                if state.qty and state.qty != Decimal(str(qty)):
                    raise RuntimeError(
                        f"order {client_id} has qty {state.qty}, expected {qty}; stale order?"
                    )
                logging.warning("%s %s errored but the order exists (%s) — treating as placed",
                                leg, venue.name, state.state)
                self.emit({"event": "place_ambiguous", "leg": leg, "venue": venue.name,
                           "state": state.as_dict()})
                return {"ambiguous": True, "state": state.as_dict()}
            except Exception as probe_exc:
                # Not confirmed and not found: try to cancel any orphan, then give up.
                try:
                    venue.cancel(client_id)
                    logging.warning("%s %s placement errored; cancel sent for %s",
                                    leg, venue.name, client_id)
                    self.emit({"event": "place_error_cancelled", "leg": leg,
                               "venue": venue.name, "client_id": client_id})
                except Exception:
                    logging.error("COULD NOT CONFIRM OR CANCEL %s on %s (%s) — check the "
                                  "exchange by hand", client_id, venue.name, probe_exc)
                    self.emit({"event": "place_unknown", "leg": leg, "venue": venue.name,
                               "client_id": client_id})
                return None
        self.emit({"event": f"place_{leg}", "venue": venue.name, "price": rb.plain(price),
                   "qty": rb.plain(qty), "client_id": client_id, "raw": ack,
                   "call_ms": round((time.monotonic() - started) * 1000)})
        self.result["send"].append({"leg": leg, "venue": venue.name,
                                    "price": rb.plain(price), "qty": rb.plain(qty)})
        return ack

    async def _settle_if_open(self, venue, client_id, state):
        """Cancel any remainder (or anything unknown), then re-read."""
        if state.state == "unknown" or (state.qty > 0 and state.filled < state.qty):
            return await self.settle(venue, client_id, CANCEL_SETTLE_S)
        return state

    async def execute(self, sig):
        reason = self.preflight(sig)
        if reason:
            logging.error("preflight refused: %s", reason)
            return {"outcome": "refused", "reason": reason}
        if self.cfg.legs == "concurrent":
            return await self._concurrent(sig)
        return await self._sequential(sig)

    def buy_limit_price(self, sig):
        """Price for the buy leg.

        A profitable trade is capped at break-even. A negative-net rebalancer
        must be allowed to lose up to its floor: its break-even price is below
        the ask, so a limit at that price is not marketable and Wallex rejects
        it with HTTP 422. For a loss-making rebalancer, use the measured ask.
        """
        if sig.get("net_pct", Decimal(0)) < 0:
            return sig["buy_price"]
        return min(sig["buy_price"] * (1 + self.cfg.slippage), sig["breakeven_buy"])

    async def _sequential(self, sig):
        cfg = self.cfg
        sell_v = self.venues[sig["sell_venue"]]
        buy_v = self.venues[sig["buy_venue"]]
        size = sig["size"]

        sell_id = self.client_id(sig["sell_venue"], "s")
        if await self._place(sell_v, "sell", sig["sell_price"], size, sell_id, "sell") is None:
            # Nothing rests yet, so this is a clean abort.
            return {"outcome": "no_fill", "error": "sell placement rejected"}
        sell_state = await self.await_fill(sell_v, sell_id, cfg.deadline_s)
        sell_state = await self._settle_if_open(sell_v, sell_id, sell_state)
        if sell_state.state == "unknown":
            logging.error("sell order state unknown even after a cancel attempt; "
                          "check the exchange by hand before the next run")
            return {"outcome": "no_fill", "error": "sell state unknown after cancel attempt",
                    "client_id": sell_id}
        if sell_state.filled <= 0:
            logging.warning("no sell fill; stopping without a buy leg")
            return {"outcome": "no_fill", "filled_sell": "0"}

        # The buy is sized to what actually filled, and capped at break-even
        # (or priced at the ask when the rebalancer is allowed to lose).
        limit_price = self.buy_limit_price(sig)
        buy_id = self.client_id(sig["buy_venue"], "b")
        if await self._place(buy_v, "buy", limit_price, sell_state.filled, buy_id, "buy") is None:
            # The sell is already filled: hedge it rather than abort.
            logging.error("buy rejected after the sell filled; hedging the exposure")
            buy_state = Plain(state="rejected")
        else:
            buy_state = await self.await_fill(buy_v, buy_id, cfg.deadline_s)
            buy_state = await self._settle_if_open(buy_v, buy_id, buy_state)
        return await self._finish(sig, sell_state, buy_state)

    async def _concurrent(self, sig):
        """Both legs in flight at once. Same pre-computed size; reconcile after.

        The point is latency: the first real trade took 19 s between legs because
        every REST call took 5-11 s. Firing both at once removes that staggered
        exposure. The cost is that neither leg can be sized to the other's fill,
        so a partial fill leaves an imbalance for the hedge to close - in either
        direction.
        """
        cfg = self.cfg
        sell_v = self.venues[sig["sell_venue"]]
        buy_v = self.venues[sig["buy_venue"]]
        size = sig["size"]
        limit_buy = self.buy_limit_price(sig)
        sell_id = self.client_id(sig["sell_venue"], "s")
        buy_id = self.client_id(sig["buy_venue"], "b")

        sell_ack, buy_ack = await asyncio.gather(
            self._place(sell_v, "sell", sig["sell_price"], size, sell_id, "sell"),
            self._place(buy_v, "buy", limit_buy, size, buy_id, "buy"),
        )
        if sell_ack is None and buy_ack is None:
            return {"outcome": "no_fill", "error": "both placements rejected"}

        async def rejected():
            return Plain(state="rejected")

        sell_state, buy_state = await asyncio.gather(
            self.await_fill(sell_v, sell_id, cfg.deadline_s) if sell_ack is not None else rejected(),
            self.await_fill(buy_v, buy_id, cfg.deadline_s) if buy_ack is not None else rejected(),
        )
        if sell_ack is not None:
            sell_state = await self._settle_if_open(sell_v, sell_id, sell_state)
        if buy_ack is not None:
            buy_state = await self._settle_if_open(buy_v, buy_id, buy_state)

        if sell_state.state == "unknown" or buy_state.state == "unknown":
            logging.error("order state unknown after concurrent placement; not hedging blind — "
                          "reconcile by hand (the next live run will refuse until you do)")
            self.emit({"event": "unknown_state", "sell": sell_state.state,
                       "buy": buy_state.state})
            return {"outcome": "captured_unbalanced",
                    "filled_sell": rb.plain(sell_state.filled),
                    "filled_buy": rb.plain(buy_state.filled),
                    "unhedged_qty": "unknown",
                    "error": "state unknown; not hedging blind"}
        return await self._finish(sig, sell_state, buy_state)

    async def _finish(self, sig, sell_state, buy_state):
        """Reconcile both directions, then report PnL on the matched quantity."""
        cfg = self.cfg
        fee_b = cfg.nobitex_fee if sig["buy_venue"] == "nobitex" else cfg.wallex_fee
        fee_s = cfg.nobitex_fee if sig["sell_venue"] == "nobitex" else cfg.wallex_fee
        filled_sell = sell_state.filled
        filled_buy = buy_state.filled

        cash_in = Decimal(0)
        cash_out = Decimal(0)
        if sell_state.avg_price and filled_sell > 0:
            cash_in += filled_sell * sell_state.avg_price * (1 - fee_s)
        if buy_state.avg_price and filled_buy > 0:
            cash_out += filled_buy * buy_state.avg_price * (1 + fee_b)

        hedge = None
        short = filled_sell - filled_buy
        long_excess = filled_buy - filled_sell

        if short > 0:
            # Covering a short means BUYING back. Two venues can sell us that
            # quantity: the original buy venue or the sell venue, both at their
            # asks. Take the cheaper all-in price.
            buy_ask = self.books[sig["buy_venue"]].asks[0][0] if self.books[sig["buy_venue"]].asks else None
            sell_ask = self.books[sig["sell_venue"]].asks[0][0] if self.books[sig["sell_venue"]].asks else None
            complete_cost = buy_ask * (1 + fee_b) if buy_ask else None
            unwind_cost = sell_ask * (1 + fee_s) if sell_ask else None
            choice = None
            if complete_cost is not None and (unwind_cost is None or complete_cost <= unwind_cost):
                choice = ("complete_on_buy_venue", sig["buy_venue"], buy_ask)
            elif unwind_cost is not None:
                choice = ("unwind_on_sell_venue", sig["sell_venue"], sell_ask)
            hedge = {"kind": "short", "qty": rb.plain(short),
                     "buy_venue_ask": rb.plain(buy_ask), "sell_venue_ask": rb.plain(sell_ask),
                     "complete_cost_per_unit": rb.plain(complete_cost),
                     "unwind_cost_per_unit": rb.plain(unwind_cost),
                     "chosen": choice[0] if choice else None,
                     "hedged_qty": "0", "still_short": rb.plain(short)}
            if (cfg.live or cfg.paper) and choice:
                label, venue_name, price = choice
                venue = self.venues[venue_name]
                repair_id = self.client_id(venue_name, "h")
                if await self._place(venue, "buy", price, short, repair_id, "hedge_buy") is None:
                    logging.error("HEDGE PLACEMENT FAILED (short %s) — reconcile by hand", short)
                    self.result["hedge"] = hedge
                    return {"outcome": "captured_unbalanced", "filled_sell": rb.plain(filled_sell),
                            "filled_buy": rb.plain(filled_buy), "unhedged_qty": rb.plain(short),
                            "error": "hedge placement failed"}
                repair = await self.await_fill(venue, repair_id, cfg.deadline_s)
                repair = await self._settle_if_open(venue, repair_id, repair)
                covered = min(short, repair.filled)
                if venue_name == sig["buy_venue"]:
                    filled_buy += covered
                else:
                    filled_sell -= covered
                cash_out += covered * (repair.avg_price or price) * (
                    1 + (fee_b if venue_name == sig["buy_venue"] else fee_s))
                hedge["hedged_qty"] = rb.plain(covered)
                hedge["still_short"] = rb.plain(max(Decimal(0), filled_sell - filled_buy))

        elif long_excess > 0:
            # Concurrent legs can over-buy: sell the excess back where the bid is
            # best, after fees.
            buy_bid = self.books[sig["buy_venue"]].bids[0][0] if self.books[sig["buy_venue"]].bids else None
            sell_bid = self.books[sig["sell_venue"]].bids[0][0] if self.books[sig["sell_venue"]].bids else None
            proceeds_buy = buy_bid * (1 - fee_b) if buy_bid else None
            proceeds_sell = sell_bid * (1 - fee_s) if sell_bid else None
            choice = None
            if proceeds_buy is not None and (proceeds_sell is None or proceeds_buy >= proceeds_sell):
                choice = ("sell_excess_on_buy_venue", sig["buy_venue"], buy_bid)
            elif proceeds_sell is not None:
                choice = ("sell_excess_on_sell_venue", sig["sell_venue"], sell_bid)
            hedge = {"kind": "long", "qty": rb.plain(long_excess),
                     "buy_venue_bid": rb.plain(buy_bid), "sell_venue_bid": rb.plain(sell_bid),
                     "proceeds_buy_venue": rb.plain(proceeds_buy),
                     "proceeds_sell_venue": rb.plain(proceeds_sell),
                     "chosen": choice[0] if choice else None,
                     "hedged_qty": "0", "still_long": rb.plain(long_excess)}
            if (cfg.live or cfg.paper) and choice:
                label, venue_name, price = choice
                venue = self.venues[venue_name]
                repair_id = self.client_id(venue_name, "h")
                if await self._place(venue, "sell", price, long_excess, repair_id, "hedge_sell") is None:
                    logging.error("HEDGE PLACEMENT FAILED (long %s) — reconcile by hand", long_excess)
                    self.result["hedge"] = hedge
                    return {"outcome": "captured_unbalanced", "filled_sell": rb.plain(filled_sell),
                            "filled_buy": rb.plain(filled_buy), "unhedged_qty": rb.plain(long_excess),
                            "still_long": rb.plain(long_excess),
                            "error": "hedge placement failed"}
                repair = await self.await_fill(venue, repair_id, cfg.deadline_s)
                repair = await self._settle_if_open(venue, repair_id, repair)
                covered = min(long_excess, repair.filled)
                # Selling the excess on the sell venue raises the sold quantity;
                # selling it back on the buy venue cancels part of the buy.
                if venue_name == sig["sell_venue"]:
                    filled_sell += covered
                else:
                    filled_buy -= covered
                cash_in += covered * (repair.avg_price or price) * (
                    1 - (fee_b if venue_name == sig["buy_venue"] else fee_s))
                hedge["hedged_qty"] = rb.plain(covered)
                hedge["still_long"] = rb.plain(max(Decimal(0), filled_buy - filled_sell - covered))

        self.emit({"event": "hedge", **(hedge or {"needed": 0})})
        self.result["hedge"] = hedge

        matched = min(filled_sell, filled_buy)
        balanced = filled_sell == filled_buy
        if balanced:
            # Includes the flat case: a one-leg fill fully unwound by the hedge
            # leaves 0/0, but the buy and hedge cash flows are real and must be
            # booked. The old code called that "captured" with pnl None.
            realised = cash_in if cash_in > 0 else None
            spent = cash_out if cash_out > 0 else None
            pnl = (cash_in - cash_out) if (cash_in > 0 or cash_out > 0) else None
            if filled_sell == 0:
                outcome = "unwound" if pnl is not None else "no_fill"
            else:
                outcome = "captured"
        else:
            # Only the matched quantity is a closed round trip; the unhedged
            # remainder is an open position and its sale proceeds are not profit.
            realised = (matched * sell_state.avg_price * (1 - fee_s)
                        if matched > 0 and sell_state.avg_price else None)
            spent = (matched * buy_state.avg_price * (1 + fee_b)
                     if matched > 0 and buy_state.avg_price else None)
            pnl = (realised - spent) if (realised is not None and spent is not None) else None
            outcome = "captured_unbalanced"
        if not balanced:
            logging.error("legs unbalanced: sold %s, bought %s", filled_sell, filled_buy)
        return {
            "outcome": outcome,
            "filled_sell": rb.plain(filled_sell),
            "filled_buy": rb.plain(filled_buy),
            "matched_qty": rb.plain(matched),
            "realised_usdt": rb.plain(realised),
            "spent_usdt": rb.plain(spent),
            "pnl_usdt": rb.plain(pnl),
            "pnl_basis": "cash flows: all sell proceeds minus all buy costs including hedge",
            "unhedged_qty": rb.plain(abs(filled_sell - filled_buy)),
            "hedge": hedge,
        }

    # ---- run ---------------------------------------------------------

    def write_config(self, mode):
        self.emit({
            "event": "start",
            "run_id": self.run_id,
            "mode": mode,
            "symbol": self.cfg.symbol,
            "fees": {"nobitex": rb.plain(self.cfg.nobitex_fee), "wallex": rb.plain(self.cfg.wallex_fee)},
            "thresholds": {"net_min": self.cfg.net_min, "profit_min": self.cfg.profit_min},
            "caps": {"max_notional": self.cfg.max_notional, "deadline_s": self.cfg.deadline_s,
                     "slippage": self.cfg.slippage},
            "live": self.cfg.live,
        })

    async def run(self):
        cfg = self.cfg
        TRACE_DIR.mkdir(parents=True, exist_ok=True)
        self.run_dir = TRACE_DIR / self.run_id
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.trace = (self.run_dir / "trace.jsonl").open("a", encoding="utf-8")
        self.tape = BookTape(self.run_dir / "books.csv", cfg, self.run_id, depth=cfg.tape_levels)
        self.tape.books = self.books  # markers must work before the loop starts
        self.write_config("live" if cfg.live else ("paper" if cfg.paper else "dry"))
        if cfg.live:
            skew = None
            try:
                skew = await asyncio.to_thread(self.measure_skew)
            except Exception as exc:
                logging.warning("could not measure clock skew: %s", exc)
            if skew is not None:
                logging.info("clock skew vs Nobitex: %+.1f s", skew)
                self.emit({"event": "clock_skew", "seconds": round(skew, 1)})
                if abs(skew) > cfg.max_skew:
                    raise SystemExit(
                        f"local clock is {skew:+.0f}s from the server, beyond the {cfg.max_skew:.0f}s "
                        "tolerance; signed requests will fail. Sync the system clock "
                        "(Windows: w32tm /resync, or enable automatic time sync) and re-run."
                    )
            if not await self.refresh_balances():
                raise SystemExit(
                    "could not read balances at startup; refusing to trade. "
                    "Check the network and re-run."
                )
        loops = [
            self.socket_loop("nobitex", rb.NOBITEX_WS,
                             [{"id": 2, "subscribe": {"channel": f"public:orderbook-{cfg.symbol}"}}],
                             self.on_nobitex, rb.NOBITEX_REST.format(symbol=cfg.symbol), "nobitex"),
            self.socket_loop("wallex", rb.WALLEX_WS,
                             [{"id": 2, "subscribe": {"channel": f"orderbook:{cfg.symbol}@buyDepth"}},
                              {"id": 3, "subscribe": {"channel": f"orderbook:{cfg.symbol}@sellDepth"}}],
                             self.on_wallex, rb.WALLEX_REST.format(symbol=cfg.symbol), "wallex"),
            self.tape.loop(self.books),
            self.detect_and_trade(),
        ]
        if cfg.live:
            loops.append(self.balance_loop())
        tasks = [asyncio.create_task(loop) for loop in loops]
        try:
            done, pending = await asyncio.wait(
                tasks, timeout=cfg.wait_s + 10, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for task in tasks:
                task.cancel()
            if self.tape:
                self.tape.close()
            if self.run_dir:
                (self.run_dir / "summary.json").write_text(
                    json.dumps(self.result, indent=2, default=str), encoding="utf-8"
                )
                logging.info("run dir: %s", self.run_dir)
        return self.result

    async def detect_and_trade(self):
        cfg = self.cfg
        start = time.monotonic()
        next_status = start + 10
        next_skip_log = start
        while time.monotonic() - start < cfg.wait_s:
            await asyncio.sleep(0.05)
            if time.monotonic() >= next_status:
                nb, wx = self.books["nobitex"], self.books["wallex"]
                now = rb.now_ms()
                nets = ""
                if nb.ready() and wx.ready():
                    n2w = rb.net_pct(nb.asks[0][0], wx.bids[0][0], cfg.nobitex_fee, cfg.wallex_fee)
                    w2n = rb.net_pct(wx.asks[0][0], nb.bids[0][0], cfg.wallex_fee, cfg.nobitex_fee)
                    nets = f"best nets nb->wx {n2w:+.3f}%  wx->nb {w2n:+.3f}%"
                logging.info("waiting: nobitex %s (age %s) wallex %s (age %s)  %s",
                             "ready" if nb.ready() else "not-ready", nb.age_ms(now),
                             "ready" if wx.ready() else "not-ready", wx.age_ms(now), nets)
                next_status += 10
            sig, why, near = self.signal()
            if not sig:
                if near and time.monotonic() >= next_skip_log:
                    logging.info("skip: %s", near["reason"])
                    self.emit({"event": "skip", **{
                        k: (rb.plain(v) if isinstance(v, Decimal) else v) for k, v in near.items()
                    }})
                    next_skip_log = time.monotonic() + 5.0
                continue
            self.emit({"event": "signal", **{k: (rb.plain(v) if isinstance(v, Decimal) else v)
                                             for k, v in sig.items()}})
            logging.info("signal %s net %s%% profit $%s size %s",
                         sig["direction"], rb.plain(sig["net_pct"]), rb.plain(sig["profit_usdt"]),
                         rb.plain(sig["size"]))
            if self.tape:
                self.tape.nudge("signal", "signal")
            if self.tape:
                self.tape.nudge("execute", "trade")
            if not (cfg.live or cfg.paper):
                self.emit({"event": "dry", "would_sell": sig["sell_venue"], "would_buy": sig["buy_venue"]})
                logging.info("dry mode: not sending orders")
                self.result["outcome"] = "dry"
                return

            result = await self.execute(sig)
            self.result.update(result)
            if result.get("outcome") == "refused":
                # Nothing was sent, so the attempt is not spent: keep waiting.
                self.refusals += 1
                logging.warning("refused (%d/%d): %s — still waiting",
                                self.refusals, cfg.max_refusals, result.get("reason"))
                self.emit({"event": "refused", "reason": result.get("reason"),
                           "refusals": self.refusals})
                if self.tape:
                    self.tape.nudge("refused", "pre")
                if self.refusals >= cfg.max_refusals:
                    logging.error("refused %d times; giving up", self.refusals)
                    return
                await asyncio.sleep(cfg.refusal_cooldown)
                continue

            if self.tape:
                self.tape.nudge("result", "post")
                self.tape.stop_at = time.monotonic() + cfg.tape_after
                await asyncio.sleep(cfg.tape_after)
            return
        logging.warning("no signal within %.0fs", cfg.wait_s)
        self.result["outcome"] = "timeout"


# ---------------------------------------------------------------- selftest


def selftest():
    """Exercise both execution paths offline with scripted fills."""
    from types import SimpleNamespace

    class Trace:
        def write(self, _): pass
        def flush(self): pass

    def make(legs, sell_fills, buy_fills, reject_sell=False, reject_buy=False):
        cfg = SimpleNamespace(
            symbol="TRXUSDT", nobitex_fee=Decimal("0.0013"), wallex_fee=Decimal("0.0013"),
            deadline_s=0.2, slippage=Decimal("0.001"), live=True, net_min=0.1, profit_min=0.05,
            max_notional=Decimal(50), qty_step=Decimal(1), max_age_ms=1000, wait_s=1,
            src_asset="trx", dst_asset="usdt", skip_balance_check=True,
            legs=legs, direction="any", balance_refresh=60.0, balance_max_age=300.0,
            max_skew=25.0, request_timeout=2.0,
        )
        sell = FakeVenue("wallex", Decimal("0.30205"), Decimal(13), sell_fills, reject=reject_sell)
        buy = FakeVenue("nobitex", Decimal("0.29853"), Decimal(13), buy_fills, reject=reject_buy)
        shot = OneShot(cfg, venues={"wallex": sell, "nobitex": buy})
        shot.trace = Trace()
        # Live-ish books so both hedge directions can be priced.
        shot.books["wallex"].bids = [(Decimal("0.30205"), Decimal(20))]
        shot.books["wallex"].asks = [(Decimal("0.30429"), Decimal(20))]
        shot.books["nobitex"].bids = [(Decimal("0.29744"), Decimal(20))]
        shot.books["nobitex"].asks = [(Decimal("0.29853"), Decimal(20))]
        sig = {"direction": "nobitex->wallex", "buy_venue": "nobitex", "sell_venue": "wallex",
               "buy_price": Decimal("0.29853"), "sell_price": Decimal("0.30205"), "size": Decimal(13),
               "notional_usdt": Decimal("3.88"), "net_pct": Decimal("0.9379"),
               "profit_usdt": Decimal("0.122"), "breakeven_buy": Decimal("0.3008")}
        return asyncio.run(shot.execute(sig))

    cases = [
        ("sequential: both fill", "sequential", [Decimal(13)], [Decimal(13)], False, False, "captured"),
        ("sequential: partial buy", "sequential", [Decimal(13)], [Decimal(10), Decimal(3)], False, False, "captured"),
        ("sequential: no sell fill", "sequential", [Decimal(0)], [Decimal(0)], False, False, "no_fill"),
        ("concurrent: both fill", "concurrent", [Decimal(13)], [Decimal(13)], False, False, "captured"),
        ("concurrent: sell short, long hedge", "concurrent", [Decimal(8), Decimal(5)], [Decimal(13)],
         False, False, "captured"),
        ("concurrent: buy rejected, hedge fails", "concurrent", [Decimal(13)], [Decimal(0)],
         False, True, "captured_unbalanced"),
    ]
    ok = True
    for label, legs, sell_fills, buy_fills, rs, rb_, expected in cases:
        result = make(legs, sell_fills, buy_fills, rs, rb_)
        good = result["outcome"] == expected
        ok = ok and good
        print(f"  {'PASS' if good else 'FAIL'} {label}: outcome={result['outcome']} "
              f"sell={result.get('filled_sell')} buy={result.get('filled_buy')} "
              f"hedge={result.get('hedge', {}).get('chosen') if result.get('hedge') else 'none'}")
    print("selftest", "passed" if ok else "FAILED")
    return 0 if ok else 1


# ---------------------------------------------------------------- CLI


def load_env_files():
    """Load keys from a .env when they are not already exported.

    Real environment variables always win (setdefault), so `export` in the shell
    still overrides the file. Looked for in: the current directory, next to this
    script, and bot/.env. Returns the paths it actually read.
    """
    used = []
    seen = set()
    for candidate in (Path.cwd() / ".env", ROOT / ".env", ROOT / "bot" / ".env"):
        resolved = candidate.resolve()
        if resolved in seen or not candidate.exists():
            continue
        seen.add(resolved)
        try:
            for line in candidate.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    name, value = line.split("=", 1)
                    os.environ.setdefault(name.strip(), value.strip().strip('"').strip("'"))
            used.append(str(candidate))
        except OSError as exc:
            logging.warning("could not read %s: %s", candidate, exc)
    return used


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="One-shot TRXUSDT trader (one attempt only).")
    parser.add_argument("--symbol", default="TRXUSDT")
    parser.add_argument("--src-asset", default="trx", help="base asset held on the sell venue")
    parser.add_argument("--dst-asset", default="usdt", help="quote asset held on the buy venue")
    parser.add_argument("--skip-balance-check", action="store_true",
                        help="only for the first attended run if the wallet schema is unverified")
    parser.add_argument("--legs", default="concurrent", choices=["concurrent", "sequential"],
                        help="concurrent fires both legs at once (default); sequential waits for "
                             "the sell fill before sizing the buy")
    parser.add_argument("--live", action="store_true", help="actually send orders (requires keys)")
    parser.add_argument("--paper", action="store_true",
                        help="simulate fills against the live book: same state machine, no orders")
    parser.add_argument("--selftest", action="store_true", help="offline state-machine test")
    parser.add_argument("--direction", default="any",
                        choices=["any", "nobitex->wallex", "wallex->nobitex"],
                        help="restrict to the direction the account is funded for; otherwise "
                             "an unfunded window consumes the single attempt and the run ends")
    parser.add_argument("--near-margin", type=float, default=0.05,
                        help="log a signal candidate when net is within this many points of "
                             "--net-min, so close misses are visible")
    parser.add_argument("--net-min", type=float, default=0.10)
    parser.add_argument("--profit-min", type=float, default=0.05)
    parser.add_argument("--max-notional", type=float, default=50.0)
    parser.add_argument("--qty-step", type=float, default=1.0)
    parser.add_argument("--deadline-s", type=float, default=1.0)
    parser.add_argument("--slippage", type=float, default=0.001)
    parser.add_argument("--max-age-ms", type=int, default=3000,
                        help="refuse a signal if either book is older than this; these books "
                             "only push on change, so a few seconds of silence is normal")
    parser.add_argument("--wait-s", type=float, default=1800, help="give up if no signal in this window")
    parser.add_argument("--tape-levels", type=int, default=10,
                        help="levels per side stored on the tape (recorder used 10)")
    parser.add_argument("--tape-pre", type=float, default=30,
                        help="seconds of pre-signal book context kept in memory and flushed")
    parser.add_argument("--tape-after", type=float, default=60,
                        help="keep recording books this many seconds after the trade result")
    parser.add_argument("--request-timeout", type=float, default=2.0,
                        help="seconds before an order/status HTTP call is abandoned; a hung "
                             "call blocks the second leg and leaves the first naked")
    parser.add_argument("--max-skew", type=float, default=25.0,
                        help="refuse to start if the local clock is further than this from the "
                             "exchange (Nobitex rejects skewed signatures)")
    parser.add_argument("--balance-refresh", type=float, default=60.0,
                        help="seconds between background balance refreshes (live mode)")
    parser.add_argument("--balance-max-age", type=float, default=300.0,
                        help="warn when the cached balance is older than this")
    parser.add_argument("--max-refusals", type=int, default=20,
                        help="give up after this many pre-trade refusals (nothing sent)")
    parser.add_argument("--refusal-cooldown", type=float, default=10.0,
                        help="seconds to wait after a refusal before looking again")
    parser.add_argument("--force", action="store_true",
                        help="run even if the previous run ended unbalanced")
    parser.add_argument("--nobitex-fee", type=float, default=0.0013)
    parser.add_argument("--wallex-fee", type=float, default=0.0013)
    cfg = parser.parse_args(argv)
    for name in ("nobitex_fee", "wallex_fee", "max_notional", "qty_step", "slippage"):
        setattr(cfg, name, Decimal(str(getattr(cfg, name))))
    return cfg


def main(argv=None):
    cfg = parse_args(argv)
    if cfg.selftest:
        raise SystemExit(selftest())

    TRACE_DIR.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    file_handler = logging.FileHandler(TRACE_DIR / "oneshot.log", encoding="utf-8")
    file_handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[stream, file_handler])

    # Refuse a live run if the previous one left an unhedged leg: the operator
    # must reconcile and archive the marker first.
    last_run = TRACE_DIR / "last_live_run.json"
    if cfg.live and last_run.exists() and not cfg.force:
        try:
            previous = json.loads(last_run.read_text(encoding="utf-8"))
        except Exception:
            previous = {}
        unhedged = str(previous.get("unhedged_qty") or "0")
        if previous.get("outcome") in ("captured_unbalanced", "hedge_incomplete") or unhedged not in ("0", ""):
            raise SystemExit(
                f"previous live run ended unbalanced (outcome={previous.get('outcome')}, "
                f"unhedged_qty={unhedged}). Reconcile the balances, then archive or delete "
                f"{last_run}, or pass --force."
            )

    venues = {}
    if cfg.live:
        loaded = load_env_files()
        if loaded:
            logging.info("keys loaded from %s", ", ".join(loaded))
        key, secret = os.environ.get("NOBITEX_KEY"), os.environ.get("NOBITEX_SECRET")
        wx = os.environ.get("WALLEX_KEY")
        if not (key and secret and wx):
            raise SystemExit(
                "live mode needs NOBITEX_KEY, NOBITEX_SECRET and WALLEX_KEY.\n"
                "Either export them, or put them in bot/.env (git-ignored):\n"
                "  NOBITEX_KEY=...\n"
                "  NOBITEX_SECRET=...\n"
                "  WALLEX_KEY=...\n"
                "Trade permission only; never withdrawal."
            )
        venues = {
            "nobitex": NobitexVenue(key, secret, src="trx", dst="usdt",
                                     timeout=cfg.request_timeout),
            "wallex": WallexVenue(wx, cfg.symbol, timeout=cfg.request_timeout),
        }
        logging.warning("LIVE MODE — exactly one attempt will be made; watch this terminal")
    elif cfg.paper:
        logging.info("paper mode: fills simulated against the live book, no orders sent")
    else:
        logging.info("dry mode: detecting one signal, sending nothing")

    shot = OneShot(cfg, venues)
    if cfg.paper and not cfg.live:
        cfg.skip_balance_check = True
        shot.venues = {
            "nobitex": PaperVenue("nobitex", shot.books["nobitex"], cfg.nobitex_fee),
            "wallex": PaperVenue("wallex", shot.books["wallex"], cfg.wallex_fee),
        }
    try:
        result = asyncio.run(shot.run())
    except KeyboardInterrupt:
        result = {"outcome": "interrupted"}
    print(json.dumps(result, indent=2, default=str))
    if cfg.live:
        (TRACE_DIR / "last_live_run.json").write_text(
            json.dumps(result, indent=2, default=str), encoding="utf-8"
        )


if __name__ == "__main__":
    main()
