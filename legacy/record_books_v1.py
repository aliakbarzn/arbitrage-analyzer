"""Record the TRXUSDT order book on Nobitex and Wallex.

No API keys and no orders. Sockets push on change; this process keeps a
local book and writes one aligned CSV row every half second.
"""

import asyncio
import csv
import json
import logging
import time
import urllib.request
from decimal import Decimal
from pathlib import Path

import websockets

SYMBOL = "TRXUSDT"
SAMPLE_SECONDS = 0.5
NOBITEX_TAKER = Decimal("0.0013")
WALLEX_TAKER = Decimal("0.002")

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
CSV_PATH = DATA_DIR / "trxusdt_books.csv"
LOG_PATH = DATA_DIR / "recorder.log"

NOBITEX_WS = "wss://ws.nobitex.ir/connection/websocket"
WALLEX_WS = "wss://api.wallex.ir/connection/websocket"
NOBITEX_REST = f"https://apiv2.nobitex.ir/v3/orderbook/{SYMBOL}"
WALLEX_REST = f"https://api.wallex.ir/v1/depth?symbol={SYMBOL}"
NOBITEX_CHANNEL = f"public:orderbook-{SYMBOL}"

COLUMNS = [
    "ts_local_ms",
    "symbol",
    "nobitex_bid",
    "nobitex_bid_qty",
    "nobitex_ask",
    "nobitex_ask_qty",
    "nobitex_book_ts",
    "nobitex_age_ms",
    "wallex_bid",
    "wallex_bid_qty",
    "wallex_ask",
    "wallex_ask_qty",
    "wallex_book_ts",
    "wallex_age_ms",
    "buy_nobitex_sell_wallex_net_pct",
    "buy_wallex_sell_nobitex_net_pct",
    "executable_qty",
    "executable_notional_usdt",
]


def empty_book():
    return {
        "bid": None,
        "bid_qty": None,
        "ask": None,
        "ask_qty": None,
        "exchange_ts": None,
        "bid_local_ms": 0,
        "ask_local_ms": 0,
        "up": False,
    }


def now_ms():
    return int(time.time() * 1000)


def as_decimal(value):
    return Decimal(str(value))


def best_level(levels, side):
    prices = [(as_decimal(price), as_decimal(qty)) for price, qty in levels if qty is not None]
    if not prices:
        return None, None
    target = max(price for price, _qty in prices) if side == "bid" else min(price for price, _qty in prices)
    quantity = sum(qty for price, qty in prices if price == target)
    return target, quantity


def http_json(url):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "TraderBot/Recorder-1.0.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read().decode())


def apply_levels(book, bids, asks, exchange_ts, local):
    bid, bid_qty = best_level(bids, "bid")
    ask, ask_qty = best_level(asks, "ask")
    if bid is None or ask is None or ask < bid:
        return False
    book["bid"] = bid
    book["bid_qty"] = bid_qty
    book["ask"] = ask
    book["ask_qty"] = ask_qty
    book["exchange_ts"] = exchange_ts
    book["bid_local_ms"] = local
    book["ask_local_ms"] = local
    return True


def seed_nobitex(book):
    payload = http_json(NOBITEX_REST)
    if payload.get("status") != "ok":
        raise RuntimeError(f"nobitex seed failed: {payload.get('status')}")
    apply_levels(
        book,
        payload.get("bids") or [],
        payload.get("asks") or [],
        int(payload.get("lastUpdate") or now_ms()),
        now_ms(),
    )


def seed_wallex(book):
    payload = http_json(WALLEX_REST)
    result = payload.get("result") or payload
    bids = [(row["price"], row["quantity"]) for row in result.get("bid") or []]
    asks = [(row["price"], row["quantity"]) for row in result.get("ask") or []]
    apply_levels(book, bids, asks, now_ms(), now_ms())


def net_pct(buy_ask, sell_bid, buy_fee, sell_fee):
    net = sell_bid * (Decimal(1) - sell_fee) - buy_ask * (Decimal(1) + buy_fee)
    return (net / buy_ask) * Decimal(100)


def book_age_ms(book, local):
    if not book["bid_local_ms"] or not book["ask_local_ms"]:
        return None
    return local - min(book["bid_local_ms"], book["ask_local_ms"])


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


def plain(value):
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return format(value, "f")
    return value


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


async def socket_loop(name, url, subscribe, on_push, seed, book):
    delay = 1
    while True:
        book["up"] = False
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
                hello = await read_connect(ws)
                if "error" in hello:
                    raise RuntimeError(hello["error"])
                logging.info("%s connected", name)
                try:
                    await asyncio.to_thread(seed)
                    logging.info("%s book seeded from REST", name)
                except Exception as exc:
                    logging.warning("%s REST seed failed: %s", name, exc)
                for command in subscribe:
                    await ws.send(json.dumps(command))
                book["up"] = True
                delay = 1
                async for raw in ws:
                    if raw.strip() == "{}":
                        await ws.send("{}")
                        continue
                    for message in json_values(raw):
                        if not message:
                            await ws.send("{}")
                            continue
                        push = message.get("push") if isinstance(message, dict) else None
                        if not push:
                            continue
                        data = push.get("pub", {}).get("data")
                        if isinstance(data, str):
                            data = json.loads(data)
                        on_push(push.get("channel", ""), data)
        except asyncio.CancelledError:
            book["up"] = False
            raise
        except Exception as exc:
            book["up"] = False
            logging.warning("%s disconnected: %s", name, exc)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)
        finally:
            book["up"] = False


