#!/usr/bin/env python3
"""Stats over the v2 TRXUSDT order-book recorder CSVs.

Run from the repo root (default dir data/v2/TRXUSDT):

  python3 book_stats.py                 # all-files summary + newest-day peaks & counts
  python3 book_stats.py summary
  python3 book_stats.py peaks --date 2026-12-26 --top 10
  python3 book_stats.py counts --date 2026-12-26
  python3 book_stats.py range --date 2026-12-26 --from 12:08:33 --to 18:00:32 --fwd -0.1
  python3 book_stats.py range --date 2026-12-26 --from 18:02:35 --fwd 0.2
"""
import argparse
import csv
import datetime as dt
import glob
import os
import sys

DEFAULT_DIR = "data/v2/TRXUSDT"
FWD = "net_pct_nobitex_to_wallex"
REV = "net_pct_wallex_to_nobitex"


def load(path):
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def num(row, col):
    value = row.get(col)
    if value in (None, ""):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def ts(row):
    return int(row["ts_local_ms"])


def fmt(row):
    return dt.datetime.fromtimestamp(ts(row) / 1000).strftime("%m-%d %H:%M:%S")


def files(directory):
    return sorted(glob.glob(os.path.join(directory, "TRXUSDT_books_*.csv")))


def pick_file(directory, date):
    if date:
        path = os.path.join(directory, f"TRXUSDT_books_{date}.csv")
        return path if os.path.exists(path) else None
    all_files = files(directory)
    return all_files[-1] if all_files else None


def ranked(rows, col):
    got = [r for r in rows if num(r, col) is not None]
    got.sort(key=lambda r: num(r, col), reverse=True)
    return got


def show_rows(rows, col, label):
    if not rows:
        print(f"  no {label} rows")
        return
    for r in rows:
        print(f"  {fmt(r)}  net {num(r, col):+.4f}%  best_qty {r.get('best_qty') or '-':<10}"
              f" best_not {r.get('best_notional_usdt') or '-':<10}"
              f" prof_not {r.get('profitable_notional_usdt') or '-':<10}"
              f" profit_max {r.get('profit_usdt_max') or '-':<10}"
              f" clip100 {(r.get('net_pct_clip_100') or '-')[:8]}")


def cmd_summary(args):
    all_files = files(args.dir)
    if not all_files:
        print("no CSV files in", args.dir)
        return 1
    print(f"{'file':<40} {'rows':>8} {'hours':>6} {'max_fwd':>9} {'at':>12} {'max_rev':>9} {'at':>12}")
    for path in all_files:
        rows = load(path)
        if not rows:
            continue
        fw = ranked(rows, FWD)
        rv = ranked(rows, REV)
        hours = (ts(rows[-1]) - ts(rows[0])) / 3600000
        fw_txt = f"{num(fw[0], FWD):+.3f}%" if fw else "-"
        rv_txt = f"{num(rv[0], REV):+.3f}%" if rv else "-"
        print(f"{os.path.basename(path):<40} {len(rows):>8} {hours:>6.2f}"
              f" {fw_txt:>9} {(fmt(fw[0]) if fw else '-'):>12}"
              f" {rv_txt:>9} {(fmt(rv[0]) if rv else '-'):>12}")
    return 0


def cmd_peaks(args):
    path = pick_file(args.dir, args.date)
    if not path:
        print("no file for", args.date)
        return 1
    rows = load(path)
    print(f"{os.path.basename(path)}: {len(rows)} rows, top {args.top} forward")
    show_rows(ranked(rows, FWD)[:args.top], FWD, "forward")
    print(f"top {args.top} reverse")
    show_rows(ranked(rows, REV)[:args.top], REV, "reverse")
    return 0


def parse_hms(text, date):
    hour, minute, second = [int(x) for x in text.split(":")]
    base = dt.datetime.strptime(date, "%Y-%m-%d")
    base = base.replace(hour=hour, minute=minute, second=second)
    return int(base.timestamp() * 1000)


def cmd_counts(args):
    path = pick_file(args.dir, args.date)
    if not path:
        print("no file for", args.date)
        return 1
    rows = load(path)
    print(f"{os.path.basename(path)}: {len(rows)} rows from {fmt(rows[0])} to {fmt(rows[-1])}")
    for col, label, thresholds in ((FWD, "fwd", (-0.1, 0.0, 0.1, 0.2, 0.3, 0.4)),
                                   (REV, "rev", (0.0, 0.2, 0.3, 0.4))):
        for threshold in thresholds:
            got = [r for r in rows if num(r, col) is not None and num(r, col) >= threshold]
            if got:
                top = max(got, key=lambda r: num(r, col))
                print(f"  {label} >= {threshold:+.2f}%: {len(got):>6} rows,"
                      f" {fmt(got[0])} .. {fmt(got[-1])},"
                      f" max {num(top, col):+.3f}% at {fmt(top)}")
            else:
                print(f"  {label} >= {threshold:+.2f}%: 0 rows")
    return 0


def cmd_range(args):
    path = pick_file(args.dir, args.date)
    if not path:
        print("no file for", args.date)
        return 1
    rows = load(path)
    low = parse_hms(args.time_from, args.date) if args.time_from else ts(rows[0])
    high = parse_hms(args.time_to, args.date) if args.time_to else ts(rows[-1]) + 1
    selected = [r for r in rows if low <= ts(r) <= high]
    print(f"{os.path.basename(path)} {args.time_from or 'start'}..{args.time_to or 'end'}:"
          f" {len(selected)} rows")
    if args.fwd is not None:
        got = [r for r in selected if num(r, FWD) is not None and num(r, FWD) >= args.fwd]
        if got:
            top = max(got, key=lambda r: num(r, FWD))
            print(f"  fwd >= {args.fwd:+.3f}%: {len(got)} rows,"
                  f" max {num(top, FWD):+.4f}% at {fmt(top)}")
            show_rows(ranked(got, FWD)[:5], FWD, "forward")
        else:
            print(f"  fwd >= {args.fwd:+.3f}%: 0 rows")
    if args.rev is not None:
        got = [r for r in selected if num(r, REV) is not None and num(r, REV) >= args.rev]
        if got:
            top = max(got, key=lambda r: num(r, REV))
            print(f"  rev >= {args.rev:+.3f}%: {len(got)} rows,"
                  f" max {num(top, REV):+.4f}% at {fmt(top)}")
            show_rows(ranked(got, REV)[:5], REV, "reverse")
        else:
            print(f"  rev >= {args.rev:+.3f}%: 0 rows")
    if args.fwd is None and args.rev is None:
        show_rows(ranked(selected, FWD)[:5], FWD, "forward")
        show_rows(ranked(selected, REV)[:5], REV, "reverse")
    return 0


def cmd_rows(args):
    path = pick_file(args.dir, args.date)
    if not path:
        print("no file for", args.date)
        return 1
    rows = load(path)
    low = parse_hms(args.time_from, args.date) if args.time_from else ts(rows[0])
    high = parse_hms(args.time_to, args.date) if args.time_to else ts(rows[-1]) + 1
    selected = [r for r in rows if low <= ts(r) <= high]
    print(f"{os.path.basename(path)} {args.time_from or 'start'}..{args.time_to or 'end'}:"
          f" {len(selected)} rows")
    for r in selected[:args.limit]:
        ms = ts(r)
        clock = dt.datetime.fromtimestamp(ms / 1000).strftime("%H:%M:%S")
        fwd = num(r, FWD)
        rev = num(r, REV)
        fwd_txt = f"{fwd:+.4f}%" if fwd is not None else "-"
        rev_txt = f"{rev:+.4f}%" if rev is not None else "-"
        print(f"  {clock}.{ms % 1000:03d} {r.get('trigger', ''):<12}"
              f" fwd {fwd_txt:>10} rev {rev_txt:>10}"
              f" best_qty {(r.get('best_qty') or '-'):<10}"
              f" nb_age {(r.get('nobitex_age_ms') or '-'):<6}"
              f" wx_age {(r.get('wallex_age_ms') or '-'):<6}"
              f" crossed {r.get('crossed', '')}")
    if len(selected) > args.limit:
        print(f"  ... {len(selected) - args.limit} more rows (raise --limit)")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", default=DEFAULT_DIR)
    sub = parser.add_subparsers(dest="cmd")

    p_sum = sub.add_parser("summary", help="per-file summary")
    p_sum.set_defaults(func=cmd_summary)

    p_pk = sub.add_parser("peaks", help="top rows for one day")
    p_pk.add_argument("--date", default=None)
    p_pk.add_argument("--top", type=int, default=10)
    p_pk.set_defaults(func=cmd_peaks)

    p_cnt = sub.add_parser("counts", help="threshold counts for one day")
    p_cnt.add_argument("--date", default=None)
    p_cnt.set_defaults(func=cmd_counts)

    p_rng = sub.add_parser("range", help="thresholds inside a time range on one day")
    p_rng.add_argument("--date", required=True)
    p_rng.add_argument("--from", dest="time_from", default=None)
    p_rng.add_argument("--to", dest="time_to", default=None)
    p_rng.add_argument("--fwd", type=float, default=None)
    p_rng.add_argument("--rev", type=float, default=None)
    p_rng.set_defaults(func=cmd_range)

    p_row = sub.add_parser("rows", help="every row inside a time range, with ms and ages")
    p_row.add_argument("--date", required=True)
    p_row.add_argument("--from", dest="time_from", default=None)
    p_row.add_argument("--to", dest="time_to", default=None)
    p_row.add_argument("--limit", type=int, default=200)
    p_row.set_defaults(func=cmd_rows)

    args = parser.parse_args(argv)
    if not getattr(args, "cmd", None):
        cmd_summary(args)
        path = pick_file(args.dir, None)
        if path:
            print()
            args.date = None
            args.top = 5
            cmd_peaks(args)
            print()
            cmd_counts(args)
        return 0
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main() or 0)