def on_nobitex(book, _channel, data):
    if not book.get("saw_push"):
        book["saw_push"] = True
        logging.info("nobitex first push type=%s", type(data).__name__)
    if not isinstance(data, dict):
        return
    apply_levels(
        book,
        data.get("bids") or [],
        data.get("asks") or [],
        int(data.get("lastUpdate") or now_ms()),
        now_ms(),
    )


def on_wallex(book, channel, data):
    if not book.get("saw_push"):
        book["saw_push"] = True
        logging.info("wallex first push channel=%s type=%s", channel, type(data).__name__)
    if isinstance(data, dict):
        data = data.get("message")
    if not isinstance(data, list):
        return
    levels = [(row["price"], row["quantity"]) for row in data if isinstance(row, dict)]
    local = now_ms()
    if channel.endswith("@buyDepth"):
        bid, bid_qty = best_level(levels, "bid")
        if bid is None:
            return
        book["bid"] = bid
        book["bid_qty"] = bid_qty
        book["bid_local_ms"] = local
        book["exchange_ts"] = local
    elif channel.endswith("@sellDepth"):
        ask, ask_qty = best_level(levels, "ask")
        if ask is None:
            return
        book["ask"] = ask
        book["ask_qty"] = ask_qty
        book["ask_local_ms"] = local
        book["exchange_ts"] = local


async def sample(books, csv_file):
    writer = csv.DictWriter(csv_file, fieldnames=COLUMNS)
    written = 0
    skipped = 0
    next_report = time.monotonic() + 30
    while True:
        await asyncio.sleep(SAMPLE_SECONDS)
        local = now_ms()
        nobitex = books["nobitex"]
        wallex = books["wallex"]
        nobitex_age = book_age_ms(nobitex, local)
        wallex_age = book_age_ms(wallex, local)
        # These sockets send nothing when the book is unchanged, so silence is
        # not a stale price. Skip only when a socket is down or a side is missing.
        fresh = (
            nobitex["up"]
            and wallex["up"]
            and nobitex_age is not None
            and wallex_age is not None
        )
        if not fresh:
            skipped += 1
        else:
            buy_nobitex = net_pct(nobitex["ask"], wallex["bid"], NOBITEX_TAKER, WALLEX_TAKER)
            buy_wallex = net_pct(wallex["ask"], nobitex["bid"], WALLEX_TAKER, NOBITEX_TAKER)
            if buy_nobitex >= buy_wallex:
                quantity = min(nobitex["ask_qty"], wallex["bid_qty"])
                notional = quantity * nobitex["ask"]
            else:
                quantity = min(wallex["ask_qty"], nobitex["bid_qty"])
                notional = quantity * wallex["ask"]
            writer.writerow(
                {
                    "ts_local_ms": local,
                    "symbol": SYMBOL,
                    "nobitex_bid": plain(nobitex["bid"]),
                    "nobitex_bid_qty": plain(nobitex["bid_qty"]),
                    "nobitex_ask": plain(nobitex["ask"]),
                    "nobitex_ask_qty": plain(nobitex["ask_qty"]),
                    "nobitex_book_ts": nobitex["exchange_ts"],
                    "nobitex_age_ms": nobitex_age,
                    "wallex_bid": plain(wallex["bid"]),
                    "wallex_bid_qty": plain(wallex["bid_qty"]),
                    "wallex_ask": plain(wallex["ask"]),
                    "wallex_ask_qty": plain(wallex["ask_qty"]),
                    "wallex_book_ts": wallex["exchange_ts"],
                    "wallex_age_ms": wallex_age,
                    "buy_nobitex_sell_wallex_net_pct": plain(buy_nobitex),
                    "buy_wallex_sell_nobitex_net_pct": plain(buy_wallex),
                    "executable_qty": plain(quantity),
                    "executable_notional_usdt": plain(notional),
                }
            )
            csv_file.flush()
            written += 1
        if time.monotonic() >= next_report:
            logging.info("rows=%s skipped_down=%s", written, skipped)
            next_report += 30


async def main():
    DATA_DIR.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(LOG_PATH, encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )
    books = {"nobitex": empty_book(), "wallex": empty_book()}
    new_file = not CSV_PATH.exists() or CSV_PATH.stat().st_size == 0
    with CSV_PATH.open("a", newline="", encoding="utf-8") as csv_file:
        if new_file:
            csv.DictWriter(csv_file, fieldnames=COLUMNS).writeheader()
            csv_file.flush()
        logging.info("writing %s", CSV_PATH)
        await asyncio.gather(
            socket_loop(
                "nobitex",
                NOBITEX_WS,
                [{"id": 2, "subscribe": {"channel": NOBITEX_CHANNEL}}],
                lambda channel, data: on_nobitex(books["nobitex"], channel, data),
                lambda: seed_nobitex(books["nobitex"]),
                books["nobitex"],
            ),
            socket_loop(
                "wallex",
                WALLEX_WS,
                [
                    {"id": 2, "subscribe": {"channel": f"orderbook:{SYMBOL}@buyDepth"}},
                    {"id": 3, "subscribe": {"channel": f"orderbook:{SYMBOL}@sellDepth"}},
                ],
                lambda channel, data: on_wallex(books["wallex"], channel, data),
                lambda: seed_wallex(books["wallex"]),
                books["wallex"],
            ),
            sample(books, csv_file),
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("stopped")
